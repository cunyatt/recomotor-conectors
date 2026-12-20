"""Client Ecooparts (backoffice web, PHPSESSID) — flux "marcar enviado en Ecooparts".
Standalone, sense importar RecomotorTools.

Credencials: %APPDATA%\\RecomotorAHK\\cred_ecooparts.json
  {"username": "...", "password": "...", "phpsessid": "..."}
  (phpsessid és opcional: permet forçar una sessió copiada del navegador)

Caché de sessió: %APPDATA%\\RecomotorAHK\\ecooparts_session.json
  {"phpsessid": "..."}  — validada contra data.php abans de reutilitzar.

Endpoints (base https://ecooparts.com), enginyeria inversa confirmada real:
  POST /ajax/aj_login_usuario.php    → login (application/x-www-form-urlencoded)
       usuario=<user>&contrasena=<pass>&
       Resposta èxit: text conté "&usuario=<NOM>"
  GET  /backoffice/?pag=ped&case=wt  → inicialitza la sessió phpGrid per al grid "pedido"
       phpGrid guarda el SQL base a la sessió PHP; si no es carrega, data.php falla amb
       "Sintaxis incorrecta cerca de la palabra clave 'ORDER'".
  GET  /phpgrid75/data.php           → buscar pedido (phpGrid/jqGrid JSON)
       HTML de login = sessió caducada; PHPGRID_ERROR = autenticat però grid no init.
       JSON = autenticat i grid llest.
  POST /ajax/aj_pedidos.php          → guardar seguiment (multipart/form-data)
       Resposta èxit: text literal "ok"
"""

from __future__ import annotations

import base64
import html as html_lib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import httpx

from recomotor_conectors.credencials import leer_cred, origen_cred

try:
    from curl_cffi.requests import RequestException as _CurlRequestException
except ImportError:
    class _CurlRequestException(Exception):  # noqa: N818
        """Placeholder when curl-cffi not installed; never raised."""

class _SolverHTTPError(Exception):
    """HTTP error from solver client (QtWebEngine XHR)."""


_HTTP_ERRORS = (httpx.HTTPError, _CurlRequestException, _SolverHTTPError)

BASE = "https://ecooparts.com"
_LOGIN_POST_URL = f"{BASE}/ajax/aj_login_usuario.php"
_BACKOFFICE_PED_URL = f"{BASE}/backoffice/"   # GET ?pag=ped&case=wt inicialitza phpGrid
_DATA_URL = f"{BASE}/phpgrid75/data.php"
_PEDIDOS_URL = f"{BASE}/ajax/aj_pedidos.php"
_ADD_DEV_URL = f"{BASE}/ajax/aj_add_producto_devolucion.php"
_UPDATE_PEDIDO_URL = f"{BASE}/functions/updatePedido.php"
_TIMEOUT = 30.0

# Headers comuns. Amb curl-cffi (impersonate) el User-Agent el posa la
# biblioteca automàticament; amb httpx fallback s'afegeix _UA_FALLBACK.
_UA_FALLBACK = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36")
_HEADERS_EXTRA: dict[str, str] = {
    "Accept-Language": "ca,es;q=0.9,en;q=0.8",
}
# Compat: codi extern que referenciï _HEADERS_BASE
_HEADERS_BASE = _HEADERS_EXTRA

# Callback opcional per resoldre challenges de Cloudflare que requereixen JS.
# VOTools registra un solver basat en QtWebEngine a l'inici de l'app.
_cf_solver = None


def set_cf_solver(solver) -> None:
    """Registra un callback que resol challenges de Cloudflare amb JS.

    ``solver(url, **kwargs) -> dict[str, str]`` es crida quan cal bypass CF.
    Amb ``login=(user, pwd)``, ha de fer el login via XHR des de dins el
    browser engine (mateix TLS fingerprint) i retornar ``__cf_login_ok__``
    i ``PHPSESSID`` al dict. ``None`` desregistra.
    """
    global _cf_solver
    _cf_solver = solver


_cf_requester = None


def set_cf_requester(requester) -> None:
    """Registra un requester que fa peticions HTTP via QtWebEngine XHR.

    ``requester(method, url, **kw) -> dict`` amb claus ``status`` (int),
    ``content`` (bytes), ``cookies`` (dict[str, str]).
    ``None`` desregistra.
    """
    global _cf_requester
    _cf_requester = requester


class _SolverResponse:
    """Resposta HTTP del solver QtWebEngine, compatible amb httpx/curl-cffi."""

    __slots__ = ("status_code", "text", "content")

    def __init__(self, status_code: int, content: bytes):
        self.status_code = status_code
        self.content = content
        self.text = content.decode("utf-8", errors="replace")

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise _SolverHTTPError(
                f"HTTP Error {self.status_code}: {self.text[:200]}")

    def json(self) -> object:
        return json.loads(self.text)


class _SolverCookieJar:
    """Cookie jar minimal per _SolverClient."""

    def __init__(self) -> None:
        self._jar: dict[str, str] = {}

    def set(self, name: str, value: str, **_kw) -> None:
        self._jar[name] = value

    def get(self, name: str, default: str = "") -> str:
        return self._jar.get(name, default)

    def items(self):
        return self._jar.items()


class _SolverClient:
    """Client HTTP que enruta peticions via QtWebEngine XHR.

    Quan està registrat un ``cf_requester``, ``make_client()`` retorna una
    instància d'aquesta classe.  Totes les peticions HTTP es fan des de dins
    la pàgina QtWebEngine (XHR), amb el mateix TLS fingerprint que el
    challenge de Cloudflare — bypass complet.
    """

    def __init__(self, timeout: float = 30.0) -> None:
        self.cookies = _SolverCookieJar()
        self.headers: dict[str, str] = {"Accept-Language": "es-ES,es;q=0.9"}
        self._timeout = timeout

    def get(self, url: str, *, headers=None, params=None,
            timeout=None, **_kw) -> _SolverResponse:
        return self._request("GET", url, headers=headers, params=params,
                             timeout=timeout)

    def post(self, url: str, *, data=None, headers=None, params=None,
             files=None, timeout=None, **_kw) -> _SolverResponse:
        return self._request("POST", url, data=data, headers=headers,
                             params=params, files=files, timeout=timeout)

    def _request(self, method: str, url: str, *, data=None, headers=None,
                 params=None, files=None, timeout=None) -> _SolverResponse:
        from urllib.parse import urlencode
        if params:
            sep = "&" if "?" in url else "?"
            url = url + sep + urlencode(params)
        merged = dict(self.headers)
        if headers:
            merged.update(headers)
        if data is not None and files is None:
            if not any(k.lower() == "content-type" for k in merged):
                merged["Content-Type"] = "application/x-www-form-urlencoded"
        result = _cf_requester(
            method, url, data=data, headers=merged, files=files,
            cookies=dict(self.cookies.items()),
            timeout=timeout or self._timeout)
        if result["status"] <= 0:
            raise _SolverHTTPError(
                f"XHR error (status {result['status']})")
        resp = _SolverResponse(result["status"], result["content"])
        for name, value in result.get("cookies", {}).items():
            self.cookies.set(name, value)
        return resp

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass

    def close(self) -> None:
        pass


