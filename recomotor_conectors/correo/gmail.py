"""Gmail API (cuenta ventaonline@recomotor.com) con httpx, sin librerías de Google.

Documentación oficial: https://developers.google.com/gmail/api/reference/rest

Autorización OAuth 2.0 «app de escritorio» (loopback + PKCE):
- ``cred_gmail_cliente.json``: el JSON que da Google Cloud al crear el
  cliente OAuth «Aplicación de escritorio» (``{"installed": {...}}``). Es de
  la empresa: va en el paquete de credenciales compartidas.
- ``cred_gmail_token.json``: el refresh token de ESTE PC, que se crea la
  primera vez que alguien entra con la cuenta en el navegador
  (``autorizar``). Nunca va en el paquete.

Ámbito ``gmail.modify``: leer, marcar como leído y enviar (respuestas). No
permite borrar correos definitivamente.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import secrets
import socketserver
import threading
import time
import webbrowser
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Callable
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from recomotor_conectors.credencials import appdata_dir, leer_cred, leer_json

FICHERO_CLIENTE = "cred_gmail_cliente.json"
FICHERO_TOKEN = "cred_gmail_token.json"
SCOPE_GMAIL = "https://www.googleapis.com/auth/gmail.modify"
# Drive (07/11/2026): para dar un enlace público temporal a los archivos que se
# envían por respond.io. ``drive.file`` = solo los ficheros que crea VOTools.
SCOPE_DRIVE = "https://www.googleapis.com/auth/drive.file"
SCOPE = f"{SCOPE_GMAIL} {SCOPE_DRIVE}"   # una sola autorización para las dos
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
CUENTA = "ventaonline@recomotor.com"
_TIMEOUT = 30.0


class GmailError(RuntimeError):
    pass


class SinClienteGmailError(GmailError):
    """Falta el cliente OAuth de Google Cloud (cred_gmail_cliente.json)."""


class GmailSinAutorizarError(GmailError):
    """Este PC aún no ha entrado con la cuenta (o el permiso se ha retirado)."""


@dataclass(frozen=True)
class ClienteOAuth:
    client_id: str
    client_secret: str


def cargar_cliente() -> ClienteOAuth:
    # Vale el JSON tal cual lo baja Google ({"installed": {...}}) o los dos
    # campos escritos desde «Contraseñas…» (estos mandan).
    datos = leer_cred(FICHERO_CLIENTE)
    descargado = datos.get("installed") or datos.get("web") or {}
    cid = str(datos.get("client_id") or descargado.get("client_id") or "").strip()
    secreto = str(datos.get("client_secret") or descargado.get("client_secret") or "").strip()
    if not cid or not secreto:
        raise SinClienteGmailError(
            "Falta el cliente OAuth de Gmail (cred_gmail_cliente.json de Google Cloud).")
    return ClienteOAuth(cid, secreto)


def _guardar_token(datos: dict) -> None:
    (appdata_dir() / FICHERO_TOKEN).write_text(json.dumps(datos), encoding="utf-8")


def comprobar_cuenta(correo: str) -> None:
    """Solo vale la cuenta de trabajo: si se entra con otra (p. ej. la
    personal) no se guarda nada."""
    if correo.strip().lower() != CUENTA:
        raise GmailSinAutorizarError(
            f"Has entrado con {correo or 'otra cuenta'}; tiene que ser {CUENTA}.")


def autorizado() -> bool:
    return bool(leer_cred(FICHERO_TOKEN).get("refresh_token"))


# --- Primera autorización (navegador) ---------------------------------------

def _pkce() -> tuple[str, str]:
    verificador = secrets.token_urlsafe(64)
    reto = base64.urlsafe_b64encode(hashlib.sha256(verificador.encode()).digest())
    return verificador, reto.rstrip(b"=").decode()


def url_autorizacion(cliente: ClienteOAuth, redirect_uri: str, reto: str, estado: str) -> str:
    return AUTH_URL + "?" + urlencode({
        "client_id": cliente.client_id, "redirect_uri": redirect_uri,
        "response_type": "code", "scope": SCOPE, "access_type": "offline",
        "prompt": "consent", "code_challenge": reto, "code_challenge_method": "S256",
        "state": estado, "login_hint": CUENTA})


def autorizar(abrir: Callable[[str], object] = webbrowser.open, espera: float = 300.0) -> str:
    """Abre el navegador para entrar con la cuenta y guarda el refresh token.
    Devuelve el correo autorizado."""
    cliente = cargar_cliente()
    verificador, reto = _pkce()
    estado = secrets.token_urlsafe(16)
    recibido: dict[str, str] = {}

    class _Respuesta(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 — API de http.server
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            if "code" in q or "error" in q:
                recibido.update(q)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("<h3>VOTools: ya puedes cerrar esta pestaña.</h3>".encode())

        def log_message(self, *args):  # silencio
            pass

    with socketserver.TCPServer(("127.0.0.1", 0), _Respuesta) as servidor:
        redirect_uri = f"http://127.0.0.1:{servidor.server_address[1]}"
        hilo = threading.Thread(target=servidor.serve_forever, daemon=True)
        hilo.start()
        abrir(url_autorizacion(cliente, redirect_uri, reto, estado))
        limite = time.monotonic() + espera
        while not recibido and time.monotonic() < limite:
            time.sleep(0.2)
        servidor.shutdown()
    if not recibido:
        raise GmailSinAutorizarError("No se ha completado la entrada en Google a tiempo.")
    if recibido.get("error") or recibido.get("state") != estado:
        raise GmailSinAutorizarError(f"Google no ha dado permiso: {recibido.get('error', 'estado')}")
    with httpx.Client(timeout=_TIMEOUT) as cli:
        r = cli.post(TOKEN_URL, data={
            "code": recibido["code"], "client_id": cliente.client_id,
            "client_secret": cliente.client_secret, "redirect_uri": redirect_uri,
            "grant_type": "authorization_code", "code_verifier": verificador})
        datos = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or not datos.get("refresh_token"):
            raise GmailSinAutorizarError(f"Google no ha devuelto el permiso (HTTP {r.status_code}).")
        sesion = SesionGmail(cliente, datos["refresh_token"])
        sesion._guardar_acceso(datos)
        correo = str(sesion.perfil(cli).get("emailAddress", "")).lower()
    comprobar_cuenta(correo)
    _guardar_token({"refresh_token": datos["refresh_token"], "email": correo,
                    "scope": str(datos.get("scope") or "")})
    return correo


def tiene_permiso_drive() -> bool:
    """¿La autorización de este PC incluye Drive? Las anteriores al 07/11/2026 solo
    tienen Gmail: hay que volver a «Conectar Gmail»."""
    return SCOPE_DRIVE in str(leer_cred(FICHERO_TOKEN).get("scope") or "")


# --- Sesión -----------------------------------------------------------------

class SesionGmail:
    def __init__(self, cliente: ClienteOAuth | None = None, refresh_token: str | None = None):
        self.cliente = cliente or cargar_cliente()
        if refresh_token is None:
            refresh_token = str(leer_cred(FICHERO_TOKEN).get("refresh_token") or "")
        if not refresh_token:
            raise GmailSinAutorizarError("Este PC aún no ha entrado en Gmail con la cuenta.")
        self.refresh_token = refresh_token
        self._acceso = ""
        self._caduca = 0.0

    def _guardar_acceso(self, datos: dict) -> None:
        self._acceso = str(datos.get("access_token") or "")
        self._caduca = time.monotonic() + float(datos.get("expires_in") or 0) - 60

    def token(self, cli: httpx.Client) -> str:
        if self._acceso and time.monotonic() < self._caduca:
            return self._acceso
        try:
            r = cli.post(TOKEN_URL, data={
                "client_id": self.cliente.client_id, "client_secret": self.cliente.client_secret,
                "refresh_token": self.refresh_token, "grant_type": "refresh_token"},
                timeout=_TIMEOUT)
        except httpx.HTTPError as e:
            raise GmailError(f"Gmail: error de red al renovar el permiso: {e}") from None
        datos = r.json() if r.content else {}
        if r.status_code != 200 or not datos.get("access_token"):
            if datos.get("error") == "invalid_grant":
                raise GmailSinAutorizarError(
                    "El permiso de Gmail ha caducado o se ha retirado: vuelve a entrar.")
            raise GmailError(f"Gmail: no se ha podido renovar el permiso (HTTP {r.status_code}).")
        self._guardar_acceso(datos)
        return self._acceso

    def _pedir(self, cli: httpx.Client, metodo: str, ruta: str, **kwargs):
        for intento in range(2):
            try:
                r = cli.request(metodo, f"{API}{ruta}", timeout=_TIMEOUT,
                                headers={"Authorization": f"Bearer {self.token(cli)}"}, **kwargs)
            except httpx.HTTPError as e:
                raise GmailError(f"Gmail: error de red en {ruta}: {e}") from None
            if r.status_code == 401 and intento == 0:
                self._acceso = ""
                continue
            if r.status_code >= 400:
                raise GmailError(f"Gmail: HTTP {r.status_code} en {ruta}: {r.text[:200]}")
            return r.json() if r.content else {}
        raise GmailError("Gmail: permiso rechazado.")

    # --- Lectura ------------------------------------------------------------
    def perfil(self, cli: httpx.Client) -> dict:
        return self._pedir(cli, "GET", "/profile")

    def etiquetas(self, cli: httpx.Client) -> list[dict]:
        return self._pedir(cli, "GET", "/labels").get("labels") or []

    def ids_mensajes(self, cli: httpx.Client, etiqueta_id: str, *, solo_no_leidos: bool = True,
                     maximo: int = 100) -> list[dict]:
        """[{id, threadId}] de la etiqueta (los más recientes primero)."""
        params: list[tuple[str, str]] = [("labelIds", etiqueta_id)]
        if solo_no_leidos:
            params.append(("labelIds", "UNREAD"))
        salida: list[dict] = []
        pagina = None
        while len(salida) < maximo:
            p = params + [("maxResults", str(min(100, maximo - len(salida))))]
            if pagina:
                p.append(("pageToken", pagina))
            datos = self._pedir(cli, "GET", "/messages", params=p)
            salida.extend(datos.get("messages") or [])
            pagina = datos.get("nextPageToken")
            if not pagina:
                break
        return salida

    def mensaje_raw(self, cli: httpx.Client, mensaje_id: str) -> tuple[bytes, dict]:
        """(RFC 822 en bytes, metadatos {id, threadId, labelIds, internalDate})."""
        datos = self._pedir(cli, "GET", f"/messages/{mensaje_id}", params={"format": "raw"})
        raw = base64.urlsafe_b64decode(datos.get("raw", "") + "==")
        return raw, {k: datos.get(k) for k in ("id", "threadId", "labelIds", "internalDate")}

    def firma(self, cli: httpx.Client) -> str:
        """Firma HTML de la dirección principal (Gmail no la añade al enviar por API)."""
        for alias in self._pedir(cli, "GET", "/settings/sendAs").get("sendAs") or []:
            if alias.get("isPrimary"):
                return str(alias.get("signature") or "")
        return ""

    def remitentes_hilo(self, cli: httpx.Client, thread_id: str) -> list[tuple[str, int]]:
        """[(remitente en minúsculas, internalDate en ms)] de cada mensaje del hilo."""
        datos = self._pedir(cli, "GET", f"/threads/{thread_id}",
                            params=[("format", "metadata"), ("metadataHeaders", "From")])
        salida = []
        for m in datos.get("messages") or []:
            cabeceras = (m.get("payload") or {}).get("headers") or []
            remitente = next((h.get("value", "") for h in cabeceras
                              if str(h.get("name", "")).lower() == "from"), "")
            salida.append((parseaddr(remitente)[1].lower(), int(m.get("internalDate") or 0)))
        return salida

    def hay_mensajes(self, cli: httpx.Client, consulta: str) -> bool:
        """¿Algún mensaje que cumpla la búsqueda de Gmail (``q``)?"""
        datos = self._pedir(cli, "GET", "/messages", params={"q": consulta, "maxResults": "1"})
        return bool(datos.get("messages"))

    def ids_hilos(self, cli: httpx.Client, consulta: str, maximo: int = 200) -> list[str]:
        """Ids de los hilos que cumplen la búsqueda de Gmail (``q``), los más recientes primero."""
        salida: list[str] = []
        pagina = None
        while len(salida) < maximo:
            p = {"q": consulta, "maxResults": str(min(100, maximo - len(salida)))}
            if pagina:
                p["pageToken"] = pagina
            datos = self._pedir(cli, "GET", "/threads", params=p)
            salida.extend(str(h.get("id")) for h in datos.get("threads") or [] if h.get("id"))
            pagina = datos.get("nextPageToken")
            if not pagina:
                break
        return salida

    def hilo(self, cli: httpx.Client, thread_id: str) -> dict:
        """Hilo completo (``format=full``: cabeceras y cuerpo). Solo lee: no lo marca como leído."""
        return self._pedir(cli, "GET", f"/threads/{thread_id}", params={"format": "full"})

    # --- Escritura ----------------------------------------------------------
    def marcar_leido(self, cli: httpx.Client, mensaje_id: str) -> None:
        self._pedir(cli, "POST", f"/messages/{mensaje_id}/modify",
                    json={"removeLabelIds": ["UNREAD"]})

    def enviar(self, cli: httpx.Client, mensaje: EmailMessage, thread_id: str = "") -> dict:
        raw = base64.urlsafe_b64encode(mensaje.as_bytes()).decode()
        cuerpo = {"raw": raw}
        if thread_id:
            cuerpo["threadId"] = thread_id
        return self._pedir(cli, "POST", "/messages/send", json=cuerpo)


def normalizar_etiqueta(nombre: str) -> str:
    """Forma de búsqueda de Gmail: «Pedidos/B-Parts FAQ's» → «pedidos-b-parts-faq's»."""
    nombre = nombre.strip().lower()
    if nombre.startswith("label:"):
        nombre = nombre[len("label:"):]
    return "-".join(nombre.replace("/", " ").split())


def buscar_etiqueta(etiquetas: list[dict], nombre: str) -> dict | None:
    buscada = normalizar_etiqueta(nombre)
    return next((e for e in etiquetas if normalizar_etiqueta(str(e.get("name") or "")) == buscada),
                None)
