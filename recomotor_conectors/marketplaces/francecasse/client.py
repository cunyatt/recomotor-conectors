"""Client FranceCasse (portal venedor pro.francecasse.fr) — flux "marcar enviado".
Standalone, sense importar RecomotorTools. Només backoffice web (no hi ha API):
PrestaShop + mòdul JMarketplace, sessió per cookie i respostes en HTML.

Credencials: %APPDATA%\\RecomotorAHK\\cred_francecasse.json
  {"email": "...", "password": "..."}

Caché de sessió: %APPDATA%\\RecomotorAHK\\francecasse_session.json
  {"cookies": [{"name": "...", "value": "...", "domain": "...", "path": "/"}]}
  — validada contra la llista de comandes abans de reutilitzar.

Endpoints, confirmats amb captures reals a Chrome (02/10/2026):
  GET  https://boutique.francecasse.fr/connexion?back=my-account
       Form #login-form amb hidden `cache` (sembla un timestamp, no un token
       CSRF), `back`, `submitLogin`.
  POST https://boutique.francecasse.fr/connexion?back=my-account
       Camps: email, password, submitLogin=1, back=my-account, cache.
       Èxit: redirigeix a https://pro.francecasse.fr/espace-pro.
       Error: 200 amb "Échec d'authentification" (sense redirect).
  GET  https://pro.francecasse.fr/module/jmarketplace/orders[?page=N][&search_order=X]
       Llista de comandes (HTML), 20 per pàgina, paginat amb ?page=N. Cada fila:
       data | client | referència (9 lletres) | provenance | total | estat | link
       `?id_order=<N>`. Estats: "Paiement accepté" (pendent), "Expédié", "Annulé".
  GET  https://pro.francecasse.fr/module/jmarketplace/orders?id_order=<N>
       Detall. Conté el form d'enviament (carrier_name, id_order_carrier hidden,
       tracking_number, botó submitShippingNumber) i #form-edit-order (estat).
  POST https://pro.francecasse.fr/module/jmarketplace/orders?id_order=<N>
       Camps: carrier_name, id_order_carrier, tracking_number,
       submitShippingNumber (botó sense value → buit).
       UN SOL POST desa transportista+tracking I passa l'estat a "Expédié"
       (confirmat amb la comanda real id_order=49572; no cal enviar submitState).
       Resposta: 200 amb la pàgina de detall refrescada.

L'`id_order` (N de la URL, p.ex. 49572) coincideix amb `codigo_pedido` de la
venda a VentaOnline (plataforma_id=25, "France Casse"). No és la referència de
9 lletres.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

from recomotor_conectors.credencials import appdata_dir, leer_cred, leer_json, origen_cred

try:
    from curl_cffi.requests import RequestException as _CurlRequestException
except ImportError:
    class _CurlRequestException(Exception):  # noqa: N818
        """Placeholder when curl-cffi not installed; never raised."""

_HTTP_ERRORS = (httpx.HTTPError, _CurlRequestException)

BASE_BOUTIQUE = "https://boutique.francecasse.fr"
BASE_PRO = "https://pro.francecasse.fr"
_LOGIN_URL = f"{BASE_BOUTIQUE}/connexion"
_LOGIN_BACK = "my-account"
ORDERS_URL = f"{BASE_PRO}/module/jmarketplace/orders"
_TIMEOUT = 30.0

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
       "AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/128.0.0.0 Safari/537.36")
_HEADERS_BASE: dict[str, str] = {
    "User-Agent": _UA,
    "Accept-Language": "fr-FR,fr;q=0.9,es;q=0.8,en;q=0.7",
}

# plataforma_id de "France Casse" a VentaOnline (confirmat 02/10/2026).
VO_PLATAFORMA_ID = 25

# Textos d'estat tal com els mostra la llista (i el <select> del detall).
ESTADO_PENDENT = "Paiement accepté"
ESTADO_ENVIADO = "Expédié"
ESTADO_CANCELADO = "Annulé"
ID_ESTADO_ENVIADO = 4  # <option value="4"> Expédié

# VO transportista_id → text lliure de `carrier_name`. L'usuari demana
# "DHL Express" per a DHL (ids 22 i 39, igual que RicambiPro); 28 = DB Schenker.
CARRIER_NAME_MAP: dict[int, str] = {22: "DHL Express", 39: "DHL Express",
                                    28: "DB Schenker"}

_TXT_LOGIN_FALLIT = "Échec d'authentification"
_TXT_LLISTA_OK = "Gestion de vos commandes"


# --- Errors -----------------------------------------------------------------

class SinCredencialesFranceCasseError(RuntimeError):
    """Falta %APPDATA%\\RecomotorAHK\\cred_francecasse.json."""


class FranceCasseLoginError(RuntimeError):
    """No s'ha pogut iniciar sessió a FranceCasse."""