# URLs de seguiment per transportista_id de VO (confirmades reals 17/09/2026).
# id=22 DHL Parcel, id=39 DHL Express (URL diferent), id=28 DB Schenker (ara DSV).
# La URL de DHL Express conté un fragment (#/results?id=) que NO s'ha d'escapat.
_TRACKING_URL_PER_ID: dict[int, str] = {
    22: "https://clientesparcel.dhl.es/LiveTracking/ModificarEnvio/{tracking}",
    39: "https://mydhl.express.dhl/es/es/tracking.html#/results?id={tracking}",
    28: "https://www.dsv.com/mydsv/tracking-public/?refNumber={tracking}",
}

# Fallback per nom quan no tenim el transportista_id.
_TRACKING_URL_TEMPLATES: dict[str, str] = {
    "DHL": "https://clientesparcel.dhl.es/LiveTracking/ModificarEnvio/{tracking}",
    "DB Schenker": "https://www.dsv.com/mydsv/tracking-public/?refNumber={tracking}",
}

# Estats de pedido Ecooparts (idestado)
ESTAT_PENDENT_PAGO = 1
ESTAT_PAGAT = 2
ESTAT_ENVIADO = 3  # idestado "Enviado" (confirmat: pedido EP9681460939, 27/10/2026)
ESTAT_ENVIAT = 3
ESTAT_CANCELAT = 4
NOMS_ESTAT = {1: "Pendiente de pago", 2: "Pagado", 3: "Enviado", 4: "Cancelado"}


# --- Errors -----------------------------------------------------------------

class SinCredencialesEcoopartsError(RuntimeError):
    """Falta %APPDATA%\\RecomotorAHK\\cred_ecooparts.json."""


class EcoopartsLoginError(RuntimeError):
    """No s'ha pogut iniciar sessió a Ecooparts."""


class EcoopartsError(RuntimeError):
    """Resposta inesperada o error de xarxa."""


class PedidoEcoopartsNoEncontradoError(RuntimeError):
    """El codi EP no existeix a Ecooparts."""


class PedidoEcoopartsYaEnviadoError(RuntimeError):
    """El pedido ja té idestado=3 (Enviado)."""


class RoturaStockError(RuntimeError):
    """aj_add_producto_devolucion.php ha retornat error o resposta inesperada."""


# --- Credencials / sessió ---------------------------------------------------

def _appdata_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / ".config")
    d = Path(base) / "RecomotorAHK"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cred_path() -> Path:
    return _appdata_dir() / "cred_ecooparts.json"


def _session_path() -> Path:
    return _appdata_dir() / "ecooparts_session.json"


def make_client(timeout: float = 30.0):
    """Client HTTP per Ecooparts amb bypass de Cloudflare.

    Amb requester registrat (VOTools), retorna un ``_SolverClient`` que
    enruta TOTES les peticions via QtWebEngine XHR (mateix TLS fingerprint
    que el challenge CF — bypass complet de Cloudflare).

    Sense requester, usa curl-cffi (impersonate Chrome) amb fallback a httpx.
    Usar com a context manager: ``with ec.make_client() as cli:``
    """
    if _cf_requester is not None:
        return _SolverClient(timeout=timeout)
    try:
        from curl_cffi.requests import Session
        sess = Session(impersonate="chrome136", timeout=timeout)
        sess.headers.update({"Accept-Language": "es-ES,es;q=0.9"})
        return sess
    except ImportError:
        return httpx.Client(
            timeout=timeout, follow_redirects=True,
            headers={"User-Agent": _UA_FALLBACK, **_HEADERS_EXTRA})


def _leer_json(p: Path) -> dict:
    if not p.exists():
        return {}
    try:
        raw = p.read_bytes()
    except OSError:
        return {}
    for enc in ("utf-8-sig", "utf-16", "utf-8", "latin-1"):
        try:
            data = json.loads(raw.decode(enc))
            if isinstance(data, dict):
                return data
        except (UnicodeDecodeError, json.JSONDecodeError, LookupError):
            continue
    return {}


def cargar_credenciales() -> tuple[str, str, str]:
    """(username, password, phpsessid_forçat_o_buit)"""
    data = leer_cred("cred_ecooparts.json")
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "").strip()
    phpsessid = str(data.get("phpsessid") or "").strip()
    if not (username and password):
        raise SinCredencialesEcoopartsError(
            f"Faltan credenciales de Ecooparts en {origen_cred('cred_ecooparts.json')} — "
            "ejecuta set_Credenciales_Ecooparts.bat.")
    return username, password, phpsessid


# --- Dataclasses ------------------------------------------------------------

@dataclass
class VpeInfo:
    piezas: dict       # {codi (id_referencia_plataforma) -> refprod (id intern)}
    idestado: str      # valor de <option selected> al #estado
    transportista: str # valor de #transenvven
    tracking: str      # valor de #transenvventracknum
    tracking_url: str = ""  # valor de #transenvventrackurl (confirmat 28/10/2026)


@dataclass
class PedidoEcooparts:
    idpedido: str
    codigo_pedido: str
    idestado: int
    empresa: str
    fecha_alta: str
    pago: str
    total: str
    extra: dict = field(default_factory=dict)


# --- Sessió -----------------------------------------------------------------

