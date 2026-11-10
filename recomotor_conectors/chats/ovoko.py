"""Chats de Ovoko (pedido por el usuario 08/11/2026).

El chat de vendedor (``https://recomotor.rrr.lt/v2/chat``) va sobre SendBird. La API
oficial de Ovoko (``api.rrr.lt``) no tiene mensajes. Cadena comprobada el 08/11/2026
(captura del usuario + código de la web + llamadas reales de solo lectura):

1. Login web: ``POST https://recomotor.rrr.lt/api/auth`` (JSON ``{username: <email>,
   password}``) → ``{"token": <JWT>, "refresh_token": …}`` (captura del usuario).
   La web guarda los dos en las cookies ``jwt_token`` y ``refresh_token`` y los
   renueva con ``/api/token/refresh``.
2. ``GET /v2/api/chat/init`` (con esas cookies) → ``{"token": <40 caracteres>}``: el
   token de SendBird del vendedor (verificado en la web abierta).
3. SendBird: ``POST /v3/users/{usuario}/session_key`` con ``{token, services,
   expiring_session}`` (y la cabecera ``Access-token``) → ``{key, expires_at,
   services}`` (del SDK que carga la web). Después REST con ``App-Id`` +
   ``Session-key``. Usuario ``SAAS-recomotor`` (visto en las llamadas reales).
4. Conversación = un anuncio × un comprador (``custom_type`` PART / OFFLINE_PART).

Si la clave de SendBird caduca se repite desde el paso 2 (y si el JWT ha caducado,
desde el 1): nadie tiene que copiar nada a mano.
"""

from __future__ import annotations

import json
import mimetypes
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uuid

import httpx

try:
    from curl_cffi.requests import RequestException as _CurlRequestException
except ImportError:
    class _CurlRequestException(Exception):  # noqa: N818
        """Placeholder when curl-cffi not installed; never raised."""

_HTTP_ERRORS = (httpx.HTTPError, _CurlRequestException)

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
from recomotor_conectors.credencials import appdata_dir, leer_json

WEB = "https://recomotor.rrr.lt"
APP_ID = "C3B91966-A56D-48C8-AFA2-ACF069E0D84A"
SENDBIRD = f"https://api-{APP_ID.lower()}.sendbird.com/v3"
USUARIO = "SAAS-recomotor"
URL_CHAT = f"{WEB}/v2/chat"
FICHERO_CRED = "cred_ovoko_web.json"
FICHERO_SESION = "ovoko_web_session.json"
VENTANA_DIAS = 14
MAX_TEXTO = 5000
MAX_ADJUNTOS = 10
MAX_BYTES_ADJUNTO = 25 * 1024 * 1024
EXTENSIONES_ENVIO = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".pdf")
_TIMEOUT = 40.0
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/131.0.0.0 Safari/537.36")


def make_client(timeout: float = _TIMEOUT):
    """Client HTTP que impersona Chrome per bypassar Cloudflare (curl-cffi).
    Fallback a httpx.Client si curl-cffi no està disponible."""
    try:
        from curl_cffi.requests import Session
        sess = Session(impersonate="chrome", timeout=timeout)
        sess.headers.update({"Accept-Language": "es-ES,es;q=0.9"})
        return sess
    except ImportError:
        return httpx.Client(timeout=timeout)


def cargar_credenciales() -> tuple[str, str]:
    datos = leer_json(appdata_dir() / FICHERO_CRED)
    email = str(datos.get("email") or "").strip()
    password = str(datos.get("password") or "")
    if not (email and password):
        raise SinCredencialesChatError(
            "Ovoko: falta el correo y la contraseña de la web (Contraseñas → «Ovoko (chat web)»).")
    return email, password


def _fecha_ms(valor) -> datetime:
    try:
        return datetime.fromtimestamp(int(valor) / 1000, tz=timezone.utc)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


def _json(valor) -> dict:
    if isinstance(valor, dict):
        return valor
    try:
        datos = json.loads(valor) if valor else {}
    except (TypeError, ValueError):
        return {}
    return datos if isinstance(datos, dict) else {}


# Ofertas de precio (visto de verdad 08/11/2026): mensaje MESG con custom_type
# «PRICE_NEGOTIATION_STARTED», texto «View offer on desktop.» y en ``data``
# ``{negotiation_id, offer_price: {amount, currency}, is_price_with_vat, is_counter,
# message_initiated_by: "buyer"…}``. Aceptar/rechazar va por la web de Ovoko
# (/v2/chat/accept-offer, /v2/chat/decline-offer), no por SendBird.
_ESTADOS_OFERTA = {"ACCEPTED": "✅ Oferta aceptada", "DECLINED": "❌ Oferta rechazada",
                   "REJECTED": "❌ Oferta rechazada", "EXPIRED": "⌛ Oferta caducada",
                   "CANCELLED": "Oferta cancelada", "CANCELED": "Oferta cancelada"}


