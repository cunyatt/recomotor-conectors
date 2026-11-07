"""Chats de Ecooparts (pedido por el usuario 07/11/2026).

La pantalla «Mensajes» del backoffice (``/backoffice/?pag=msg``) es un iframe con
Support Board 3.6 (``/chat/admin.php``). Comprobado de verdad el 07/11/2026 con la
sesión del backoffice (la misma de ``src.marketplaces.ecooparts``):

- Al abrir ``?pag=msg`` la página pone la cookie ``sb-login`` (va en el HTML:
  ``document.cookie = 'sb-login=' + '<token>'``). Con ella y el PHPSESSID se habla
  con ``POST /chat/include/ajax.php`` (form) igual que la web:
  ``function=<nombre>``, ``login-cookie=<token>``, ``user_id=<agente>``,
  ``language[]=es&language[]=admin``.
- El agente es el de la cuenta (``SB_ACTIVE_AGENT`` en ``/chat/admin.php``).
- ``get-conversations`` (``pagination=1``, ``status_code=0`` = bandeja de entrada,
  ``conversation_type``/``conversation_state``/``agent`` vacíos; ``source`` y
  ``department`` NO se mandan: con ellos vacíos la consulta SQL falla) →
  ``["success", [...]]``: el último mensaje de cada conversación, lo más nuevo
  primero (200 por página). ``message_user_type``: ``agent`` (nosotros),
  ``user``/``lead`` (cliente) o ``bot`` (respuesta automática de Ecooparts).
- ``get-conversation`` (``conversation_id``) → ``{details, messages}``.
- Fechas ``{"date": "2026-11-07 05:18:39.000000", "timezone": "UTC"}``.
- Adjuntos: texto JSON ``[[nombre, "/chat/uploads/…"], …]``.
- Responder = ``send-message`` como lo hace la web (``SBChat.sendMessage`` en
  ``main.min.js``): ``user_id`` = agente, ``conversation_id``, ``message`` escapado
  (``<`` → ``&lt;``), ``conversation_status_code=false``, ``queue=false``,
  ``recipient_id`` = el cliente.
  Confirmado con un envío real a un cliente de pruebas (07/11/2026): sale como
  el agente («RECOMOTOR #…») y la conversación pasa a estado 1 (respondida).

Las respuestas automáticas del bot no se enseñan: son siempre el mismo texto y,
como llegan después del mensaje del cliente, harían parecer respondida una
conversación pendiente.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timedelta, timezone

import httpx

from src.chats.errores import ChatConectorError, SinCredencialesChatError
from src.chats.modelo import (
    ENTRANTE,
    SALIENTE,
    VIA_API,
    Adjunto,
    Capacidades,
    Conversacion,
    Mensaje,
    tipo_adjunto,
)

BASE = "https://ecooparts.com"
AJAX = f"{BASE}/chat/include/ajax.php"
URL_MENSAJES = f"{BASE}/backoffice/?pag=msg"
VENTANA_DIAS = 14          # conversaciones con actividad en estos días (las pendientes siempre)
MAX_TEXTO = 4000
CLIENTE = ("user", "lead")
BOT = "bot"
SOLO_BOT = "Mensaje nuevo del cliente"   # en la lista el último es la respuesta del bot
_RE_SB_LOGIN = re.compile(r"'sb-login=' \+ '([^']+)'")
_RE_AGENTE = re.compile(r'SB_ACTIVE_AGENT\s*=\s*\{\s*id:\s*"(\d+)"')


def _fecha(valor) -> datetime:
    texto = (valor or {}).get("date") if isinstance(valor, dict) else str(valor or "")
    try:
        f = datetime.strptime(str(texto)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return datetime.now(timezone.utc)
    return f.replace(tzinfo=timezone.utc)


def _texto(valor: str) -> str:
    """Support Board guarda el texto escapado y con algo de HTML."""
    texto = re.sub(r"<br\s*/?>", "\n", str(valor or ""), flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", texto)).strip()


def _adjuntos(valor) -> list[Adjunto]:
    try:
        lista = json.loads(valor) if isinstance(valor, str) and valor.strip() else (valor or [])
    except ValueError:
        return []
    salida = []
    for item in lista if isinstance(lista, list) else []:
        if isinstance(item, list) and len(item) >= 2:
            nombre, ruta = str(item[0]), str(item[1])
            url = ruta if ruta.startswith("http") else f"{BASE}{ruta}"
            salida.append(Adjunto(tipo_adjunto("", nombre), url, nombre))
    return salida


def _nombre(d: dict) -> str:
    return " ".join(x for x in (str(d.get("first_name") or "").strip(),
                                str(d.get("last_name") or "").strip()) if x)


def escapar(texto: str) -> str:
    """Como ``SBF.escape`` de la web."""
    for viejo, nuevo in (("<", "&lt;"), ("javascript:", ""), ("onload=", ""),
                         ("onclick=", ""), ("onerror=", "")):
        texto = texto.replace(viejo, nuevo)
    return texto


class ConectorEcooparts:
    clave = "ecooparts"
    nombre = "Ecooparts"
    capacidades = Capacidades(leer=True, responder=True, via=VIA_API)
    instantanea = True   # cada consulta devuelve la bandeja entera (ventana de días)

    def __init__(self, sesion=None, crear_cliente=None) -> None:
        from src.marketplaces.ecooparts import client as ec
        self._ec = ec
        if sesion is None:
            try:
                sesion = ec.SesionEcooparts()
            except ec.SinCredencialesEcoopartsError as e:
                raise SinCredencialesChatError(str(e)) from None
        self._sesion = sesion
        # Ecooparts va detrás de Cloudflare: hace falta el cliente que imita a Chrome.
        self._crear_cliente = crear_cliente or ec.make_client
        self._cli = None
        self._sb_login = ""
        self._agente = ""

    # --- Sesión --------------------------------------------------------------
    def _cliente(self):
        if self._cli is None:
            self._cli = self._crear_cliente()
        return self._cli

    def _entrar(self) -> None:
        cli = self._cliente()
        try:
            self._sesion.cookie(cli)
            pagina = cli.get(URL_MENSAJES, headers=self._ec._HEADERS_BASE)
            texto = pagina.content.decode("latin-1")
            m = _RE_SB_LOGIN.search(texto)
            if not m:
                raise ChatConectorError("Ecooparts: no se ha podido abrir «Mensajes» "
                                        "(¿sesión caducada?).")
            self._sb_login = m.group(1)
            cli.cookies.set("sb-login", self._sb_login, domain="ecooparts.com")
            admin = cli.get(f"{BASE}/chat/admin.php", headers=self._ec._HEADERS_BASE)
            a = _RE_AGENTE.search(admin.content.decode("utf-8", "replace"))
            if not a:
                raise ChatConectorError("Ecooparts: no se encuentra el agente del chat.")
            self._agente = a.group(1)
        except self._ec._HTTP_ERRORS as e:
            raise ChatConectorError(f"Ecooparts: error de red: {e}") from None

    def _llamar(self, funcion: str, **datos):
        for intento in range(2):
            if not self._sb_login:
                self._entrar()
            cuerpo = {"function": funcion, "login-cookie": self._sb_login,
                      "user_id": self._agente, "language[]": ["es", "admin"], **datos}
            try:
                r = self._cliente().post(AJAX, data=cuerpo, headers={
                    **self._ec._HEADERS_BASE, "X-Requested-With": "XMLHttpRequest",
                    "Referer": f"{BASE}/chat/admin.php"})
            except self._ec._HTTP_ERRORS as e:
                raise ChatConectorError(f"Ecooparts: error de red: {e}") from None
            texto = r.text.strip()
            if texto == "invalid-session" and intento == 0:
                self._sb_login = ""
                continue
            try:
                datos_r = json.loads(texto)
            except ValueError:
                raise ChatConectorError(f"Ecooparts: respuesta inesperada de {funcion} "
                                        f"(HTTP {r.status_code}).") from None
            if isinstance(datos_r, list) and datos_r and datos_r[0] == "success":
                return datos_r[1]
            raise ChatConectorError(f"Ecooparts: {funcion} ha fallado: {str(datos_r)[:200]}")
        raise ChatConectorError("Ecooparts: la sesión del chat no es válida.")

    # --- Lectura -------------------------------------------------------------
    def conversaciones(self, cli: httpx.Client, desde: datetime | None) -> list[Conversacion]:
        filas = self._llamar("get-conversations", pagination="1", status_code="0",
                             conversation_type="", conversation_state="", agent="") or []
        limite = datetime.now(timezone.utc) - timedelta(days=VENTANA_DIAS)
        salida = []
        for f in filas:
            conv = self._conv(f)
            if conv.pendiente or (conv.fecha_ultimo and conv.fecha_ultimo >= limite):
                salida.append(conv)
        return salida

    def _conv(self, f: dict) -> Conversacion:
        quien = f.get("message_user_type") or f.get("user_type")
        # El bot contesta solo después de un mensaje del cliente: sigue pendiente.
        direccion = ENTRANTE if quien in CLIENTE or quien == BOT else SALIENTE
        adjuntos = _adjuntos(f.get("attachments"))
        texto = SOLO_BOT if quien == BOT else _texto(f.get("message"))
        if not texto and adjuntos:
            texto = f"[{adjuntos[0].tipo}]"
        return Conversacion(
            plataforma=self.clave, id_externo=str(f.get("conversation_id")),
            cliente=_nombre(f) or "Cliente de Ecooparts", referencia=str(f.get("title") or ""),
            fecha_ultimo=_fecha(f.get("creation_time")), ultimo_texto=texto,
            ultima_direccion=direccion, estado_plataforma=str(f.get("conversation_status_code")),
            url_portal=URL_MENSAJES, extra={"user_id": str(f.get("user_id") or "")})

    def mensajes(self, cli: httpx.Client, conv: Conversacion) -> list[Mensaje]:
        datos = self._llamar("get-conversation", conversation_id=conv.id_externo) or {}
        detalles = datos.get("details") or {}
        if detalles.get("user_id"):
            conv.extra["user_id"] = str(detalles["user_id"])
        salida = []
        for m in datos.get("messages") or []:
            quien = m.get("user_type")
            if quien == BOT:
                continue
            salida.append(Mensaje(
                str(m.get("id")), ENTRANTE if quien in CLIENTE else SALIENTE,
                _texto(m.get("message")), _fecha(m.get("creation_time")),
                autor=_nombre(m), adjuntos=_adjuntos(m.get("attachments"))))
        return salida

    # --- Responder -----------------------------------------------------------
    def responder(self, cli: httpx.Client, conv: Conversacion, texto: str,
                  adjuntos=None) -> Mensaje:
        if adjuntos:
            raise ValueError("Ecooparts: enviar archivos todavía no está disponible.")
        texto = (texto or "").strip()
        if not texto:
            raise ValueError("El mensaje está vacío.")
        if len(texto) > MAX_TEXTO:
            raise ValueError(f"Ecooparts: como mucho {MAX_TEXTO} caracteres.")
        cliente = conv.extra.get("user_id") or ""
        if not cliente:
            self.mensajes(cli, conv)
            cliente = conv.extra.get("user_id") or ""
        self._llamar("send-message", conversation_id=conv.id_externo, message=escapar(texto),
                     conversation_status_code="false", queue="false", payload="false",
                     recipient_id=cliente)
        ahora = datetime.now(timezone.utc)
        return Mensaje(f"local-{ahora.timestamp():.0f}", SALIENTE, texto, ahora, autor="VOTools")