class SesionEcooparts:
    """Cookie PHPSESSID amb caché en disc, validació i re-login automàtic."""

    def __init__(self) -> None:
        self._username, self._password, phpsessid_forcat = cargar_credenciales()
        self._phpsessid: str = phpsessid_forcat
        self._validated: bool = False
        self._grid_initialized: bool = False
        self._cf_warmed: bool = False
        self._idvend_cache: dict[str, str] = {}

    def _warmup_cloudflare(self, cli) -> None:
        """GET a la pàgina principal per resoldre el challenge de Cloudflare.

        Amb solver registrat (VOTools), el client és httpx (sense TLS
        fingerprinting). Si rep 403/503, crida el solver QtWebEngine per
        obtenir ``cf_clearance`` + UA, els injecta al client httpx, i
        reintenta el GET per verificar que funcionen.
        """
        if getattr(self, "_cf_warmed", False):
            return
        try:
            r = cli.get(BASE, headers=_HEADERS_EXTRA, timeout=_TIMEOUT)
            if r.status_code in (403, 503) and _cf_solver is not None:
                print(f"[ecooparts] CF challenge (HTTP {r.status_code}), "
                      "invocant solver…", file=sys.stderr)
                cookies = _cf_solver(BASE)
                if cookies:
                    ua = cookies.pop("__cf_ua__", "")
                    if ua:
                        cli.headers["User-Agent"] = ua
                        print(f"[ecooparts] UA fixat: {ua[:60]}…",
                              file=sys.stderr)
                    has_cf = "cf_clearance" in cookies
                    for name, value in cookies.items():
                        try:
                            cli.cookies.set(name, value)
                        except Exception:  # noqa: BLE001
                            pass
                    print(f"[ecooparts] {len(cookies)} cookies injectats, "
                          f"cf_clearance={has_cf}",
                          file=sys.stderr)
                    if has_cf:
                        r2 = cli.get(BASE, headers=_HEADERS_EXTRA,
                                     timeout=_TIMEOUT)
                        print(f"[ecooparts] retry post-solver: HTTP {r2.status_code}",
                              file=sys.stderr)
                else:
                    print("[ecooparts] solver no ha retornat cookies",
                          file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"[ecooparts] warmup error: {exc}", file=sys.stderr)
        self._cf_warmed = True

    def _cargar_cache(self) -> str:
        return str(_leer_json(_session_path()).get("phpsessid") or "").strip()

    def _guardar_cache(self, phpsessid: str) -> None:
        try:
            _session_path().write_text(
                json.dumps({"phpsessid": phpsessid}), encoding="utf-8")
        except OSError:
            pass

    def _set_cookie_in_jar(self, cli) -> None:
        """Injecta el PHPSESSID al jar de la sessió (per PHPSESSID de caché o credencial).
        Amb curl-cffi, el jar s'envia automàticament; no cal header Cookie explícit.
        Amb httpx mock (tests), s'ignora silenciosament."""
        if not self._phpsessid:
            return
        try:
            cli.cookies.set("PHPSESSID", self._phpsessid)
        except Exception:  # noqa: BLE001
            pass

    def _init_grid(self, cli) -> None:
        """GET /backoffice/?pag=ped per inicialitzar el SQL base de phpGrid.

        Només funciona just després d'un login fresc; sessions en caché sense
        grid init necessiten re-login (_validar_sessio retorna False per PHPGRID_ERROR).
        """
        if self._grid_initialized:
            return
        try:
            cli.get(_BACKOFFICE_PED_URL,
                    params={"pag": "ped"},
                    headers=_HEADERS_BASE,
                    timeout=_TIMEOUT)
        except Exception:  # noqa: BLE001
            pass
        self._grid_initialized = True

    def _validar_sessio(self, cli) -> bool:
        """data.php JSON = sessió vàlida amb grid init. Qualsevol altra cosa = reinici."""
        if not self._phpsessid:
            return False
        self._warmup_cloudflare(cli)
        try:
            r = cli.get(
                _DATA_URL,
                params={"dt": "json", "gn": "pedido", "_search": "false",
                        "rows": "1", "page": "1", "sidx": "fecha2", "sord": "desc"},
                headers={**_HEADERS_BASE, "x-requested-with": "XMLHttpRequest"},
                timeout=_TIMEOUT)
            r.raise_for_status()
            if r.text.startswith("PHPGRID_ERROR"):
                # Sessió PHP activa però phpGrid SQL no inicialitzat → cal re-login + _init_grid
                return False
            r.json()
            self._grid_initialized = True
            return True
        except Exception:  # noqa: BLE001
            return False

    def _do_login_post(self, cli):
        """POST de login. Retorna la resposta HTTP."""
        return cli.post(
            _LOGIN_POST_URL,
            data=(f"usuario={quote(self._username, safe='')}"
                  f"&contrasena={quote(self._password, safe='')}&"),
            headers={
                **_HEADERS_BASE,
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": f"{BASE}/backoffice/",
                "Origin": BASE,
                "x-requested-with": "XMLHttpRequest",
            },
            timeout=_TIMEOUT)

    def _login(self, cli) -> str:
        """Fa login a Ecooparts i retorna el PHPSESSID de la nova sessió.

        Quan hi ha solver registrat (VOTools), fa el login directament via
        QtWebEngine (XHR amb el mateix TLS fingerprint que el challenge CF).
        Això evita que Cloudflare bloquegi el POST des de curl-cffi/httpx.

        Sense solver, fa el POST directament amb curl-cffi (impersonate).
        """
        if _cf_solver is not None:
            sessid = self._login_via_solver(cli)
            if sessid:
                return sessid
            print("[ecooparts] solver login fallat, intent directe…",
                  file=sys.stderr)

        self._warmup_cloudflare(cli)
        try:
            r1 = self._do_login_post(cli)
            r1.raise_for_status()
        except _HTTP_ERRORS as e:
            raise EcoopartsLoginError(
                f"Ecooparts: error de xarxa al login: {e}") from e

        if "&usuario=" not in r1.text:
            raise EcoopartsLoginError(
                f"Ecooparts: login fallat (resposta no conté &usuario=): "
                f"{r1.text[:200]!r}")

        sessid = cli.cookies.get("PHPSESSID") or ""
        if not sessid:
            raise EcoopartsLoginError(
                "Ecooparts: login OK però no s'ha rebut PHPSESSID.")
        self._init_grid(cli)
        return sessid

    def _login_via_solver(self, cli) -> str | None:
        """Login via solver (QtWebEngine XHR). Retorna PHPSESSID o None."""
        print("[ecooparts] login via solver (QtWebEngine)…", file=sys.stderr)
        cookies = _cf_solver(BASE, login=(self._username, self._password))
        if not cookies:
            return None

        ua = cookies.pop("__cf_ua__", "")
        login_ok = cookies.pop("__cf_login_ok__", "")
        cookies.pop("__cf_login_text__", "")

        if ua:
            cli.headers["User-Agent"] = ua
        for name, value in cookies.items():
            try:
                cli.cookies.set(name, value)
            except Exception:  # noqa: BLE001
                pass

        sessid = cookies.get("PHPSESSID", "")
        if login_ok and sessid:
            print(f"[ecooparts] login solver OK, PHPSESSID={sessid[:8]}…",
                  file=sys.stderr)
            self._cf_warmed = True
            self._init_grid(cli)
            return sessid

        if not login_ok:
            print("[ecooparts] solver no ha confirmat login (__cf_login_ok__)",
                  file=sys.stderr)
        if not sessid:
            print("[ecooparts] solver no ha retornat PHPSESSID",
                  file=sys.stderr)
        return None

    def cookie(self, cli) -> str:
        """Retorna un PHPSESSID vàlid. Re-loga si cal."""
        if self._phpsessid and self._validated:
            return self._phpsessid
        if self._phpsessid:
            self._set_cookie_in_jar(cli)
            if self._validar_sessio(cli):
                self._validated = True
                return self._phpsessid
        cached = self._cargar_cache()
        if cached:
            self._phpsessid = cached
            self._set_cookie_in_jar(cli)
            if self._validar_sessio(cli):
                self._validated = True
                return self._phpsessid
        self._phpsessid = self._login(cli)
        self._guardar_cache(self._phpsessid)
        self._validated = True
        return self._phpsessid