def es_oferta(m: dict) -> bool:
    return str(m.get("custom_type") or "").startswith("PRICE_NEGOTIATION")


def _euros(cantidad, moneda: str = "EUR") -> str:
    try:
        valor = f"{float(cantidad):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    except (TypeError, ValueError):
        return ""
    return f"{valor} €" if moneda in ("", "EUR") else f"{valor} {moneda}"


def _punto(texto: str) -> str:
    """Punto final sin repetir el de «IVA incl.» («… IVA incl..» se veía mal)."""
    return texto if texto.endswith(".") else f"{texto}."


def texto_oferta(m: dict, precio_anuncio=None) -> str:
    datos = _json(m.get("data"))
    estado = str(m.get("custom_type") or "").removeprefix("PRICE_NEGOTIATION_")
    oferta = datos.get("offer_price") or {}
    precio = _euros(oferta.get("amount"), str(oferta.get("currency") or "EUR"))
    iva = " IVA incl." if datos.get("is_price_with_vat") else ""
    anuncio = f" (anuncio: {_euros(precio_anuncio)})" if _euros(precio_anuncio) else ""
    if estado in _ESTADOS_OFERTA:
        return _punto(f"{_ESTADOS_OFERTA[estado]}" + (f": {precio}{iva}" if precio else ""))
    if datos.get("message_initiated_by") == "seller":
        return _punto(f"💶 Has enviado una oferta: {precio}{iva}")
    return f"💶 El comprador envió una oferta: {precio}{iva}{anuncio}."


def _token_de(r: httpx.Response) -> str | None:
    """``{"token": …}`` (JSON) o el turbo-stream de React Router de ``init.data``:
    ``[{"_1":2},"api_chat_init",{"_3":4},"data",{"_5":6},"token","16b7…"]``."""
    try:
        datos = r.json()
    except ValueError:
        return None
    if isinstance(datos, dict):
        return datos.get("token") or None
    if isinstance(datos, list) and "token" in datos:
        i = datos.index("token")
        valor = datos[i + 1] if i + 1 < len(datos) else None
        return valor if isinstance(valor, str) and valor else None
    return None


def _sesion_caducada(r: httpx.Response) -> bool:
    """SendBird: 400302 / 400309 / 400310 = clave de sesión caducada o no válida."""
    try:
        codigo = int((r.json() or {}).get("code") or 0)
    except (ValueError, TypeError):
        codigo = 0
    return r.status_code == 401 or codigo in (400302, 400309, 400310)


