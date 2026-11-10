"""Chats de Recambiofacil (pedido por el usuario 08/11/2026).

La web (https://www.recambiofacil.com) tiene un chat propio (no SendBird).
Todo va con sesión PHP (cookie de sesión) y HTML tradicional.

1. Login: ``POST /login/action/actionIndex`` (form ``user=...&password=...``)
   → la web establece la cookie de sesión PHP.
2. Lista de conversaciones: ``GET /login/historicoConversaciones`` → HTML.
3. Mensajes: ``GET /login/action/actionChat?accion=abrirVentanaChat
   &conversacion={id}&tipoConversacion={tipo}&inicioConversacion={ref}
   &receptor={cod}&conversacionrf={rf}`` → fragmento HTML.
4. Enviar texto: ``POST /login/action/actionChat``
   con FormData: ``conversacion``, ``texto``, ``receptor``.
5. Enviar archivo: igual pero con campo ``fichero`` en lugar de ``texto``.

La web está protegida por Cloudflare → usamos curl-cffi para impersonar Chrome.
Si la sesión caduca (redirección al login) se re-loga automáticamente.
"""
from __future__ import annotations

import json
import mimetypes
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

_RE_CODIGO_INTERNO = re.compile(r'[Cc]odigo\s+interno[:\s]+(\d+)')

import httpx
from bs4 import BeautifulSoup

try:
    from curl_cffi.requests import RequestException as _CurlRequestException
except ImportError:
    class _CurlRequestException(Exception):  # noqa: N818
        pass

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

WEB = "https://www.recambiofacil.com"
URL_CHAT = f"{WEB}/login/historicoConversaciones"
FICHERO_CRED = "cred_recambiofacil.json"
FICHERO_SESION = "recambiofacil_sesion.json"
VENTANA_DIAS = 14
MAX_TEXTO = 5000
MAX_ADJUNTOS = 5
MAX_BYTES_ADJUNTO = 10 * 1024 * 1024
EXTENSIONES_ENVIO = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".pdf")
_TIMEOUT = 40.0
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_LOGIN_URL = f"{WEB}/home/action/actionLogin"
_CONV_URL = f"{WEB}/login/historicoConversaciones"
_CHAT_URL = f"{WEB}/login/action/actionChat"


def make_client(timeout: float = _TIMEOUT):
    try:
        from curl_cffi.requests import Session
        sess = Session(impersonate="chrome", timeout=timeout)
        sess.headers.update({"Accept-Language": "es-ES,es;q=0.9"})
        return sess
    except ImportError:
        return httpx.Client(timeout=timeout)


def cargar_credenciales() -> tuple[str, str]:
    datos = leer_json(appdata_dir() / FICHERO_CRED)
    usuario = str(datos.get("email") or datos.get("usuario") or "").strip()
    password = str(datos.get("password") or "")
    if not (usuario and password):
        raise SinCredencialesChatError(
            "Recambiofacil: falta el correo y la contraseña "
            "(Contraseñas → «Recambiofacil (chat web)»).")
    return usuario, password


def _fecha_relativa(texto: str) -> datetime | None:
    """«Hace 1 día», «Hace 2 horas», «Hace 49 min.» → datetime aproximado (UTC)."""
    ahora = datetime.now(timezone.utc)
    # Take only first line/word group (HTML malformed: td may contain extra text)
    t = texto.split("\n")[0].strip().lower()
    try:
        if "día" in t or "dia" in t:
            n = int(t.split()[1])
            return ahora - timedelta(days=n)
        if "hora" in t:
            n = int(t.split()[1])
            return ahora - timedelta(hours=n)
        if "min" in t:
            n = int(t.split()[1])
            return ahora - timedelta(minutes=n)
        if "semana" in t:
            n = int(t.split()[1])
            return ahora - timedelta(weeks=n)
        if "mes" in t:
            n = int(t.split()[1])
            return ahora - timedelta(days=n * 30)
    except (IndexError, ValueError):
        pass
    return ahora