# --- Helpers ----------------------------------------------------------------

def _celda(cell: list | dict, idx: int, *, default: str = "") -> str:
    """Extreu camp de cell, que phpGrid pot retornar com a llista o com a dict.

    Ordre de cell (llista): 0 idpedido, 1 referencia, 2 fecha_alta, 3 fecha2,
    4 empresa, 5 idestado, 6 pago, 15 total.
    """
    _IDX_A_NOM: dict[int, tuple[str, ...]] = {
        0: ("idpedido",),
        1: ("referencia",),
        2: ("fecha_alta",),
        3: ("fecha2",),
        4: ("empresa",),
        5: ("idestado",),
        6: ("pago",),
        15: ("total",),
    }
    if isinstance(cell, list):
        try:
            return str(cell[idx] or "").strip()
        except IndexError:
            return default
    if isinstance(cell, dict):
        for nom in _IDX_A_NOM.get(idx, ()):
            if nom in cell:
                return str(cell[nom] or "").strip()
        if str(idx) in cell:
            return str(cell[str(idx)] or "").strip()
        return default
    return default


def _strip_quotes(value: str) -> str:
    """Elimina cometes simples com fa el JS modPedido() del backoffice."""
    return value.replace("'", "")


# --- Operacions -------------------------------------------------------------

def buscar_pedido(sesion: SesionEcooparts, cli,
                  codigo_pedido: str) -> PedidoEcooparts:
    """Cerca per codi EP a phpGrid. Lança PedidoEcoopartsNoEncontradoError si
    no existeix. Filtra en local per codi exacte com a defensa per si data.php
    no aplica el filtre al servidor.
    Si data.php retorna PHPGRID_ERROR (grid no inicialitzat), fa GET ?pag=ped
    per inicialitzar la sessió phpGrid i reintenta una sola vegada."""
    filtres = json.dumps({"groupOp": "AND", "rules": [
        {"field": "referencia", "op": "eq", "data": codigo_pedido}]})
    params = {
        "dt": "json", "gn": "pedido", "_search": "true",
        "rows": "25", "page": "1", "sidx": "fecha2", "sord": "desc",
        "filters": filtres,
    }
    sesion.cookie(cli)  # autenticar i inicialitzar; cookie al jar de cli

    def _get_data() -> object:
        try:
            r = cli.get(
                _DATA_URL, params=params,
                headers={**_HEADERS_BASE, "x-requested-with": "XMLHttpRequest"},
                timeout=_TIMEOUT)
            r.raise_for_status()
            return r
        except _HTTP_ERRORS as e:
            raise EcoopartsError(
                f"Ecooparts: error de xarxa buscant {codigo_pedido}: {e}") from e

    r = _get_data()
    if r.text.startswith("PHPGRID_ERROR"):
        sesion._grid_initialized = False
        sesion._init_grid(cli)
        r = _get_data()
        if r.text.startswith("PHPGRID_ERROR"):
            raise EcoopartsError(
                f"Ecooparts: phpGrid error buscant {codigo_pedido}: {r.text[:200]}")

    try:
        data = r.json()
    except ValueError as e:
        raise EcoopartsError(
            f"Ecooparts: resposta no-JSON de data.php per {codigo_pedido}: "
            f"{r.text[:200]!r}") from e

    rows = data.get("rows") or []
    per_codi = [row for row in rows
                if _celda(row.get("cell") or [], 1) == codigo_pedido]
    if not per_codi:
        raise PedidoEcoopartsNoEncontradoError(
            f"Pedido {codigo_pedido!r} no trobat a Ecooparts "
            f"({data.get('records', 0)} registres retornats).")

    row = per_codi[0]
    cell = row.get("cell") or []
    idpedido = str(row.get("id") or _celda(cell, 0)).strip()
    try:
        idestado = int(_celda(cell, 5) or "0")
    except ValueError:
        idestado = 0

    pedido = PedidoEcooparts(
        idpedido=idpedido,
        codigo_pedido=_celda(cell, 1) or codigo_pedido,
        idestado=idestado,
        empresa=_celda(cell, 4),
        fecha_alta=_celda(cell, 2),
        pago=_celda(cell, 6),
        total=_celda(cell, 15),
    )
    # Omple extra["piezas"] i extra["vpe"] des de ?pag=vpe (amb degradació graciosa)
    try:
        vpe = obtener_piezas_vpe(sesion, cli, pedido.idpedido)
        pedido.extra["piezas"] = vpe.piezas
        pedido.extra["vpe"] = vpe
    except Exception:  # noqa: BLE001
        pass
    return pedido