class ConectorOvoko:
    clave = "ovoko"
    nombre = "Ovoko"
    capacidades = Capacidades(leer=True, responder=True, via=VIA_API, adjuntos=(IMAGEN, ARCHIVO))
    instantanea = True

    def __init__(self, credenciales: tuple[str, str] | None = None,
                 sesion_fichero: Path | None = None,
                 crear_cliente=None) -> None:
        self._email, self._password = credenciales or cargar_credenciales()
        self._fichero = sesion_fichero or (appdata_dir() / FICHERO_SESION)
        s = leer_json(self._fichero)
        self._jwt = str(s.get("jwt") or "")
        self._refresh = str(s.get("refresh") or "")
        self._sb_key = str(s.get("sb_key") or "")
        self._crear_cliente = crear_cliente or make_client
        self._cli = None

    def _cliente(self):
        if self._cli is None:
            self._cli = self._crear_cliente()
        return self._cli

    def _secretos(self, texto: str) -> str:
        for s in (self._password, self._jwt, self._refresh, self._sb_key):
            if s:
                texto = texto.replace(s, "<oculto>")
        return texto

    def _guardar(self) -> None:
        try:
            self._fichero.write_text(json.dumps(
                {"jwt": self._jwt, "refresh": self._refresh, "sb_key": self._sb_key}),
                encoding="utf-8")
        except OSError:
            pass

    # --- Web de Ovoko -------------------------------------------------------------
    def _login(self, cli: httpx.Client) -> None:
        try:
            r = cli.post(f"{WEB}/api/auth", timeout=_TIMEOUT,
                         json={"username": self._email, "password": self._password},
                         headers={"User-Agent": _UA, "Accept": "application/json",
                                  "Origin": WEB, "Referer": f"{WEB}/v2/login",
                                  "X-FE-Request-Id": str(uuid.uuid4())})
        except _HTTP_ERRORS as e:
            raise ChatConectorError(f"Ovoko: error de red al entrar: {e}") from None
        if r.status_code == 401:
            raise ChatConectorError("Ovoko: el correo o la contraseña de la web no son correctos.")
        try:
            datos = r.json() if r.status_code == 200 and r.content else {}
        except ValueError:
            datos = {}
        if not datos.get("token"):
            raise ChatConectorError(f"Ovoko: no se ha podido entrar (HTTP {r.status_code}).")
        self._jwt, self._refresh = str(datos["token"]), str(datos.get("refresh_token") or "")
        self._guardar()

    def _token_sendbird(self, cli: httpx.Client) -> str:
        estado = 0
        for intento in range(2):
            if not self._jwt:
                self._login(cli)
            try:
                r = cli.get(f"{WEB}/v2/api/chat/init", timeout=_TIMEOUT, allow_redirects=False,
                            headers={"User-Agent": _UA, "Accept": "application/json",
                                     "Authorization": f"Bearer {self._jwt}",
                                     # La página lee el JWT de estas cookies (como la web).
                                     "Cookie": f"jwt_token={self._jwt}; "
                                               f"refresh_token={self._refresh}"})
            except httpx.HTTPError as e:
                raise ChatConectorError(f"Ovoko: error de red en el chat: {e}") from None
            estado = r.status_code
            token = _token_de(r) if r.status_code == 200 else None
            if not token and r.status_code == 200:
                # Como la web: ``init.data`` en formato turbo-stream (captura del usuario).
                r = cli.get(f"{WEB}/v2/api/chat/init.data", params={"_routes": "api_chat_init"},
                            timeout=_TIMEOUT, allow_redirects=False, headers={
                                "User-Agent": _UA, "Referer": URL_CHAT,
                                "Cookie": f"jwt_token={self._jwt}; refresh_token={self._refresh}"})
                token = _token_de(r) if r.status_code == 200 else None
            if token:
                return str(token)
            if intento == 0:            # JWT caducado (401 o la web manda al login)
                self._jwt = ""
        raise ChatConectorError(f"Ovoko: no se ha podido abrir el chat (HTTP {estado}).")

    def _clave_sendbird(self, cli: httpx.Client) -> None:
        token = self._token_sendbird(cli)
        try:
            r = cli.post(f"{SENDBIRD}/users/{USUARIO}/session_key", timeout=_TIMEOUT,
                         json={"token": token, "services": ["chat"], "expiring_session": True},
                         headers={"App-Id": APP_ID, "Access-token": token,
                                  "Content-Type": "application/json; charset=utf-8"})
        except httpx.HTTPError as e:
            raise ChatConectorError(f"Ovoko: error de red con SendBird: {e}") from None
        try:
            key = (r.json() or {}).get("key") if r.status_code == 200 else None
        except ValueError:
            key = None
        if not key:
            raise ChatConectorError(f"Ovoko: SendBird no ha dado la sesión (HTTP {r.status_code}).")
        self._sb_key = str(key)
        self._guardar()

    def _sb(self, cli: httpx.Client, metodo: str, ruta: str, **kwargs) -> dict:
        extra = kwargs.pop("headers", {})
        # curl_cffi usa CurlMime en lloc de 'files'; convertim si cal.
        if "files" in kwargs:
            files = kwargs.pop("files")
            fields = kwargs.pop("data", {})
            try:
                from curl_cffi import CurlMime
                mp = CurlMime()
                for k, v in fields.items():
                    mp.addpart(name=k, data=str(v).encode())
                for k, (filename, content, content_type) in files.items():
                    mp.addpart(name=k, data=content, filename=filename,
                               content_type=content_type)
                kwargs["multipart"] = mp
            except ImportError:
                kwargs["files"] = files
                if fields:
                    kwargs["data"] = fields
        for intento in range(2):
            if not self._sb_key:
                self._clave_sendbird(cli)
            try:
                r = cli.request(metodo, f"{SENDBIRD}{ruta}", timeout=_TIMEOUT,
                                headers={"App-Id": APP_ID, "Session-key": self._sb_key, **extra},
                                **kwargs)
            except _HTTP_ERRORS as e:
                raise ChatConectorError(f"Ovoko: error de red con SendBird: {e}") from None
            if r.status_code in (400, 401, 403) and intento == 0 and _sesion_caducada(r):
                self._sb_key = ""
                continue
            if r.status_code >= 400:
                raise ChatConectorError(self._secretos(
                    f"Ovoko (SendBird): HTTP {r.status_code}: {r.text[:200]}"))
            return r.json() if r.content else {}
        raise ChatConectorError("Ovoko: la sesión de SendBird no es válida.")

    # --- Ofertes de preu ----------------------------------------------------------
    def _web_post(self, ruta: str, cuerpo: dict) -> dict:
        """POST autenticat a la web d'Ovoko (JWT). Re-loga si caduca (401)."""
        cli = self._cliente()
        for intento in range(2):
            if not self._jwt:
                self._login(cli)
            try:
                r = cli.post(f"{WEB}{ruta}", data=json.dumps(cuerpo), timeout=_TIMEOUT,
                             headers={"User-Agent": _UA, "Accept": "application/json",
                                      "Content-Type": "application/json",
                                      "Authorization": f"Bearer {self._jwt}",
                                      "Cookie": f"jwt_token={self._jwt}; "
                                                f"refresh_token={self._refresh}"})
            except _HTTP_ERRORS as e:
                raise ChatConectorError(f"Ovoko: error de red: {e}") from None
            if r.status_code == 401 and intento == 0:
                self._jwt = ""
                continue
            if r.status_code >= 400:
                raise ChatConectorError(
                    f"Ovoko: HTTP {r.status_code} en {ruta}: {r.text[:200]}")
            try:
                return r.json() if r.content else {}
            except ValueError:
                return {}
        raise ChatConectorError("Ovoko: sesión caducada al realizar la acción.")

    def aceptar_oferta(self, negotiation_id: str, part_sku: str) -> None:
        self._web_post("/v2/chat/accept-offer.data",
                       {"external_id": negotiation_id, "part_sku": part_sku})

    def rechazar_oferta(self, negotiation_id: str, part_sku: str) -> None:
        self._web_post("/v2/chat/decline-offer.data",
                       {"external_id": negotiation_id, "part_sku": part_sku})

    def contraoferta(self, part_sku: str, buyer_id: str, precio_eur: float,
                     currencies: list[str] | None = None) -> None:
        self._web_post("/v2/chat/seller-offers.data", {
            "partSKU": part_sku,
            "buyer_id": buyer_id,
            "currencies": currencies or ["EUR"],
            "entity_value": part_sku,
            "price": {"amount": precio_eur, "currency": "EUR"},
            "is_price_with_vat": True,
            "is_vat_applicable": True,
            "vat_rate": "21",
        })

    # --- Lectura -------------------------------------------------------------------
    def conversaciones(self, cli: httpx.Client, desde: datetime | None) -> list[Conversacion]:
        datos = self._sb(self._cliente(), "GET", f"/users/{USUARIO}/my_group_channels", params={
            # Sin ``custom_types``: con «PART,OFFLINE_PART» SendBird devolvía 0 canales
            # (comprobado 08/11/2026); sin filtro vienen todos y son PART.
            "limit": "100", "order": "latest_last_message", "show_member": "true",
            "show_empty": "false"})
        limite = datetime.now(timezone.utc) - timedelta(days=VENTANA_DIAS)
        salida = []
        for canal in datos.get("channels") or []:
            conv = self._conv(canal)
            if conv.pendiente or (conv.fecha_ultimo and conv.fecha_ultimo >= limite):
                salida.append(conv)
        return salida

    def _conv(self, canal: dict) -> Conversacion:
        ultimo = canal.get("last_message") or {}
        autor = (ultimo.get("user") or {}).get("user_id") or ""
        membres = canal.get("members") or []
        # El canal té 3 membres: SAAS-recomotor (nosaltres), MARKETPLACE-... (comprador) i
        # Ovoko (bot de la plataforma). Cal buscar explícitament el MARKETPLACE-.
        comprador = next((m for m in membres
                          if str(m.get("user_id") or "").startswith("MARKETPLACE-")), {})
        anuncio = _json(canal.get("data"))
        precio = ((anuncio.get("item") or {}).get("price") or {}).get("amount")
        texto = str(ultimo.get("message") or "")
        if ultimo.get("type") == "FILE":
            nombre = str(ultimo.get("name") or (ultimo.get("file") or {}).get("name") or "")
            texto = f"[{tipo_adjunto('', nombre)}]"
        elif es_oferta(ultimo):
            texto = texto_oferta(ultimo, precio)
        return Conversacion(
            plataforma=self.clave, id_externo=str(canal.get("channel_url")),
            cliente=str(comprador.get("nickname") or "Comprador de Ovoko"),
            referencia=str(canal.get("name") or ""),
            fecha_ultimo=_fecha_ms(ultimo.get("created_at") or canal.get("created_at")),
            ultimo_texto=texto,
            ultima_direccion=SALIENTE if autor == USUARIO else ENTRANTE,
            no_leidos=int(canal.get("unread_message_count") or 0),
            estado_plataforma=str(canal.get("custom_type") or ""), url_portal=URL_CHAT,
            extra={"precio_anuncio": str(precio or ""),
                   "id_pieza_ovoko": f"rmt{anuncio.get('id') or ''}",
                   "url_anuncio": str(anuncio.get("mp_url") or ""),
                   "buyer_id": str(comprador.get("user_id") or ""),
                   "currencies": list(anuncio.get("currencies") or ["EUR"])})

    def mensajes(self, cli: httpx.Client, conv: Conversacion) -> list[Mensaje]:
        datos = self._sb(self._cliente(), "GET", f"/group_channels/{conv.id_externo}/messages", params={
            "message_ts": "9999999999999", "prev_limit": "100", "next_limit": "0",
            "include": "true", "reverse": "false"})
        salida = []
        for m in datos.get("messages") or []:
            if m.get("type") == "ADMM":            # avisos del sistema de Ovoko
                continue
            usuario = m.get("user") or {}
            adjuntos = []
            if m.get("type") == "FILE":
                f = m.get("file") or {}
                nombre = str(f.get("name") or m.get("name") or "archivo")
                adjuntos.append(Adjunto(tipo_adjunto("", nombre, str(f.get("type") or "")),
                                        str(f.get("url") or m.get("url") or ""), nombre))
            texto = str(m.get("message") or "")
            orig = {}
            if es_oferta(m):        # el texto de SendBird es solo «View offer on desktop.»
                datos_oferta = _json(m.get("data"))
                texto = texto_oferta(m, conv.extra.get("precio_anuncio"))
                estado = str(m.get("custom_type") or "").removeprefix("PRICE_NEGOTIATION_")
                nid = str(datos_oferta.get("negotiation_id") or "")
                if nid and estado == "STARTED":
                    orig = {"negotiation_id": nid, "precio_oferta": texto}
                elif estado in _ESTADOS_OFERTA:
                    orig = {"oferta_cerrada": True}
            salida.append(Mensaje(
                str(m.get("message_id")),
                SALIENTE if usuario.get("user_id") == USUARIO else ENTRANTE,
                texto, _fecha_ms(m.get("created_at")),
                autor=str(usuario.get("nickname") or ""), adjuntos=adjuntos,
                original=orig, idioma="ES" if es_oferta(m) else ""))
        return salida

    # --- Responder -----------------------------------------------------------------
    @staticmethod
    def _validar(rutas: list[Path]) -> None:
        if len(rutas) > MAX_ADJUNTOS:
            raise ValueError(f"Como mucho {MAX_ADJUNTOS} archivos por mensaje.")
        for r in rutas:
            if r.suffix.lower() not in EXTENSIONES_ENVIO:
                raise ValueError(f"{r.name}: en Ovoko solo imágenes y PDF.")
            if not r.is_file():
                raise ValueError(f"No se encuentra {r}.")
            if r.stat().st_size > MAX_BYTES_ADJUNTO:
                raise ValueError(f"{r.name} pasa de 25 MB.")

    def responder(self, cli: httpx.Client, conv: Conversacion, texto: str,
                  adjuntos=None) -> Mensaje:
        rutas = [Path(a) for a in adjuntos or []]
        self._validar(rutas)
        texto = (texto or "").strip()
        if not texto and not rutas:
            raise ValueError("El mensaje está vacío.")
        if len(texto) > MAX_TEXTO:
            raise ValueError(f"Ovoko: como mucho {MAX_TEXTO} caracteres.")
        ruta_msg = f"/group_channels/{conv.id_externo}/messages"
        if texto:
            self._sb(self._cliente(), "POST", ruta_msg, json={
                "message_type": "MESG", "user_id": USUARIO, "message": texto})
        enviados = []
        for r in rutas:
            mime = mimetypes.guess_type(r.name)[0] or "application/octet-stream"
            res = self._sb(self._cliente(), "POST", ruta_msg,
                           data={"message_type": "FILE", "user_id": USUARIO},
                           files={"file": (r.name, r.read_bytes(), mime)})
            url = str((res.get("file") or {}).get("url") or res.get("url") or "")
            tipo = tipo_adjunto("", r.name, mime)
            enviados.append(Adjunto(tipo, url, r.name, local=str(r) if tipo == IMAGEN else ""))
        ahora = datetime.now(timezone.utc)
        return Mensaje(f"local-{ahora.timestamp():.0f}", SALIENTE, texto, ahora,
                       autor="VOTools", adjuntos=enviados)
