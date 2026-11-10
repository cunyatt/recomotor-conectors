"""Chats de Ecooparts (pedido por el usuario 07/11/2026).

La pantalla «Mensajes» del backoffice (``/backoffice/?pag=msg``) es un iframe con
Support Board 3.6 (``/chat/admin.php``). Comprobado de verdad el 07/11/2026 con la
sesión del backoffice (la misma de ``recomotor_conectors.marketplaces.ecooparts``):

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

Archivos (de ``main.min.js``, ``SBF.upload`` + ``SBChat.uploadResponse``): se suben
con ``POST /chat/include/upload.php`` (multipart, solo el campo ``file``; vale con
las cookies) -> ``["success", url]`` (o ``["success", "extension_error"]``). El
adjunto es ``[nombre, url]`` con el nombre = final de la URL, y va en
``send-message`` como ``attachments[0][]=nombre&attachments[0][]=url`` (como lo
serializa jQuery). Máximo 64 MB (``max_file_size`` de la cuenta).

Archivar = ``update-conversation-status`` con ``status_code=3`` (botón «Archive» de
la web, ``admin.js``); sale de la bandeja (``status_code=0``).

Las respuestas automáticas del bot no se enseñan: son siempre el mismo texto y,
como llegan después del mensaje del cliente, harían parecer respondida una
conversación pendiente.
"""

from __future__ import annotations

import html
import json
import mimetypes
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx

from recomotor_conectors.chats.errores import ChatConectorError, SinCredencialesChatError
from recomotor_conectors.chats.modelo import (
    ARCHIVO,
    ENTRANTE,
    IMAGEN,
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
SUBIDA = f"{BASE}/chat/include/upload.php"
EXTENSIONES_ENVIO = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".pdf")
MAX_ADJUNTOS = 10
MAX_BYTES_ADJUNTO = 64 * 1024 * 1024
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


def formulario(campos: dict) -> str:
    """Cuerpo ``application/x-www-form-urlencoded`` como lo arma jQuery: una lista
    repite el campo (``language[]=es&language[]=admin``)."""
    pares = []
    for clave, valor in campos.items():
        for v in (valor if isinstance(valor, (list, tuple)) else [valor]):
            pares.append((clave, "" if v is None else str(v)))
    return urlencode(pares)


def escapar(texto: str) -> str:
    """Como ``SBF.escape`` de la web."""
    for viejo, nuevo in (("<", "&lt;"), ("javascript:", ""), ("onload=", ""),
                         ("onclick=", ""), ("onerror=", "")):
        texto = texto.replace(viejo, nuevo)
    return texto