def listar_pedidos_pagados(sesion: SesionEcooparts, cli,
                            max_rows: int = 200) -> list[PedidoEcooparts]:
    """data.php filtrant idestado=2 (Pagado) → tots els pedidos pendents.
    No omple extra["piezas"] — cridar obtener_piezas_vpe per separat si cal.
    Mateixa lògica de retry PHPGRID_ERROR que buscar_pedido."""
    return listar_pedidos_por_estado(sesion, cli, ESTAT_PAGAT, max_rows)


def listar_pedidos_por_estado(sesion: SesionEcooparts, cli, estado: int,
                               max_rows: int = 200) -> list[PedidoEcooparts]:
    """data.php filtrant idestado=<estado>, més recents primer (sidx fecha2
    desc). Només fins a `max_rows` files (una sola pàgina). Mateixa lògica de
    retry PHPGRID_ERROR que buscar_pedido."""
    filtres = json.dumps({"groupOp": "AND", "rules": [
        {"field": "idestado", "op": "eq", "data": str(estado)}]})
    params = {
        "dt": "json", "gn": "pedido", "_search": "true",
        "rows": str(max_rows), "page": "1", "sidx": "fecha2", "sord": "desc",
        "filters": filtres,
    }
    sesion.cookie(cli)

    def _get_data():
        try:
            r = cli.get(
                _DATA_URL, params=params,
                headers={**_HEADERS_BASE, "x-requested-with": "XMLHttpRequest"},
                timeout=_TIMEOUT)
            r.raise_for_status()
            return r
        except _HTTP_ERRORS as e:
            raise EcoopartsError(
                f"Ecooparts: error de xarxa llistant pedidos (estat {estado}): {e}") from e

    r = _get_data()
    if r.text.startswith("PHPGRID_ERROR"):
        sesion._grid_initialized = False
        sesion._init_grid(cli)
        r = _get_data()
        if r.text.startswith("PHPGRID_ERROR"):
            raise EcoopartsError(
                f"Ecooparts: phpGrid error llistant pendents: {r.text[:200]}")

    try:
        data = r.json()
    except ValueError as e:
        raise EcoopartsError(
            f"Ecooparts: resposta no-JSON de data.php: {r.text[:200]!r}") from e

    result = []
    for row in (data.get("rows") or []):
        cell = row.get("cell") or []
        idpedido = str(row.get("id") or _celda(cell, 0)).strip()
        try:
            idestado = int(_celda(cell, 5) or "0")
        except ValueError:
            idestado = 0
        if idestado != estado:
            continue
        result.append(PedidoEcooparts(
            idpedido=idpedido,
            codigo_pedido=_celda(cell, 1),
            idestado=idestado,
            empresa=_celda(cell, 4),
            fecha_alta=_celda(cell, 2),
            pago=_celda(cell, 6),
            total=_celda(cell, 15),
        ))
    return result


def tracking_url_per_id(transportista_id: int, tracking: str) -> str:
    """URL de seguiment per transportista_id de VO. Preferir sobre
    tracking_url_per_transportista quan es disposa de l'id."""
    template = _TRACKING_URL_PER_ID.get(transportista_id, "")
    if not (template and tracking):
        return ""
    # El fragment (#/...) no s'ha d'URL-encodar; el tracking és alfanumèric/guions
    return template.format(tracking=quote(tracking, safe=""))


def tracking_url_per_transportista(transportista: str, tracking: str) -> str:
    """URL de seguiment per nom de transportista (fallback quan no hi ha id)."""
    template = _TRACKING_URL_TEMPLATES.get(transportista, "")
    if not (template and tracking):
        return ""
    return template.format(tracking=quote(tracking, safe=""))


def _envio_aplicat(sesion: SesionEcooparts, cli, idpedido: str, tracking: str) -> bool:
    """True si el detall del pedido ja consta com a Enviado (idestado 3) amb aquest
    seguiment. Qualsevol error en comprovar-ho compta com a False: mai es dona un
    enviament per fet sense veure-ho."""
    try:
        info = obtener_piezas_vpe(sesion, cli, idpedido)
    except Exception:  # noqa: BLE001
        return False
    return info.idestado == str(ESTAT_ENVIADO) and info.tracking == tracking


def marcar_enviado(sesion: SesionEcooparts, cli: httpx.Client,
                   idpedido: str, transportista: str, tracking: str,
                   tracking_url: str = "", dry_run: bool = False) -> None:
    """Marca el pedido com a Enviat (idestado=3) a Ecooparts.

    IRREVERSIBLE — no cridar mai sense confirmació explícita de l'usuari.
    Lança EcoopartsError si la resposta no és exactament "ok".
    """
    t_nom = _strip_quotes(transportista)
    t_num = _strip_quotes(tracking)
    t_url = _strip_quotes(
        tracking_url or tracking_url_per_transportista(transportista, tracking))

    if dry_run:
        print(f"[--dry-run] POST {_PEDIDOS_URL}")
        print(f"  idpedi             = {idpedido}")
        print(f"  idestado           = 3")
        print(f"  transenvvennom     = {t_nom}")
        print(f"  transenvventracnum = {t_num}")
        print(f"  transenvventracurl = {t_url or '(buit)'}")
        return

    sesion.cookie(cli)
    try:
        r = cli.post(
            _PEDIDOS_URL,
            data={
                "idpedi": idpedido,
                "idestado": "3",
                "transenvvennom": t_nom,
                "transenvventracnum": t_num,
                "transenvventracurl": t_url,
            },
            headers={**_HEADERS_BASE, "Referer": f"{BASE}/backoffice/"},
            timeout=_TIMEOUT)
    except _HTTP_ERRORS as e:
        raise EcoopartsError(
            f"Ecooparts: error de xarxa marcant enviado {idpedido}: {e}") from e

    # No raise_for_status(): amb curl-cffi el missatge és només "HTTP Error 500:"
    # i amaga el cos, que és el que diu per què el servidor ho rebutja.
    if r.status_code >= 400:
        # Des de ~26/10/2026 aj_pedidos.php respon 500 (cos buit) però APLICA el
        # canvi (confirmat amb EP9681460939 i 10 pedidos més). Per això, davant un
        # 5xx es comprova l'estat real abans de donar-ho per error.
        if r.status_code >= 500 and _envio_aplicat(sesion, cli, idpedido, t_num):
            print(f"  (Ecooparts va respondre HTTP {r.status_code}, però el pedido "
                  f"{idpedido} consta com a Enviado amb el seguiment: es dona per bo)",
                  file=sys.stderr)
            return
        raise EcoopartsError(
            f"Ecooparts: HTTP {r.status_code} marcant enviado {idpedido}: "
            f"{(r.text or '').strip()[:300]!r}")

    if r.text.strip().lower() != "ok":
        raise EcoopartsError(
            f"Ecooparts: resposta inesperada marcant enviado {idpedido}: "
            f"{r.text[:200]!r}")