def _fecha_msg(texto: str) -> datetime:
    """«DD/MM/YYYY HH:MM» → datetime UTC."""
    try:
        return datetime.strptime(texto.strip(), "%d/%m/%Y %H:%M").replace(
            tzinfo=timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc)


def _soup(html: str | bytes) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser")


class ConectorRecambiofacil:
    clave = "recambiofacil"
    nombre = "Recambiofacil"
    capacidades = Capacidades(leer=True, responder=True, via=VIA_API,
                              adjuntos=(IMAGEN, ARCHIVO))
    instantanea = False

    def __init__(self, credenciales: tuple[str, str] | None = None,
                 sesion_fichero: Path | None = None,
                 crear_cliente=None) -> None:
        self._usuario, self._password = credenciales or cargar_credenciales()
        self._fichero = sesion_fichero or (appdata_dir() / FICHERO_SESION)
        self._cookies: dict = {}
        s = leer_json(self._fichero)
        if s.get("cookies"):
            self._cookies = dict(s["cookies"])
        self._crear_cliente = crear_cliente or make_client
        self._cli = None

    def _cliente(self):
        if self._cli is None:
            self._cli = self._crear_cliente()
            if self._cookies:
                self._cli.cookies.update(self._cookies)
        return self._cli

    def _guardar(self) -> None:
        try:
            cookies = dict(self._cliente().cookies)
            self._fichero.write_text(
                json.dumps({"cookies": cookies}), encoding="utf-8")
        except OSError:
            pass

    def _login(self, cli) -> None:
        try:
            r = cli.post(_LOGIN_URL,
                         data={"accion": "login",
                               "user": self._usuario,
                               "password": self._password,
                               "recaptcha_response": ""},
                         headers={"User-Agent": _UA,
                                  "Referer": f"{WEB}/login/index",
                                  "Origin": WEB,
                                  "X-Requested-With": "XMLHttpRequest"},
                         timeout=_TIMEOUT, allow_redirects=False)
        except _HTTP_ERRORS as e:
            raise ChatConectorError(
                f"Recambiofacil: error de red al entrar: {e}") from None
        try:
            rj = r.json()
        except Exception:
            raise ChatConectorError("Recambiofacil: respuesta inesperada al entrar.")
        if rj.get("accion") == "error" or rj.get("accion") != "login":
            raise ChatConectorError(
                "Recambiofacil: el usuario o la contraseña no son correctos.")
        self._guardar()

    def _get(self, cli, url: str, **kwargs) -> str:
        """GET con sesión; re-loga si redirige al login."""
        for intento in range(2):
            try:
                r = cli.get(url, timeout=_TIMEOUT, allow_redirects=True,
                            headers={"User-Agent": _UA}, **kwargs)
            except _HTTP_ERRORS as e:
                raise ChatConectorError(
                    f"Recambiofacil: error de red: {e}") from None
            url_final = r.url if isinstance(r.url, str) else str(r.url)
            if "/login/" not in url_final:
                if intento == 0:
                    self._login(cli)
                    continue
                raise ChatConectorError(
                    "Recambiofacil: no se puede iniciar sesión.")
            if r.status_code >= 400:
                raise ChatConectorError(
                    f"Recambiofacil: HTTP {r.status_code} en {url}")
            return r.text
        raise ChatConectorError("Recambiofacil: sesión inválida.")

    def _post(self, cli, **kwargs) -> str:
        """POST al endpoint de chat; re-loga si caduca."""
        for intento in range(2):
            try:
                r = cli.post(_CHAT_URL, timeout=_TIMEOUT,
                             headers={"User-Agent": _UA,
                                      "Referer": URL_CHAT,
                                      "Origin": WEB}, **kwargs)
            except _HTTP_ERRORS as e:
                raise ChatConectorError(
                    f"Recambiofacil: error de red al enviar: {e}") from None
            url_final = r.url if isinstance(r.url, str) else str(r.url)
            if "/login/" not in url_final or r.status_code == 302:
                if intento == 0:
                    self._login(cli)
                    continue
                raise ChatConectorError(
                    "Recambiofacil: sesión caducada al enviar.")
            if r.status_code >= 400:
                raise ChatConectorError(
                    f"Recambiofacil: HTTP {r.status_code} al enviar")
            return r.text
        raise ChatConectorError("Recambiofacil: sesión inválida al enviar.")

    # --- Lectura ------------------------------------------------------------------

    def conversaciones(self, cli, desde: datetime | None) -> list[Conversacion]:
        html = self._get(self._cliente(), _CONV_URL)
        soup = _soup(html)
        limite = datetime.now(timezone.utc) - timedelta(days=VENTANA_DIAS)
        salida = []
        for btn in soup.select("button.abrir-chat"):
            conv = self._conv_de_boton(btn)
            if conv.pendiente or (conv.fecha_ultimo and conv.fecha_ultimo >= limite):
                salida.append(conv)
        return salida

    def _conv_de_boton(self, btn) -> Conversacion:
        tr = btn.find_parent("tr")
        tds = tr.find_all("td") if tr else []
        # tds[0] is malformed (unclosed) and contains all nested tds as children.
        # The date is the first NavigableString directly inside tds[0].
        fecha_txt = ""
        if tds:
            from bs4 import NavigableString
            fecha_txt = next(
                (s.strip() for s in tds[0].children if isinstance(s, NavigableString) and s.strip()),
                "")
        cliente = tds[1].get_text(strip=True) if len(tds) > 1 else ""
        asunto = tds[2].get_text(strip=True) if len(tds) > 2 else ""
        ultimo = tds[3].get_text(strip=True) if len(tds) > 3 else ""
        dot = btn.select_one(".blue-dot, .cantidad-mensajes")
        no_leidos = int(dot.get_text(strip=True) or 0) if dot else 0
        fecha = _fecha_relativa(fecha_txt)
        m = _RE_CODIGO_INTERNO.search(asunto)
        codigo_interno = m.group(1) if m else ""
        return Conversacion(
            plataforma=self.clave,
            id_externo=btn["data-id"],
            cliente=cliente,
            referencia=asunto,
            fecha_ultimo=fecha,
            ultimo_texto=ultimo,
            ultima_direccion=ENTRANTE if no_leidos > 0 else SALIENTE,
            no_leidos=no_leidos,
            url_portal=URL_CHAT,
            extra={"tipo": btn.get("data-tipo", "4"),
                   "cod": btn.get("data-cod", ""),
                   "ref": btn.get("data-ref", ""),
                   "rf": btn.get("data-rf", "0"),
                   "codigo_interno": codigo_interno})

    def mensajes(self, cli, conv: Conversacion) -> list[Mensaje]:
        extra = conv.extra
        raw = self._get(self._cliente(), _CHAT_URL, params={
            "accion": "abrirVentanaChat",
            "conversacion": conv.id_externo,
            "tipoConversacion": extra.get("tipo", "4"),
            "inicioConversacion": extra.get("ref", ""),
            "receptor": extra.get("cod", ""),
            "conversacionrf": extra.get("rf", "0"),
        })
        try:
            inner = json.loads(raw).get("result", raw)
        except (ValueError, AttributeError):
            inner = raw
        return self._parsear_mensajes(conv.id_externo, inner)

    _RE_FECHA_MD = re.compile(r"\d{2}/\d{2}/\d{4} \d{2}:\d{2}")

    def _parsear_mensajes(self, conv_id: str, html: str) -> list[Mensaje]:
        soup = _soup(html)
        salida = []
        for md in soup.select(".md"):
            clases = md.get("class") or []
            direccion = SALIENTE if "right" in clases else ENTRANTE
            texto_el = md.select_one(".mensajeori .texto")
            texto = texto_el.get_text(strip=True) if texto_el else ""
            # Date is in the <small> directly inside .md (not inside .mensajeori)
            fecha_el = next(
                (s for s in md.find_all("small")
                 if self._RE_FECHA_MD.search(s.get_text())), None)
            fecha_txt = fecha_el.get_text(strip=True) if fecha_el else ""
            fecha = _fecha_msg(fecha_txt) if fecha_txt else datetime.now(timezone.utc)
            adjuntos: list[Adjunto] = []
            for a in md.select("a[href]"):
                href = a.get("href", "")
                if href and not href.startswith("javascript"):
                    nombre = href.split("/")[-1].split("?")[0] or "archivo"
                    adjuntos.append(Adjunto(tipo_adjunto("", nombre), href, nombre))
            for img in md.select("img:not(.check-chat)"):
                src = img.get("src", "")
                if src:
                    nombre = src.split("/")[-1].split("?")[0] or "imagen"
                    adjuntos.append(Adjunto(IMAGEN, src, nombre))
            pseudo_id = (f"{conv_id}_{fecha.strftime('%Y%m%d%H%M')}"
                         f"_{hash(texto) % 10000:04d}")
            salida.append(Mensaje(pseudo_id, direccion, texto, fecha,
                                  adjuntos=adjuntos))
        return salida

    # --- Responder ----------------------------------------------------------------

    @staticmethod
    def _validar(rutas: list[Path]) -> None:
        if len(rutas) > MAX_ADJUNTOS:
            raise ValueError(f"Como mucho {MAX_ADJUNTOS} archivos por mensaje.")
        for r in rutas:
            if r.suffix.lower() not in EXTENSIONES_ENVIO:
                raise ValueError(f"{r.name}: en Recambiofacil solo imágenes y PDF.")
            if not r.is_file():
                raise ValueError(f"No se encuentra {r}.")
            if r.stat().st_size > MAX_BYTES_ADJUNTO:
                raise ValueError(f"{r.name} pasa de 10 MB.")

    def responder(self, cli, conv: Conversacion, texto: str,
                  adjuntos=None) -> Mensaje:
        rutas = [Path(a) for a in adjuntos or []]
        self._validar(rutas)
        texto = (texto or "").strip()
        if not texto and not rutas:
            raise ValueError("El mensaje está vacío.")
        if len(texto) > MAX_TEXTO:
            raise ValueError(f"Recambiofacil: como mucho {MAX_TEXTO} caracteres.")

        receptor = conv.extra.get("cod", "")
        conv_id = conv.id_externo
        cli = self._cliente()

        if texto:
            try:
                from curl_cffi import CurlMime
                mp = CurlMime()
                mp.addpart(name="conversacion", data=conv_id.encode())
                mp.addpart(name="texto", data=texto.encode())
                mp.addpart(name="receptor", data=receptor.encode())
                self._post(cli, multipart=mp)
            except ImportError:
                self._post(cli, data={"conversacion": conv_id,
                                      "texto": texto, "receptor": receptor})

        enviats: list[Adjunto] = []
        for r in rutas:
            mime = mimetypes.guess_type(r.name)[0] or "application/octet-stream"
            try:
                from curl_cffi import CurlMime
                mp = CurlMime()
                mp.addpart(name="conversacion", data=conv_id.encode())
                mp.addpart(name="receptor", data=receptor.encode())
                mp.addpart(name="fichero", data=r.read_bytes(),
                           filename=r.name, content_type=mime)
                self._post(cli, multipart=mp)
            except ImportError:
                self._post(cli, data={"conversacion": conv_id,
                                      "receptor": receptor},
                           files={"fichero": (r.name, r.read_bytes(), mime)})
            tipo = tipo_adjunto("", r.name, mime)
            enviats.append(Adjunto(tipo, "", r.name))

        ahora = datetime.now(timezone.utc)
        return Mensaje(f"local-{ahora.timestamp():.0f}", SALIENTE, texto, ahora,
                       autor="VOTools", adjuntos=enviats)