class ConectorEcooparts:
    clave = "ecooparts"
    nombre = "Ecooparts"
    capacidades = Capacidades(leer=True, responder=True, via=VIA_API,
                              adjuntos=(IMAGEN, ARCHIVO))
    instantanea = True   # cada consulta devuelve la bandeja entera (ventana de días)

    def __init__(self, sesion=None, crear_cliente=None) -> None:
        from recomotor_conectors.marketplaces.ecooparts import client as ec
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
            cuerpo = formulario({"function": funcion, "login-cookie": self._sb_login,
                                 "user_id": self._agente, "language[]": ["es", "admin"],
                                 **datos})
            cli = self._cliente()
            cabeceras = {**self._ec._HEADERS_BASE, "X-Requested-With": "XMLHttpRequest",
                         "Referer": f"{BASE}/chat/admin.php",
                         "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}
            try:
                # curl-cffi convierte una lista en su texto («['a', 'b']»): el cuerpo
                # se arma aquí, igual que jQuery (bug real 07/11/2026: los adjuntos
                # llegaron como texto).
                if self._ec._es_curl_cffi(cli):
                    r = cli.post(AJAX, data=cuerpo, headers=cabeceras)
                else:
                    r = cli.post(AJAX, content=cuerpo, headers=cabeceras)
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

    # --- Gestión ----------------------------------------------------------------
    def cerrar(self, cli: httpx.Client, conv: Conversacion) -> None:
        """Archivar (como el botón de la web)."""
        self._llamar("update-conversation-status", conversation_id=conv.id_externo,
                     status_code="3")

    # --- Responder -----------------------------------------------------------
    def _subir(self, ruta: Path) -> tuple[str, str]:
        """Sube un archivo como la web y devuelve el adjunto (nombre, url)."""
        if not self._sb_login:
            self._entrar()
        mime = mimetypes.guess_type(ruta.name)[0] or "application/octet-stream"
        try:
            r = self._ec._post_multipart(
                self._cliente(), SUBIDA, {}, "file", ruta.name, ruta.read_bytes(), mime,
                {**self._ec._HEADERS_BASE, "X-Requested-With": "XMLHttpRequest",
                 "Referer": f"{BASE}/chat/admin.php"}, 120)
        except self._ec._HTTP_ERRORS as e:
            raise ChatConectorError(f"Ecooparts: error de red subiendo {ruta.name}: {e}") from None
        try:
            datos = json.loads(r.text)
        except ValueError:
            raise ChatConectorError(f"Ecooparts: no se ha podido subir {ruta.name} "
                                    f"(HTTP {r.status_code}).") from None
        if not (isinstance(datos, list) and len(datos) > 1 and datos[0] == "success"):
            raise ChatConectorError(f"Ecooparts: no se ha podido subir {ruta.name}: "
                                    f"{str(datos)[:150]}")
        if datos[1] == "extension_error":
            raise ValueError(f"{ruta.name}: Ecooparts no admite este tipo de archivo.")
        url = str(datos[1])
        return url.rsplit("/", 1)[-1], url

    @staticmethod
    def _validar_adjuntos(rutas: list[Path]) -> None:
        if len(rutas) > MAX_ADJUNTOS:
            raise ValueError(f"Como mucho {MAX_ADJUNTOS} archivos por mensaje.")
        for r in rutas:
            if r.suffix.lower() not in EXTENSIONES_ENVIO:
                raise ValueError(f"{r.name}: en Ecooparts solo imágenes y PDF.")
            if not r.is_file():
                raise ValueError(f"No se encuentra {r}.")
            if r.stat().st_size > MAX_BYTES_ADJUNTO:
                raise ValueError(f"{r.name} pasa de 64 MB (límite de Ecooparts).")

    def responder(self, cli: httpx.Client, conv: Conversacion, texto: str,
                  adjuntos=None) -> Mensaje:
        rutas = [Path(a) for a in adjuntos or []]
        self._validar_adjuntos(rutas)
        texto = (texto or "").strip()
        if not texto and not rutas:
            raise ValueError("El mensaje está vacío.")
        if len(texto) > MAX_TEXTO:
            raise ValueError(f"Ecooparts: como mucho {MAX_TEXTO} caracteres.")
        cliente = conv.extra.get("user_id") or ""
        if not cliente:
            self.mensajes(cli, conv)
            cliente = conv.extra.get("user_id") or ""
        subidos = [(self._subir(r), r) for r in rutas]   # todos antes de enviar nada
        campos = {f"attachments[{i}][]": [nombre, url]
                  for i, ((nombre, url), _r) in enumerate(subidos)}
        self._llamar("send-message", conversation_id=conv.id_externo, message=escapar(texto),
                     conversation_status_code="false", queue="false", payload="false",
                     recipient_id=cliente, **campos)
        ahora = datetime.now(timezone.utc)
        adjuntos_msg = []
        for (nombre, url), r in subidos:
            tipo = tipo_adjunto("", nombre)
            adjuntos_msg.append(Adjunto(tipo, url if url.startswith("http") else f"{BASE}{url}",
                                        nombre, local=str(r) if tipo == IMAGEN else ""))
        return Mensaje(f"local-{ahora.timestamp():.0f}", SALIENTE, texto, ahora, autor="VOTools",
                       adjuntos=adjuntos_msg)


_RE_ID_PIEZA = re.compile(r"\s*(\d{4,})\s*-")


def id_pieza(conv: Conversacion) -> str:
    """Las conversaciones de un anuncio llevan en el título «<id> - <pieza>»: ese id
    es el ``id_referencia_plataforma`` de la pieza en el ERP (usuario 07/11/2026)."""
    m = _RE_ID_PIEZA.match(conv.referencia or "")
    return m.group(1) if m else ""