# --- Factura de venda al client (pujar des del detall del pedido) -------------
#
# Capturat amb Chrome (27/10/2026, pedido EP9681460939, id 282772). Al detall
# (?pag=vpe) el camp "Subir factura" (#ClientInvoiceUpload, només .pdf) pugeja
# SOL en seleccionar el fitxer, amb aquesta crida (JS uploadClientInvoiceFile a
# /backoffice/js/pedido.js):
#   POST /functions/updatePedido.php — multipart/form-data
#     ClientInvoiceUpload = PDF (màx. 10 MB)
#     refpedido = base64(codi EP)      idpedi  = base64(id intern del pedido)
#     tipoUpgr  = base64("V")          urlActual = base64(<url de la llista>)
#     type = "2"
#   Resposta: JSON; èxit = {"error": false, ...}; si no, "message" amb el motiu.
#   Descàrrega/verificació: GET /functions/downloadInvoice.php?ReferenceId=
#     <base64(codi EP)> → application/pdf (confirmat: mateix PDF pujat).
# Es pot esborrar (POST /functions/deletePedido.php: refpedido+idpedi en base64),
# però això NO s'implementa aquí.

_MAX_FACTURA_BYTES = 10_000_000  # límit del JS d'Ecooparts


def _b64(texto: str) -> str:
    return base64.b64encode(texto.encode("utf-8")).decode("ascii")


def _json_de_resposta(text: str) -> dict | None:
    """Extreu l'objecte JSON `{"error": ...}` de la resposta d'updatePedido.php.

    Resposta REAL (27/10/2026): no és JSON pur — duu text abans:
      'Ya esta disponible la factura correspondiente al pedido EP...{"error":
      false,"message":"success","url":"\\/var\\/www\\/..."}'
    Per això es busca el primer `{` que obri un objecte JSON vàlid amb la clau
    `error`. Si no n'hi ha cap (p.ex. una pàgina de login), retorna None."""
    decodificador = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = decodificador.raw_decode(text[m.start():])
        except ValueError:
            continue
        if isinstance(obj, dict) and "error" in obj:
            return obj
    return None


def _es_curl_cffi(cli) -> bool:
    return type(cli).__module__.split(".")[0] == "curl_cffi"


def _post_multipart(cli, url: str, campos: dict[str, str], nom_camp: str,
                    nom_fitxer: str, contingut: bytes, content_type: str,
                    headers: dict[str, str], timeout: float):
    """POST multipart/form-data amb un fitxer. curl-cffi NO accepta `files=`
    (error real 27/10/2026: "files is not supported, use `multipart`"): demana
    un CurlMime. httpx (tests/fallback) sí que accepta `files=`. Com el
    navegador, el fitxer va primer."""
    if _es_curl_cffi(cli):
        from curl_cffi import CurlMime

        mime = CurlMime()
        try:
            mime.addpart(name=nom_camp, filename=nom_fitxer,
                         content_type=content_type, data=contingut)
            for nom, valor in campos.items():
                mime.addpart(name=nom, data=valor.encode("utf-8"))
            return cli.post(url, multipart=mime, headers=headers, timeout=timeout)
        finally:
            mime.close()
    return cli.post(url, data=campos,
                    files={nom_camp: (nom_fitxer, contingut, content_type)},
                    headers=headers, timeout=timeout)


def _html_vpe(sesion: SesionEcooparts, cli, idpedido: str) -> str:
    """HTML del detall del pedido (POST ?pag=vpe, SENSE x-requested-with: amb
    aquesta capçalera el servidor tornava una altra cosa en la prova real)."""
    sesion.cookie(cli)
    try:
        r = cli.post(
            _BACKOFFICE_PED_URL,
            params={"pag": "vpe"},
            data={"id_pedido": idpedido},
            headers={**_HEADERS_BASE,
                     "Referer": f"{BASE}/backoffice/?pag=ped",
                     "Content-Type": "application/x-www-form-urlencoded"},
            timeout=_TIMEOUT)
    except _HTTP_ERRORS as e:
        raise EcoopartsError(
            f"Ecooparts: error de xarxa carregant el pedido {idpedido}: {e}") from e
    if r.status_code >= 400:
        raise EcoopartsError(
            f"Ecooparts: HTTP {r.status_code} carregant el pedido {idpedido}: "
            f"{(r.text or '').strip()[:200]!r}")
    return r.text