class FranceCasseError(RuntimeError):
    """Resposta inesperada o error de xarxa."""


class PedidoFranceCasseNoEncontradoError(RuntimeError):
    """L'id_order no existeix (o no és nostre) a FranceCasse."""


class FranceCasseBloqueadoCloudflareError(FranceCasseLoginError):
    """Cloudflare respon amb un repte anti-bot (403 + `cf-mitigated: challenge`)
    a clients que no són un navegador real. No s'intenta saltar-se'l: cal que
    FranceCasse permeti l'accés (allowlist / API) — veure missatge."""


_MSG_CLOUDFLARE = (
    "FranceCasse: Cloudflare bloqueja l'accés automàtic (repte anti-bot, "
    "403 'cf-mitigated: challenge'). El client no el pot superar; cal demanar "
    "a FranceCasse que permeti l'accés del compte/IP (o que ofereixin una API).")


def _es_repte_cloudflare(r: httpx.Response) -> bool:
    return (r.status_code in (403, 429, 503)
            and r.headers.get("cf-mitigated", "").lower() == "challenge")


# --- Credencials / sessió ---------------------------------------------------

def _cred_path() -> Path:
    return appdata_dir() / "cred_francecasse.json"


def _session_path() -> Path:
    return appdata_dir() / "francecasse_session.json"


def cargar_credenciales() -> tuple[str, str]:
    """(email, password)"""
    data = leer_cred("cred_francecasse.json")
    email = str(data.get("email") or data.get("username") or "").strip()
    password = str(data.get("password") or "").strip()
    if not (email and password):
        raise SinCredencialesFranceCasseError(
            f"Faltan credenciales de FranceCasse en {origen_cred('cred_francecasse.json')} — "
            "ejecuta set_Credenciales_Francecasse.bat.")
    return email, password


def make_client(timeout: float = _TIMEOUT):
    """Client HTTP que impersona Chrome per bypassar Cloudflare (curl-cffi).
    Fallback a httpx.Client si curl-cffi no està disponible."""
    try:
        from curl_cffi.requests import Session
        sess = Session(impersonate="chrome154", timeout=timeout)
        sess.headers.update({"Accept-Language": "fr-FR,fr;q=0.9,es;q=0.8,en;q=0.7"})
        return sess
    except ImportError:
        return httpx.Client(timeout=timeout, follow_redirects=True,
                            headers=_HEADERS_BASE)


# --- Dataclasses ------------------------------------------------------------

@dataclass
class PedidoFranceCasse:
    id_order: int
    referencia: str   # 9 lletres, p.ex. "WHBCATGTT" (no és la clau de VO)
    estado: str       # text tal com surt a la llista

    @property
    def is_pendent(self) -> bool:
        return self.estado == ESTADO_PENDENT

    @property
    def is_shipped(self) -> bool:
        return self.estado == ESTADO_ENVIADO

    @property
    def is_cancelled(self) -> bool:
        return self.estado == ESTADO_CANCELADO


@dataclass
class DetallePedidoFranceCasse:
    id_order: int
    referencia: str
    estado_id: int | None
    estado: str
    id_order_carrier: int | None
    carrier_name: str
    tracking_number: str

    @property
    def tiene_form_envio(self) -> bool:
        return self.id_order_carrier is not None


# --- Sessió -----------------------------------------------------------------