def tiene_factura(sesion: SesionEcooparts, cli, idpedido: str) -> bool:
    """True si el detall del pedido ja té factura pujada.

    Estat SENSE factura (confirmat real): hi ha `#ClientInvoiceUpload`, el botó
    `#ClientInvoiceDownload` és `display:none` i NO hi ha `#ClientInvoiceDelete`.
    Amb factura: apareix "Ver factura" (visible) i `#ClientInvoiceDelete`.
    Si la pàgina no té `#ClientInvoiceUpload` (sessió caducada, format canviat)
    llença EcoopartsError — mai es dona per bo "sense factura" sense veure el
    camp, perquè això duria a pujar a cegues."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(_html_vpe(sesion, cli, idpedido), "html.parser")
    if soup.select_one("#ClientInvoiceUpload") is None:
        raise EcoopartsError(
            f"Ecooparts: el detall del pedido {idpedido} no té el camp "
            "'Subir factura' (sessió caducada o canvi de format?).")
    if soup.select_one("#ClientInvoiceDelete") is not None:
        return True
    descarrega = soup.select_one("#ClientInvoiceDownload")
    if descarrega is not None:
        estil = (descarrega.get("style") or "").replace(" ", "").lower()
        return "display:none" not in estil
    return False


def verificar_factura(sesion: SesionEcooparts, cli, codigo_pedido: str) -> int:
    """GET downloadInvoice.php: retorna els bytes del PDF servit o llença
    EcoopartsError si no és un PDF (cap factura / error)."""
    sesion.cookie(cli)
    try:
        r = cli.get(
            f"{BASE}/functions/downloadInvoice.php",
            params={"ReferenceId": _b64(codigo_pedido)},
            headers=_HEADERS_BASE, timeout=_TIMEOUT)
    except _HTTP_ERRORS as e:
        raise EcoopartsError(
            f"Ecooparts: error de xarxa verificant la factura de {codigo_pedido}: {e}") from e
    cos = r.content or b""
    if r.status_code != 200 or not cos.startswith(b"%PDF"):
        raise EcoopartsError(
            f"Ecooparts: la factura de {codigo_pedido} no es pot descarregar "
            f"(HTTP {r.status_code}, {len(cos)} bytes).")
    return len(cos)


def subir_factura(sesion: SesionEcooparts, cli, idpedido: str, codigo_pedido: str,
                  pdf_bytes: bytes, nombre_pdf: str, *, dry_run: bool = False) -> int:
    """Puja `pdf_bytes` com a factura del pedido i verifica que el servidor la
    serveix. Retorna els bytes del PDF que serveix Ecooparts després.

    No es crida mai des d'un llistat/classificació: només des del punt
    d'execució real, darrere del "SI" de l'usuari."""
    if not pdf_bytes.startswith(b"%PDF"):
        raise EcoopartsError(f"La factura de {codigo_pedido} no és un PDF.")
    if len(pdf_bytes) > _MAX_FACTURA_BYTES:
        raise EcoopartsError(
            f"La factura de {codigo_pedido} fa {len(pdf_bytes)} bytes "
            f"(màxim {_MAX_FACTURA_BYTES}).")

    data = {
        "refpedido": _b64(codigo_pedido),
        "idpedi": _b64(str(idpedido)),
        "tipoUpgr": _b64("V"),
        "urlActual": _b64(f"{BASE}/backoffice/?pag=ped"),
        "type": "2",
    }
    if dry_run:
        print(f"[--dry-run] POST {_UPDATE_PEDIDO_URL}  (multipart)")
        print(f"  ClientInvoiceUpload = {nombre_pdf} (el PDF es descarrega de VO en executar)")
        print(f"  refpedido={data['refpedido']}  idpedi={data['idpedi']}  "
              f"tipoUpgr={data['tipoUpgr']}  type=2")
        return 0

    sesion.cookie(cli)
    try:
        r = _post_multipart(
            cli, _UPDATE_PEDIDO_URL, data, "ClientInvoiceUpload", nombre_pdf,
            pdf_bytes, "application/pdf",
            {**_HEADERS_BASE, "Referer": f"{BASE}/backoffice/?pag=vpe",
             "Origin": BASE},
            _TIMEOUT)
    except _HTTP_ERRORS as e:
        raise EcoopartsError(
            f"Ecooparts: error de xarxa pujant la factura de {codigo_pedido}: {e}") from e

    if r.status_code >= 400:
        raise EcoopartsError(
            f"Ecooparts: HTTP {r.status_code} pujant la factura de {codigo_pedido}: "
            f"{(r.text or '').strip()[:300]!r}")
    resposta = _json_de_resposta(r.text or "")
    if resposta is None:
        raise EcoopartsError(
            f"Ecooparts: resposta no-JSON pujant la factura de {codigo_pedido}: "
            f"{(r.text or '')[:200]!r}")
    if resposta.get("error") is not False:
        raise EcoopartsError(
            f"Ecooparts: no s'ha pogut pujar la factura de {codigo_pedido}: "
            f"{str(resposta)[:300]}")
    return verificar_factura(sesion, cli, codigo_pedido)


# --- Rotura de stock --------------------------------------------------------

def _extract_input_value(html: str, name: str) -> str:
    """Extreu el value d'un <input name="X" value="Y"> de HTML."""
    for pat in (
        r'<input[^>]*\bname="' + re.escape(name) + r'"[^>]*\bvalue="([^"]*)"',
        r'<input[^>]*\bvalue="([^"]*)"[^>]*\bname="' + re.escape(name) + r'"',
    ):
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            return m.group(1)
    return ""


def obtener_piezas_vpe(sesion: SesionEcooparts, cli,
                        idpedido: str) -> "VpeInfo":
    """POST ?pag=vpe amb id_pedido=<idpedido>. Retorna VpeInfo.

    Per cada <tr> del tbody de peces extreu:
      - codi (id_referencia_plataforma): idProducto= a l'onclick de "Copiar URL solicitud reseña"
      - refprod (id intern Ecooparts): 'refprod':<num> a l'onclick de "Solicitar cancelación"
    També llegeix idestado (option selected de #estado), transportista (#transenvven)
    i tracking (#transenvventracknum).
    """
    sesion.cookie(cli)
    try:
        r = cli.post(
            _BACKOFFICE_PED_URL,
            params={"pag": "vpe"},
            data={"id_pedido": idpedido},
            headers={**_HEADERS_BASE,
                     "Referer": f"{BASE}/backoffice/?pag=ped&case=wt",
                     "Content-Type": "application/x-www-form-urlencoded"},
            timeout=_TIMEOUT)
        r.raise_for_status()
    except _HTTP_ERRORS as e:
        raise EcoopartsError(
            f"Ecooparts: error carregant peces per {idpedido}: {e}") from e

    html = r.text
    piezas: dict[str, str] = {}

    tbody_m = re.search(
        r'<tbody\b[^>]*class="[^"]*card-table__body[^"]*"[^>]*>(.*?)</tbody>',
        html, re.DOTALL | re.IGNORECASE)
    if tbody_m:
        for tr_seg in re.split(r'<tr\b', tbody_m.group(1), flags=re.IGNORECASE):
            codi_m = re.search(r'idProducto=(\d+)', tr_seg)
            refprod_m = re.search(r"'refprod'\s*:\s*(\d+)", tr_seg)
            if codi_m and refprod_m:
                piezas[codi_m.group(1)] = refprod_m.group(1)

    # idestado: <option ... selected>
    idestado = ""
    sel_m = re.search(r'<select[^>]*\bid="estado"[^>]*>(.*?)</select>',
                      html, re.DOTALL | re.IGNORECASE)
    if sel_m:
        for opt_m in re.finditer(r'<option\b([^>]*)>', sel_m.group(1), re.IGNORECASE):
            if "selected" in opt_m.group(1).lower():
                val_m = re.search(r'value="(\d+)"', opt_m.group(1), re.IGNORECASE)
                if val_m:
                    idestado = val_m.group(1)
                    break

    # transportista i tracking
    trans_m = re.search(r'<input\b[^>]*\bid="transenvven"[^>]*\bvalue="([^"]*)"',
                        html, re.IGNORECASE)
    track_m = re.search(r'<input\b[^>]*\bid="transenvventracknum"[^>]*\bvalue="([^"]*)"',
                        html, re.IGNORECASE)
    transportista = trans_m.group(1) if trans_m else ""
    tracking = track_m.group(1) if track_m else ""
    url_m = re.search(r'<input\b[^>]*\bid="transenvventrackurl"[^>]*\bvalue="([^"]*)"',
                      html, re.IGNORECASE)
    tracking_url = html_lib.unescape(url_m.group(1)) if url_m else ""

    return VpeInfo(piezas=piezas, idestado=idestado,
                   transportista=transportista, tracking=tracking,
                   tracking_url=tracking_url)