class SesionFranceCasse:
    """Cookies de PrestaShop amb caché en disc, validació i re-login automàtic."""

    def __init__(self) -> None:
        self._email, self._password = cargar_credenciales()
        self._validated: bool = False

    # -- caché --

    def _cargar_cache(self) -> list[dict]:
        cookies = leer_json(_session_path()).get("cookies")
        if not isinstance(cookies, list):
            return []
        return [c for c in cookies if isinstance(c, dict)]

    def _guardar_cache(self, cli: httpx.Client) -> None:
        cookies = [{"name": c.name, "value": c.value,
                    "domain": c.domain, "path": c.path}
                   for c in cli.cookies.jar]
        try:
            _session_path().write_text(json.dumps({"cookies": cookies}),
                                       encoding="utf-8")
        except OSError:
            pass

    @staticmethod
    def _aplicar_cookies(cli: httpx.Client, cookies: list[dict]) -> None:
        for c in cookies:
            try:
                cli.cookies.set(str(c["name"]), str(c["value"]),
                                domain=str(c.get("domain") or ""),
                                path=str(c.get("path") or "/"))
            except Exception:  # noqa: BLE001
                continue

    # -- validació / login --

    @staticmethod
    def _sessio_valida(cli) -> bool:
        """Sessió vàlida = la llista de comandes respon 200 amb el títol esperat
        (si ha caducat, redirigeix al login i el contingut no conté el títol)."""
        try:
            r = cli.get(ORDERS_URL, timeout=_TIMEOUT)
        except _HTTP_ERRORS:
            return False
        return r.status_code == 200 and _TXT_LLISTA_OK in r.text

    def _login(self, cli) -> None:
        params = {"back": _LOGIN_BACK}
        try:
            r0 = cli.get(_LOGIN_URL, params=params, timeout=_TIMEOUT)
            if _es_repte_cloudflare(r0):
                raise FranceCasseBloqueadoCloudflareError(_MSG_CLOUDFLARE)
            r0.raise_for_status()
        except _HTTP_ERRORS as e:
            raise FranceCasseLoginError(
                f"FranceCasse: error de xarxa carregant el login: {e}") from e

        form = BeautifulSoup(r0.text, "html.parser").select_one("#login-form")
        if form is None:
            raise FranceCasseLoginError(
                "FranceCasse: no s'ha trobat #login-form a la pàgina de login "
                "(canvi de format o bloqueig anti-bot?).")
        data = {inp.get("name"): inp.get("value", "")
                for inp in form.select("input[type=hidden][name]")}
        data.update({"email": self._email, "password": self._password,
                     "submitLogin": "1", "back": _LOGIN_BACK})

        try:
            r = cli.post(
                _LOGIN_URL, params=params, data=data,
                headers={"Referer": f"{_LOGIN_URL}?back={_LOGIN_BACK}",
                         "Origin": BASE_BOUTIQUE},
                timeout=_TIMEOUT)
        except _HTTP_ERRORS as e:
            raise FranceCasseLoginError(
                f"FranceCasse: error de xarxa al login: {e}") from e

        if _TXT_LOGIN_FALLIT in r.text:
            raise FranceCasseLoginError(
                "FranceCasse: login fallit (credencials incorrectes).")

        if not self._sessio_valida(cli):
            raise FranceCasseLoginError(
                "FranceCasse: login acceptat però la llista de comandes del "
                "portal venedor no és accessible amb aquesta sessió.")

    def preparar(self, cli) -> None:
        """Deixa `cli` amb una sessió vàlida. Re-loga si cal."""
        if self._validated:
            return
        cached = self._cargar_cache()
        if cached:
            self._aplicar_cookies(cli, cached)
            if self._sessio_valida(cli):
                self._validated = True
                return
            cli.cookies.clear()
        self._login(cli)
        self._guardar_cache(cli)
        self._validated = True


# --- Parsers HTML -----------------------------------------------------------

_RE_ID_ORDER = re.compile(r"id_order=(\d+)")
_RE_TITULO = re.compile(r'Commande\s+"([^"]*)"\s+N\s*[º°o]?\s*(\d+)')


def _texto(el) -> str:
    return el.get_text(" ", strip=True) if el is not None else ""


def parsear_listado(html: str) -> tuple[list[PedidoFranceCasse], int]:
    """(pedidos de la pàgina, nombre total de pàgines). Files: td[2]=referència,
    td[5]=estat, link `id_order=<N>`."""
    soup = BeautifulSoup(html, "html.parser")
    pedidos: list[PedidoFranceCasse] = []
    for tr in soup.select("table tr"):
        tds = tr.find_all("td")
        if len(tds) < 6:
            continue
        link = tr.select_one('a[href*="id_order="]')
        m = _RE_ID_ORDER.search(link.get("href", "")) if link else None
        if not m:
            continue
        pedidos.append(PedidoFranceCasse(
            id_order=int(m.group(1)),
            referencia=_texto(tds[2]),
            estado=_texto(tds[5])))

    max_pag = 1
    inp = soup.select_one("input.input-pagination")
    if inp is not None:
        try:
            max_pag = max(1, int(inp.get("max") or 1))
        except ValueError:
            pass
    return pedidos, max_pag


def parsear_detalle(html: str) -> DetallePedidoFranceCasse | None:
    """None si la pàgina no és un detall de comanda (no existeix / no és nostra)."""
    soup = BeautifulSoup(html, "html.parser")
    h1 = soup.select_one("main h1") or soup.find("h1")
    m = _RE_TITULO.search(_texto(h1))
    if not m:
        return None

    estado_id: int | None = None
    estado = ""
    opt = soup.select_one("#id_order_state option[selected]")
    if opt is not None:
        estado = _texto(opt)
        try:
            estado_id = int(opt.get("value"))
        except (TypeError, ValueError):
            estado_id = None

    id_order_carrier: int | None = None
    carrier_name = ""
    tracking = ""
    inp_track = soup.select_one('input[name="tracking_number"]')
    if inp_track is not None:
        tracking = inp_track.get("value", "") or ""
        inp_carrier = soup.select_one('input[name="carrier_name"]')
        carrier_name = (inp_carrier.get("value", "") or "") if inp_carrier else ""
        form = inp_track.find_parent("form")
        inp_car = form.select_one('input[name="id_order_carrier"]') if form else None
        if inp_car is not None:
            try:
                id_order_carrier = int(inp_car.get("value"))
            except (TypeError, ValueError):
                id_order_carrier = None

    return DetallePedidoFranceCasse(
        id_order=int(m.group(2)), referencia=m.group(1),
        estado_id=estado_id, estado=estado,
        id_order_carrier=id_order_carrier,
        carrier_name=carrier_name, tracking_number=tracking)