def obtener_idvend(sesion: SesionEcooparts, cli,
                   codigo_pedido: str, refprod: str) -> str:
    """POST ?pag=cpd amb refped=<codigo_pedido> i refprod=<refprod>. Retorna idvend.
    Caché per sessió."""
    cache_key = f"{codigo_pedido}:{refprod}"
    cached = getattr(sesion, "_idvend_cache", {}).get(cache_key)
    if cached:
        return cached

    sesion.cookie(cli)
    try:
        r = cli.post(
            _BACKOFFICE_PED_URL,
            params={"pag": "cpd"},
            data={"refped": codigo_pedido, "refprod": refprod},
            headers={**_HEADERS_BASE,
                     "Referer": f"{BASE}/backoffice/?pag=vpe",
                     "Content-Type": "application/x-www-form-urlencoded",
                     "X-Requested-With": "XMLHttpRequest"},
            timeout=_TIMEOUT)
        r.raise_for_status()
    except _HTTP_ERRORS as e:
        raise EcoopartsError(
            f"Ecooparts: error carregant idvend per {codigo_pedido}/{refprod}: {e}") from e

    m = re.search(r"var\s+idvend\s*=\s*'([^']+)'", r.text, re.IGNORECASE)
    idvend = m.group(1) if m else ""
    if not idvend:
        raise EcoopartsError(
            f"Ecooparts: no s'ha trobat idvend a la pàgina cpd "
            f"per {codigo_pedido}/{refprod}")

    if hasattr(sesion, "_idvend_cache"):
        sesion._idvend_cache[cache_key] = idvend
    return idvend


def marcar_rotura_stock(sesion: SesionEcooparts, cli,
                         idpedido: str, id_producto: str, idvend: str,
                         *, dry_run: bool = False) -> None:
    """Crea una sol·licitud de devolució per peça a Ecooparts.

    IRREVERSIBLE — mai sense confirmació explícita de l'usuari.
    Mai cridar des dels tests sense dry_run=True.
    Lança RoturaStockError si la resposta no és HTTP 200 + cos buit.
    """
    idped_b64 = base64.b64encode(idpedido.encode()).decode()
    idprod_b64 = base64.b64encode(id_producto.encode()).decode()

    if dry_run:
        print(f"[--dry-run] POST {_ADD_DEV_URL}")
        print(f"  idped  = {idped_b64}  (base64 de {idpedido!r})")
        print(f"  idprod = {idprod_b64}  (base64 de {id_producto!r})")
        print(f"  type   = 7")
        print(f"  idvend = {idvend}")
        return

    sesion.cookie(cli)
    try:
        r = cli.post(
            _ADD_DEV_URL,
            data={
                "idped": idped_b64,
                "idprod": idprod_b64,
                "type": "7",
                "idvend": idvend,
                "det": "",
                "agent": "true",
                "imagenes": "",
            },
            headers={**_HEADERS_BASE, "Referer": f"{BASE}/backoffice/"},
            timeout=_TIMEOUT)
        r.raise_for_status()
    except _HTTP_ERRORS as e:
        raise RoturaStockError(
            f"Ecooparts: error de xarxa en aj_add_producto_devolucion "
            f"per {id_producto}: {e}") from e

    body = r.text.strip()
    if body:
        raise RoturaStockError(
            f"Ecooparts: aj_add_producto_devolucion retornat error per "
            f"{id_producto}: {body[:200]!r}")


def marcar_sin_transporte(sesion: SesionEcooparts, cli,
                           idpedido: str, idestado: int,
                           transportista_actual: str = "",
                           tracking_actual: str = "",
                           *, dry_run: bool = False) -> None:
    """Rotura total: escriu transportista="-" i tracking="-" a Ecooparts.

    Manté idestado actual (no canvia a 3).
    Idempotent: skip NOMÉS si transportista_actual=="-" AND tracking_actual=="-".
    IRREVERSIBLE — mai sense confirmació explícita.
    """
    if transportista_actual == "-" and tracking_actual == "-":
        if dry_run:
            print(f"[--dry-run] marcar_sin_transporte({idpedido!r})"
                  " — ja té '-'/'-', skip")
        return

    if dry_run:
        print(f"[--dry-run] POST {_PEDIDOS_URL}")
        print(f"  idpedi             = {idpedido}")
        print(f"  idestado           = {idestado}  (sense canvi)")
        print(f"  transenvvennom     = -")
        print(f"  transenvventracnum = -")
        print(f"  transenvventracurl = (buit)")
        return

    sesion.cookie(cli)
    try:
        r = cli.post(
            _PEDIDOS_URL,
            data={
                "idpedi": idpedido,
                "idestado": str(idestado),
                "transenvvennom": "-",
                "transenvventracnum": "-",
                "transenvventracurl": "",
            },
            headers={**_HEADERS_BASE, "Referer": f"{BASE}/backoffice/"},
            timeout=_TIMEOUT)
        r.raise_for_status()
    except _HTTP_ERRORS as e:
        raise EcoopartsError(
            f"Ecooparts: error de xarxa marcant sin_transporte {idpedido}: {e}") from e

    if r.text.strip().lower() != "ok":
        raise EcoopartsError(
            f"Ecooparts: resposta inesperada marcant sin_transporte {idpedido}: "
            f"{r.text[:200]!r}")