# --- Operacions -------------------------------------------------------------

def _get(sesion: SesionFranceCasse, cli, params: dict) -> str:
    sesion.preparar(cli)
    try:
        r = cli.get(ORDERS_URL, params=params, timeout=_TIMEOUT)
        if _es_repte_cloudflare(r):
            raise FranceCasseBloqueadoCloudflareError(_MSG_CLOUDFLARE)
        r.raise_for_status()
    except _HTTP_ERRORS as e:
        raise FranceCasseError(f"FranceCasse: error de xarxa ({params}): {e}") from e
    return r.text


def listar_pedidos(sesion: SesionFranceCasse, cli,
                   search: str = "") -> list[PedidoFranceCasse]:
    """Totes les comandes de la llista, recorrent totes les pàgines."""
    resultat: list[PedidoFranceCasse] = []
    vistos: set[int] = set()
    page = 1
    max_pag = 1
    while page <= max_pag:
        params: dict[str, str] = {"page": str(page)}
        if search:
            params["search_order"] = search
        pedidos, max_pag = parsear_listado(_get(sesion, cli, params))
        nous = [p for p in pedidos if p.id_order not in vistos]
        if not nous:
            break
        for p in nous:
            vistos.add(p.id_order)
            resultat.append(p)
        page += 1
    return resultat


def listar_pedidos_pendents(sesion: SesionFranceCasse,
                            cli) -> list[PedidoFranceCasse]:
    """Comandes en estat "Paiement accepté"."""
    return [p for p in listar_pedidos(sesion, cli) if p.is_pendent]


def obtener_detalle(sesion: SesionFranceCasse, cli,
                    id_order: int) -> DetallePedidoFranceCasse:
    detalle = parsear_detalle(_get(sesion, cli, {"id_order": str(id_order)}))
    if detalle is None or detalle.id_order != id_order:
        raise PedidoFranceCasseNoEncontradoError(
            f"La comanda {id_order} no s'ha trobat a FranceCasse "
            "(no existeix o no és del nostre compte).")
    return detalle


def marcar_enviado(sesion: SesionFranceCasse, cli,
                   id_order: int, carrier_name: str, tracking_number: str,
                   *, dry_run: bool = False) -> None:
    """Un sol POST (carrier_name + tracking_number + id_order_carrier +
    submitShippingNumber) desa l'enviament i passa l'estat a "Expédié".
    Èxit = la pàgina de resposta mostra estat Expédié (id 4) i el tracking."""
    detalle = obtener_detalle(sesion, cli, id_order)
    if not detalle.tiene_form_envio:
        raise FranceCasseError(
            f"FranceCasse: la comanda {id_order} no té formulari d'enviament "
            "(canvi de format?).")

    data = {
        "carrier_name": carrier_name,
        "id_order_carrier": str(detalle.id_order_carrier),
        "tracking_number": tracking_number,
        "submitShippingNumber": "",
    }
    if dry_run:
        print(f"[--dry-run] POST {ORDERS_URL}?id_order={id_order}")
        print(f"  carrier_name={carrier_name}  tracking_number={tracking_number}"
              f"  id_order_carrier={detalle.id_order_carrier}")
        return

    try:
        r = cli.post(
            ORDERS_URL, params={"id_order": str(id_order)}, data=data,
            headers={"Referer": f"{ORDERS_URL}?id_order={id_order}",
                     "Origin": BASE_PRO},
            timeout=_TIMEOUT)
        r.raise_for_status()
    except _HTTP_ERRORS as e:
        raise FranceCasseError(
            f"FranceCasse: error de xarxa al marcar enviament "
            f"(id_order={id_order}): {e}") from e

    despres = parsear_detalle(r.text)
    if (despres is None or despres.estado_id != ID_ESTADO_ENVIADO
            or despres.tracking_number != tracking_number):
        resum = ("pàgina no reconeguda" if despres is None else
                 f"estat={despres.estado!r}, tracking={despres.tracking_number!r}")
        raise FranceCasseError(
            f"FranceCasse: resposta inesperada al marcar enviament "
            f"(id_order={id_order}): {resum}")
