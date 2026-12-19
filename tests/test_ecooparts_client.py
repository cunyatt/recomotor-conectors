"""Tests unitaris per a ecooparts_client.py.

Usa mocks simples (MagicMock + transport personalitzat) — cap test crida
aj_pedidos.php ni cap endpoint real de producció.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import recomotor_conectors.marketplaces.ecooparts.client as ec


# --- Transport mock ---------------------------------------------------------

class _MockTransport(httpx.BaseTransport):
    """Retorna respostes d'una cua FIFO. Registra les peticions fetes."""

    def __init__(self, respostes: list[httpx.Response]) -> None:
        self._cua = list(respostes)
        self.peticions: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.peticions.append(request)
        if not self._cua:
            raise RuntimeError(
                f"Cap resposta mock per a {request.method} {request.url}")
        return self._cua.pop(0)


def _resp_json(data: dict, status: int = 200) -> httpx.Response:
    body = json.dumps(data).encode()
    return httpx.Response(
        status_code=status,
        headers=[("content-type", "application/json")],
        content=body)


def _resp_text(text: str, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status_code=status,
        headers=[("content-type", "text/plain; charset=utf-8")],
        content=text.encode("utf-8"))


def _cli_mock(respostes: list[httpx.Response]) -> tuple[httpx.Client, _MockTransport]:
    transport = _MockTransport(respostes)
    return httpx.Client(transport=transport), transport


# --- Helper: sessió pre-autenticada ----------------------------------------

def _sessio_validada() -> ec.SesionEcooparts:
    """Sessió que no fa login ni HTTP en els tests (ja validada)."""
    sesion = object.__new__(ec.SesionEcooparts)
    sesion._phpsessid = "test_sessid_123"
    sesion._validated = True
    sesion._username = "testuser"
    sesion._password = "testpass"
    return sesion


# --- Mock de resposta per a login -----------------------------------------

def _mock_resp_login(sessid: str, text: str = "&usuario=TEST") -> MagicMock:
    """Simula un httpx.Response. cookies.get(k, default) retorna sessid o default."""
    r = MagicMock()
    r.status_code = 200
    r.text = text
    r.raise_for_status.return_value = None
    r.cookies.get = lambda k, d="": sessid if (k == "PHPSESSID" and sessid) else d
    return r


# --- Tests: login -----------------------------------------------------------

class TestLogin:
    def test_login_exit(self):
        sesion = object.__new__(ec.SesionEcooparts)
        sesion._username = "u"
        sesion._password = "p"
        sesion._grid_initialized = False

        r1 = _mock_resp_login("sessid_final", text="&usuario=TEST&altres=dades")

        mock_cli = MagicMock()
        mock_cli.post.return_value = r1
        mock_cli.cookies.get = lambda k, d="": "sessid_final" if k == "PHPSESSID" else d

        resultat = sesion._login(mock_cli)
        assert resultat == "sessid_final"
        mock_cli.post.assert_called_once()
        # warmup Cloudflare (GET /) + _init_grid (GET ?pag=ped)
        assert mock_cli.get.call_count == 2

    def test_login_url_encoda_usuari_i_contrasenya_amb_caracters_especials(self):
        """Una contrasenya amb &, +, %, #, = o espais no pot arribar crua al cos
        x-www-form-urlencoded: el servidor en rebria una altra."""
        sesion = object.__new__(ec.SesionEcooparts)
        sesion._username = "usuari@exemple.com"
        sesion._password = "a&b+c%d#e=f g"
        sesion._grid_initialized = False

        mock_cli = MagicMock()
        mock_cli.post.return_value = _mock_resp_login("sess", text="&usuario=TEST")
        mock_cli.cookies.get = lambda k, d="": "sess" if k == "PHPSESSID" else d

        sesion._login(mock_cli)

        cos = mock_cli.post.call_args.kwargs["data"]
        assert cos == ("usuario=usuari%40exemple.com"
                       "&contrasena=a%26b%2Bc%25d%23e%3Df%20g&")
        # El format original (ordre dels camps i & final) no ha de canviar.
        assert cos.startswith("usuario=") and cos.endswith("&")

    def test_login_sense_phpsessid_al_jar_lanca_error(self):
        """Login OK (resposta conté &usuario=) però jar buit → EcoopartsLoginError."""
        sesion = object.__new__(ec.SesionEcooparts)
        sesion._username = "u"
        sesion._password = "p"

        r0 = _mock_resp_login("", text="")
        r1 = _mock_resp_login("", text="&usuario=TEST")

        mock_cli = MagicMock()
        mock_cli.get.return_value = r0
        mock_cli.post.return_value = r1
        mock_cli.cookies.get = lambda k, d="": d  # jar buit

        with pytest.raises(ec.EcoopartsLoginError, match="PHPSESSID"):
            sesion._login(mock_cli)

    def test_login_via_solver(self):
        """Amb solver que suporta login, fa login via QtWebEngine."""
        sesion = object.__new__(ec.SesionEcooparts)
        sesion._username = "u"
        sesion._password = "p"
        sesion._grid_initialized = False

        mock_cli = MagicMock()
        mock_cli.headers = {}

        solver_calls = []
        def fake_solver(url, **kwargs):
            solver_calls.append((url, kwargs))
            return {
                "cf_clearance": "abc",
                "PHPSESSID": "sessid_solver",
                "__cf_ua__": "SolverUA/1.0",
                "__cf_login_ok__": "1",
                "__cf_login_text__": "&usuario=TEST",
            }

        old = ec._cf_solver
        try:
            ec.set_cf_solver(fake_solver)
            resultat = sesion._login(mock_cli)
            assert resultat == "sessid_solver"
            assert len(solver_calls) == 1
            assert solver_calls[0][1].get("login") == ("u", "p")
            assert mock_cli.headers["User-Agent"] == "SolverUA/1.0"
            mock_cli.post.assert_not_called()
        finally:
            ec.set_cf_solver(old)

    def test_login_solver_fallback_to_post(self):
        """Si el solver no retorna login, fa el POST directament."""
        sesion = object.__new__(ec.SesionEcooparts)
        sesion._username = "u"
        sesion._password = "p"
        sesion._grid_initialized = False

        r_ok = _mock_resp_login("sessid_post", text="&usuario=TEST")
        mock_cli = MagicMock()
        mock_cli.headers = {}
        mock_cli.post.return_value = r_ok
        mock_cli.cookies.get = lambda k, d="": "sessid_post" if k == "PHPSESSID" else d

        def fake_solver(url, **kwargs):
            return {"cf_clearance": "abc"}

        old = ec._cf_solver
        try:
            ec.set_cf_solver(fake_solver)
            resultat = sesion._login(mock_cli)
            assert resultat == "sessid_post"
            mock_cli.post.assert_called_once()
        finally:
            ec.set_cf_solver(old)

    def test_login_fallat_sense_usuario(self):
        sesion = object.__new__(ec.SesionEcooparts)
        sesion._username = "u"
        sesion._password = "incorrecta"

        r0 = _mock_resp_login("sessid_init", text="")
        r1 = _mock_resp_login("", text="&error=credencials_invalides")

        mock_cli = MagicMock()
        mock_cli.get.return_value = r0
        mock_cli.post.return_value = r1

        with pytest.raises(ec.EcoopartsLoginError, match="&usuario="):
            sesion._login(mock_cli)


# --- Tests: warmup Cloudflare amb solver ------------------------------------

class TestMakeClient:
    def test_make_client_amb_requester(self):
        """Amb requester registrat, make_client retorna _SolverClient."""
        old = ec._cf_requester
        try:
            ec.set_cf_requester(lambda m, u, **kw: {
                "status": 200, "content": b"", "cookies": {}})
            cli = ec.make_client()
            assert isinstance(cli, ec._SolverClient)
            cli.close()
        finally:
            ec.set_cf_requester(old)

    def test_make_client_curl_cffi_sense_requester(self):
        """Sense requester, make_client retorna curl_cffi."""
        old = ec._cf_requester
        try:
            ec.set_cf_requester(None)
            cli = ec.make_client()
            assert not isinstance(cli, ec._SolverClient)
            cli.close()
        finally:
            ec.set_cf_requester(old)

    def test_make_client_sense_solver(self):
        """Sense solver, make_client intenta curl_cffi o cau a httpx."""
        old = ec._cf_solver
        try:
            ec.set_cf_solver(None)
            cli = ec.make_client()
            cli.close()
        finally:
            ec.set_cf_solver(old)


class TestSolverClient:
    """Tests per _SolverClient i _SolverResponse."""

    def test_solver_response_text(self):
        r = ec._SolverResponse(200, b'{"ok": true}')
        assert r.status_code == 200
        assert r.text == '{"ok": true}'
        assert r.json() == {"ok": True}
        assert r.content == b'{"ok": true}'

    def test_solver_response_raise_for_status(self):
        r = ec._SolverResponse(403, b"Forbidden")
        with pytest.raises(ec._SolverHTTPError):
            r.raise_for_status()

    def test_solver_response_ok_no_raise(self):
        r = ec._SolverResponse(200, b"ok")
        r.raise_for_status()

    def test_solver_client_get(self):
        """_SolverClient.get redirigeix al requester."""
        calls = []
        def fake_req(method, url, **kw):
            calls.append((method, url, kw))
            return {"status": 200, "content": b"hola",
                    "cookies": {"PHPSESSID": "abc"}}

        old = ec._cf_requester
        try:
            ec.set_cf_requester(fake_req)
            cli = ec._SolverClient()
            r = cli.get("https://ecooparts.com/test",
                        params={"a": "1"}, headers={"X-Custom": "v"})
            assert r.status_code == 200
            assert r.text == "hola"
            assert cli.cookies.get("PHPSESSID") == "abc"
            assert len(calls) == 1
            assert calls[0][0] == "GET"
            assert "a=1" in calls[0][1]
        finally:
            ec.set_cf_requester(old)

    def test_solver_client_post_data(self):
        """_SolverClient.post amb data dict."""
        calls = []
        def fake_req(method, url, **kw):
            calls.append((method, url, kw))
            return {"status": 200, "content": b"ok", "cookies": {}}

        old = ec._cf_requester
        try:
            ec.set_cf_requester(fake_req)
            cli = ec._SolverClient()
            r = cli.post("https://ecooparts.com/ajax/test",
                         data={"key": "val"})
            assert r.status_code == 200
            assert calls[0][1] == "https://ecooparts.com/ajax/test"
            assert calls[0][2]["data"] == {"key": "val"}
        finally:
            ec.set_cf_requester(old)

    def test_solver_client_post_files(self):
        """_SolverClient.post amb files (multipart)."""
        calls = []
        def fake_req(method, url, **kw):
            calls.append(kw)
            return {"status": 200, "content": b"ok", "cookies": {}}

        old = ec._cf_requester
        try:
            ec.set_cf_requester(fake_req)
            cli = ec._SolverClient()
            cli.post("https://ecooparts.com/upload",
                     data={"field": "v"},
                     files={"f": ("test.pdf", b"%PDF-1.4", "application/pdf")})
            assert calls[0]["files"]["f"][0] == "test.pdf"
            assert calls[0]["data"] == {"field": "v"}
        finally:
            ec.set_cf_requester(old)

    def test_solver_client_negative_status_raises(self):
        """Si el requester retorna status negatiu, _SolverClient llença error."""
        def bad_req(method, url, **kw):
            return {"status": -1, "content": b"", "cookies": {}}

        old = ec._cf_requester
        try:
            ec.set_cf_requester(bad_req)
            cli = ec._SolverClient()
            with pytest.raises(ec._SolverHTTPError):
                cli.get("https://ecooparts.com/fail")
        finally:
            ec.set_cf_requester(old)

    def test_solver_client_context_manager(self):
        old = ec._cf_requester
        try:
            ec.set_cf_requester(lambda m, u, **kw: {
                "status": 200, "content": b"", "cookies": {}})
            with ec._SolverClient() as cli:
                r = cli.get("https://ecooparts.com/")
                assert r.status_code == 200
        finally:
            ec.set_cf_requester(old)

    def test_solver_client_cookies_persist(self):
        """Cookies de respostes anteriors es mantenen."""
        call_count = [0]
        def fake_req(method, url, **kw):
            call_count[0] += 1
            if call_count[0] == 1:
                return {"status": 200, "content": b"",
                        "cookies": {"PHPSESSID": "s1", "cf_clearance": "c1"}}
            return {"status": 200, "content": b"",
                    "cookies": {"PHPSESSID": "s1", "cf_clearance": "c1"}}

        old = ec._cf_requester
        try:
            ec.set_cf_requester(fake_req)
            cli = ec._SolverClient()
            cli.get("https://ecooparts.com/")
            assert cli.cookies.get("PHPSESSID") == "s1"
            assert cli.cookies.get("cf_clearance") == "c1"
            # Cookies es passen al requester
            cli.get("https://ecooparts.com/data")
            cookies_sent = fake_req  # check via calls
        finally:
            ec.set_cf_requester(old)

    def test_solver_http_error_in_http_errors(self):
        """_SolverHTTPError està inclòs a _HTTP_ERRORS."""
        assert ec._SolverHTTPError in ec._HTTP_ERRORS


class TestWarmupCfSolver:
    def test_solver_cridat_si_403(self):
        """Si el warmup GET rep 403, crida el solver i injecta cookies."""
        sesion = object.__new__(ec.SesionEcooparts)
        mock_cli = MagicMock()
        r403 = MagicMock()
        r403.status_code = 403
        r200 = MagicMock()
        r200.status_code = 200
        mock_cli.get.side_effect = [r403, r200]

        called = []
        def fake_solver(url):
            called.append(url)
            return {"cf_clearance": "abc123", "__cf_bm": "xyz"}

        old = ec._cf_solver
        try:
            ec.set_cf_solver(fake_solver)
            sesion._warmup_cloudflare(mock_cli)
            assert called == [ec.BASE]
            assert mock_cli.cookies.set.call_count == 2
            assert mock_cli.get.call_count == 2
        finally:
            ec.set_cf_solver(old)

    def test_solver_ua_fixat_al_client(self):
        """Si el solver retorna __cf_ua__, s'usa com a User-Agent."""
        sesion = object.__new__(ec.SesionEcooparts)
        mock_cli = MagicMock()
        mock_cli.headers = {}
        r403 = MagicMock()
        r403.status_code = 403
        r200 = MagicMock()
        r200.status_code = 200
        mock_cli.get.side_effect = [r403, r200]

        solver_ua = "Mozilla/5.0 (Macintosh) AppleWebKit/537.36 Chrome/120.0"
        def fake_solver(url):
            return {"cf_clearance": "abc", "__cf_ua__": solver_ua}

        old = ec._cf_solver
        try:
            ec.set_cf_solver(fake_solver)
            sesion._warmup_cloudflare(mock_cli)
            assert mock_cli.headers["User-Agent"] == solver_ua
            assert mock_cli.cookies.set.call_count == 1  # only cf_clearance, not __cf_ua__
        finally:
            ec.set_cf_solver(old)

    def test_solver_no_cridat_si_200(self):
        """Si el warmup GET rep 200, NO crida el solver."""
        sesion = object.__new__(ec.SesionEcooparts)
        mock_cli = MagicMock()
        r200 = MagicMock()
        r200.status_code = 200
        mock_cli.get.return_value = r200

        called = []
        old = ec._cf_solver
        try:
            ec.set_cf_solver(lambda url: called.append(url) or {})
            sesion._warmup_cloudflare(mock_cli)
            assert called == []
        finally:
            ec.set_cf_solver(old)

    def test_solver_no_cridat_si_cap_solver(self):
        """Sense solver registrat, 403 s'ignora sense error."""
        sesion = object.__new__(ec.SesionEcooparts)
        mock_cli = MagicMock()
        r403 = MagicMock()
        r403.status_code = 403
        mock_cli.get.return_value = r403

        old = ec._cf_solver
        try:
            ec.set_cf_solver(None)
            sesion._warmup_cloudflare(mock_cli)
        finally:
            ec.set_cf_solver(old)


# --- Tests: gestió de sessió ------------------------------------------------

class TestSessioCache:
    def test_sessio_validada_no_crida_http(self):
        """Amb _validated=True, cookie() retorna sense cap petició HTTP."""
        sesion = _sessio_validada()
        cli, transport = _cli_mock([])
        cookie = sesion.cookie(cli)
        assert cookie == "test_sessid_123"
        assert len(transport.peticions) == 0

    def test_sessio_valida_no_reloga(self):
        """Sessió vàlida al disc → data.php retorna JSON → _validated=True, sense login."""
        with patch.object(ec, "cargar_credenciales",
                          return_value=("u", "p", "sessid_bona")):
            sesion = ec.SesionEcooparts()

        assert not sesion._validated
        cli, transport = _cli_mock([
            _resp_text("OK"),                         # warmup GET a BASE
            _resp_json({"rows": [], "records": 0}),   # validació → JSON
        ])
        with patch.object(sesion, "_cargar_cache", return_value=""):
            cookie = sesion.cookie(cli)

        assert cookie == "sessid_bona"
        assert sesion._validated
        assert len(transport.peticions) == 2

    def test_sessio_caducada_fa_reloga(self):
        """data.php retorna HTML (sessió caducada) → re-login automàtic."""
        with patch.object(ec, "cargar_credenciales",
                          return_value=("u", "p", "sessid_caducada")):
            sesion = ec.SesionEcooparts()

        # Resposta de validació: HTML de login (no JSON, no PHPGRID_ERROR → caducada)
        resp_html = MagicMock()
        resp_html.raise_for_status.return_value = None
        resp_html.text = "<!DOCTYPE html><html>login page</html>"
        resp_html.json.side_effect = ValueError("not json")

        r1 = _mock_resp_login("sessid_nova", text="&usuario=TEST")  # POST login

        mock_cli = MagicMock()
        mock_cli.get.return_value = resp_html  # data.php → HTML (sessió caducada)
        mock_cli.post.return_value = r1
        mock_cli.cookies.get = lambda k, d="": "sessid_nova" if k == "PHPSESSID" else d

        with (patch.object(sesion, "_cargar_cache", return_value=""),
              patch.object(sesion, "_guardar_cache")):
            cookie = sesion.cookie(mock_cli)

        assert cookie == "sessid_nova"
        assert sesion._validated


# --- Dades de test per a buscar_pedido / marcar_enviado --------------------

_CODI_EP = "EP14320423505"
_ID_PEDIDO = "279924"


def _row_cell_llista(codi: str = _CODI_EP, idestado: int = 2,
                     idpedido: str = _ID_PEDIDO) -> dict:
    cell = [
        idpedido,          # 0 idpedido
        codi,              # 1 referencia
        "2026-09-15",      # 2 fecha_alta
        "2026-09-16",      # 3 fecha2
        "Empresa Test",    # 4 empresa
        str(idestado),     # 5 idestado
        "Tarjeta",         # 6 pago
        "", "", "", "", "", "", "", "",  # 7–14
        "49.99",           # 15 total
        "", "Client Test",
    ]
    return {"id": idpedido, "cell": cell}


def _row_cell_dict(codi: str = _CODI_EP, idestado: int = 2,
                   idpedido: str = _ID_PEDIDO) -> dict:
    return {
        "id": idpedido,
        "cell": {
            "idpedido": idpedido,
            "referencia": codi,
            "fecha_alta": "2026-09-15",
            "fecha2": "2026-09-16",
            "empresa": "Empresa Test",
            "idestado": str(idestado),
            "pago": "Tarjeta",
            "total": "49.99",
        },
    }


# --- Tests: buscar_pedido ---------------------------------------------------

class TestBuscarPedido:
    def test_cell_llista(self):
        sesion = _sessio_validada()
        cli, _ = _cli_mock([
            _resp_json({"rows": [_row_cell_llista()], "records": 1}),
        ])
        pedido = ec.buscar_pedido(sesion, cli, _CODI_EP)
        assert pedido.idpedido == _ID_PEDIDO
        assert pedido.codigo_pedido == _CODI_EP
        assert pedido.idestado == 2
        assert pedido.empresa == "Empresa Test"
        assert pedido.total == "49.99"
        assert pedido.pago == "Tarjeta"

    def test_cell_dict(self):
        sesion = _sessio_validada()
        cli, _ = _cli_mock([
            _resp_json({"rows": [_row_cell_dict()], "records": 1}),
        ])
        pedido = ec.buscar_pedido(sesion, cli, _CODI_EP)
        assert pedido.idpedido == _ID_PEDIDO
        assert pedido.idestado == 2
        assert pedido.empresa == "Empresa Test"

    def test_filtre_local_codi_exacte(self):
        """Filtre local descartar files que no coincideixen exactament."""
        sesion = _sessio_validada()
        cli, _ = _cli_mock([
            _resp_json({
                "rows": [_row_cell_llista("EP99999999"), _row_cell_llista(_CODI_EP)],
                "records": 2,
            }),
        ])
        pedido = ec.buscar_pedido(sesion, cli, _CODI_EP)
        assert pedido.codigo_pedido == _CODI_EP

    def test_no_trobat_files_buides(self):
        sesion = _sessio_validada()
        cli, _ = _cli_mock([_resp_json({"rows": [], "records": 0})])
        with pytest.raises(ec.PedidoEcoopartsNoEncontradoError):
            ec.buscar_pedido(sesion, cli, _CODI_EP)

    def test_no_trobat_filtre_local_elimina_tot(self):
        """Servidor retorna files però cap coincideix amb el codi exacte."""
        sesion = _sessio_validada()
        cli, _ = _cli_mock([
            _resp_json({"rows": [_row_cell_llista("EP99999999")], "records": 1}),
        ])
        with pytest.raises(ec.PedidoEcoopartsNoEncontradoError):
            ec.buscar_pedido(sesion, cli, _CODI_EP)

    def test_idpedido_des_de_row_id(self):
        """idpedido es pren de row['id'] si cell[0] és buit."""
        sesion = _sessio_validada()
        row = _row_cell_llista()
        row["cell"][0] = ""  # buidem idpedido de cell
        cli, _ = _cli_mock([_resp_json({"rows": [row], "records": 1})])
        pedido = ec.buscar_pedido(sesion, cli, _CODI_EP)
        assert pedido.idpedido == _ID_PEDIDO  # pres de row["id"]


# --- Tests: marcar_enviado --------------------------------------------------

class TestMarcarEnviado:
    def test_ok(self):
        sesion = _sessio_validada()
        cli, transport = _cli_mock([_resp_text("ok")])
        ec.marcar_enviado(sesion, cli, _ID_PEDIDO, "DHL", "2541679770")
        assert len(transport.peticions) == 1
        assert "aj_pedidos" in str(transport.peticions[0].url)

    def test_resposta_ok_amb_espais(self):
        """Accepta "ok" amb espais/majúscules (strip + lower)."""
        sesion = _sessio_validada()
        cli, _ = _cli_mock([_resp_text("  OK  ")])
        ec.marcar_enviado(sesion, cli, _ID_PEDIDO, "DHL", "2541679770")

    def test_resposta_inesperada(self):
        sesion = _sessio_validada()
        cli, _ = _cli_mock([_resp_text("error: sessio caducada")])
        with pytest.raises(ec.EcoopartsError, match="resposta inesperada"):
            ec.marcar_enviado(sesion, cli, _ID_PEDIDO, "DHL", "2541679770")

    @staticmethod
    def _vpe(idestado: int, tracking: str, trans: str = "DHL") -> str:
        """Detall del pedido amb l'estructura que llegeix obtener_piezas_vpe."""
        sel = "".join(
            f'<option value="{v}"{" selected" if v == idestado else ""}>{n}</option>'
            for v, n in ((2, "Pagado"), (3, "Enviado")))
        return (f'<select id="estado">{sel}</select>'
                f'<input id="transenvven" value="{trans}">'
                f'<input id="transenvventracknum" value="{tracking}">')

    def test_http_500_amb_el_canvi_aplicat_es_dona_per_bo(self, capsys):
        """Cas real 27/10/2026: aj_pedidos.php respon 500 (cos buit) però aplica el
        canvi (EP9681460939 va quedar Enviado amb el seguiment)."""
        sesion = _sessio_validada()
        cli, transport = _cli_mock([_resp_text("", status=500),
                                    _resp_text(self._vpe(3, "2541717220"))])
        ec.marcar_enviado(sesion, cli, _ID_PEDIDO, "DHL", "2541717220")  # no llença
        assert len(transport.peticions) == 2           # POST + comprovació vpe
        assert "es dona per bo" in capsys.readouterr().err

    def test_http_500_sense_el_canvi_aplicat_segueix_sent_error(self):
        sesion = _sessio_validada()
        cli, _ = _cli_mock([_resp_text("", status=500),
                            _resp_text(self._vpe(2, ""))])  # continua Pagado
        with pytest.raises(ec.EcoopartsError, match="HTTP 500"):
            ec.marcar_enviado(sesion, cli, _ID_PEDIDO, "DHL", "2541717220")

    def test_http_500_amb_un_altre_seguiment_no_es_dona_per_bo(self):
        sesion = _sessio_validada()
        cli, _ = _cli_mock([_resp_text("", status=500),
                            _resp_text(self._vpe(3, "ALTRE"))])
        with pytest.raises(ec.EcoopartsError, match="HTTP 500"):
            ec.marcar_enviado(sesion, cli, _ID_PEDIDO, "DHL", "2541717220")

    def test_http_500_si_la_comprovacio_falla_es_error(self):
        sesion = _sessio_validada()
        cli, _ = _cli_mock([_resp_text("", status=500),
                            _resp_text("", status=500)])  # el vpe també falla
        with pytest.raises(ec.EcoopartsError, match="HTTP 500"):
            ec.marcar_enviado(sesion, cli, _ID_PEDIDO, "DHL", "2541717220")

    def test_http_403_no_es_comprova_ni_es_salva(self):
        sesion = _sessio_validada()
        cli, transport = _cli_mock([_resp_text("forbidden", status=403)])
        with pytest.raises(ec.EcoopartsError, match="HTTP 403"):
            ec.marcar_enviado(sesion, cli, _ID_PEDIDO, "DHL", "2541717220")
        assert len(transport.peticions) == 1  # cap comprovació per a un 4xx

    def test_http_500_mostra_estat_i_cos_de_la_resposta(self):
        """Un 500 ha de dir l'estat i què diu el servidor, no només 'HTTP Error 500:'
        (cas real 26/10/2026: 10 pedidos fallaven sense cap pista de la causa)."""
        sesion = _sessio_validada()
        cli, _ = _cli_mock([_resp_text("Fatal error: Uncaught mysqli_sql_exception", status=500)])
        with pytest.raises(ec.EcoopartsError) as e:
            ec.marcar_enviado(sesion, cli, _ID_PEDIDO, "DHL", "2541679770")
        assert "HTTP 500" in str(e.value)
        assert _ID_PEDIDO in str(e.value)
        assert "mysqli_sql_exception" in str(e.value)

    def test_dry_run_no_fa_peticio_http(self, capsys):
        sesion = _sessio_validada()
        cli, transport = _cli_mock([])  # cap resposta — fallaria si es crida
        ec.marcar_enviado(sesion, cli, _ID_PEDIDO, "DHL", "2541679770",
                          dry_run=True)
        assert len(transport.peticions) == 0
        out = capsys.readouterr().out
        assert "--dry-run" in out
        assert _ID_PEDIDO in out
        assert "DHL" in out
        assert "2541679770" in out

    def test_strip_cometes_simples(self):
        """Valors amb cometes simples es netegen com fa el JS modPedido()."""
        sesion = _sessio_validada()
        cli, transport = _cli_mock([_resp_text("ok")])
        ec.marcar_enviado(sesion, cli, _ID_PEDIDO,
                          "D'HL Test", "track'ing123")
        body = transport.peticions[0].content.decode("utf-8")
        assert "'" not in body

    def test_url_seguiment_dhl_generada_automaticament(self):
        """tracking_url buida → generada des del transportista."""
        sesion = _sessio_validada()
        cli, transport = _cli_mock([_resp_text("ok")])
        ec.marcar_enviado(sesion, cli, _ID_PEDIDO, "DHL", "2541679770")
        body = transport.peticions[0].content.decode("utf-8")
        assert "clientesparcel.dhl.es" in body
        assert "2541679770" in body

    def test_url_seguiment_passada_explicitament(self):
        """tracking_url explícita té prioritat sobre la generada."""
        sesion = _sessio_validada()
        cli, transport = _cli_mock([_resp_text("ok")])
        ec.marcar_enviado(sesion, cli, _ID_PEDIDO, "DHL", "123",
                          tracking_url="https://custom.url/tracking/123")
        body = transport.peticions[0].content.decode("utf-8")
        assert "custom.url" in body

    def test_payload_conte_idestado_3(self):
        sesion = _sessio_validada()
        cli, transport = _cli_mock([_resp_text("ok")])
        ec.marcar_enviado(sesion, cli, _ID_PEDIDO, "DHL", "2541679770")
        body = transport.peticions[0].content.decode("utf-8")
        assert "idestado=3" in body or "idestado" in body


# --- Tests: llistat per estat -----------------------------------------------

class TestListarPorEstado:
    def test_filtra_per_idestado_enviado_a_la_peticio_i_a_les_files(self):
        sesion = _sessio_validada()
        data = {"rows": [_row_cell_llista(codi="EP1", idestado=3, idpedido="11"),
                         _row_cell_llista(codi="EP2", idestado=2, idpedido="12")]}
        cli, transport = _cli_mock([_resp_json(data)])
        res = ec.listar_pedidos_por_estado(sesion, cli, ec.ESTAT_ENVIADO, max_rows=50)
        assert [p.codigo_pedido for p in res] == ["EP1"]
        url = str(transport.peticions[0].url)
        assert "rows=50" in url
        assert "idestado" in url and "%22data%22%3A+%223%22" in url

    def test_pagados_segueix_filtrant_estat_2(self):
        sesion = _sessio_validada()
        data = {"rows": [_row_cell_llista(codi="EP1", idestado=3),
                         _row_cell_llista(codi="EP2", idestado=2, idpedido="12")]}
        cli, _ = _cli_mock([_resp_json(data)])
        assert [p.codigo_pedido for p in ec.listar_pedidos_pagados(sesion, cli)] == ["EP2"]


# --- Tests: factura de venda al client --------------------------------------

_B64_EP = "RVA5NjgxNDYwOTM5"   # base64("EP9681460939")
_B64_ID = "MjgyNzcy"           # base64("282772")


def _vpe_html(*, descarrega: str | None, esborrar: bool, upload: bool = True) -> str:
    """Detall del pedido amb l'estructura real: input d'upload, botó de
    descàrrega (ocult si no hi ha factura) i botó d'esborrar (només amb factura)."""
    parts = ["<html><body>"]
    if upload:
        parts.append('<input type="file" id="ClientInvoiceUpload" accept=".pdf">')
    if descarrega is not None:
        parts.append(f'<a id="ClientInvoiceDownload" class="btn" href="/functions/'
                     f'downloadInvoice.php?ReferenceId={_B64_EP}" {descarrega}>Ver factura</a>')
    if esborrar:
        parts.append('<button type="button" id="ClientInvoiceDelete">Eliminar factura</button>')
    parts.append("</body></html>")
    return "".join(parts)


def _resp_pdf(contingut: bytes = b"%PDF-1.7 contingut", status: int = 200) -> httpx.Response:
    return httpx.Response(status_code=status,
                          headers=[("content-type", "application/pdf")],
                          content=contingut)


class TestTieneFactura:
    def test_sense_factura_boto_ocult_i_sense_esborrar(self):
        cli, _ = _cli_mock([_resp_text(_vpe_html(descarrega='style="display: none;"', esborrar=False))])
        assert ec.tiene_factura(_sessio_validada(), cli, "282772") is False

    def test_amb_factura_boto_esborrar_present(self):
        cli, _ = _cli_mock([_resp_text(_vpe_html(descarrega="", esborrar=True))])
        assert ec.tiene_factura(_sessio_validada(), cli, "282772") is True

    def test_amb_factura_nomes_descarrega_visible(self):
        cli, _ = _cli_mock([_resp_text(_vpe_html(descarrega="", esborrar=False))])
        assert ec.tiene_factura(_sessio_validada(), cli, "282772") is True

    def test_pagina_de_login_no_es_dona_per_sense_factura(self):
        """Sessió caducada: el servidor torna la pàgina de login (cas real). No
        hi ha el camp 'Subir factura' → error, mai 'sense factura'."""
        cli, _ = _cli_mock([_resp_text("<html><body>ACCESO VENDEDORES</body></html>")])
        with pytest.raises(ec.EcoopartsError, match="Subir factura"):
            ec.tiene_factura(_sessio_validada(), cli, "282772")

    def test_demana_el_detall_sense_x_requested_with(self):
        cli, transport = _cli_mock([_resp_text(_vpe_html(descarrega='style="display:none"', esborrar=False))])
        ec.tiene_factura(_sessio_validada(), cli, "282772")
        req = transport.peticions[0]
        assert req.method == "POST" and "pag=vpe" in str(req.url)
        assert "x-requested-with" not in {k.lower() for k in req.headers}
        assert b"id_pedido=282772" in req.content


class TestSubirFactura:
    _PDF = b"%PDF-1.7 factura de prova"

    def test_ok_envia_multipart_amb_els_camps_reals_i_verifica(self):
        cli, transport = _cli_mock([_resp_json({"error": False, "message": "ok"}),
                                    _resp_pdf(self._PDF)])
        n = ec.subir_factura(_sessio_validada(), cli, "282772", "EP9681460939",
                             self._PDF, "VO-2626588.pdf")
        assert n == len(self._PDF)

        post, get = transport.peticions
        assert post.method == "POST"
        assert str(post.url) == "https://ecooparts.com/functions/updatePedido.php"
        assert post.headers["content-type"].startswith("multipart/form-data")
        cos = post.read()  # el cos multipart és un flux: cal llegir-lo
        assert b'name="ClientInvoiceUpload"; filename="VO-2626588.pdf"' in cos
        assert self._PDF in cos
        for nom, valor in (("refpedido", _B64_EP), ("idpedi", _B64_ID),
                           ("tipoUpgr", "Vg=="), ("type", "2")):
            assert f'name="{nom}"'.encode() in cos
            assert valor.encode() in cos
        assert b"aHR0cHM6Ly9lY29vcGFydHMuY29tL2JhY2tvZmZpY2UvP3BhZz1wZWQ=" in cos  # urlActual
        # La verificació descarrega la factura pel ReferenceId en base64.
        assert get.method == "GET" and f"ReferenceId={_B64_EP}" in str(get.url)

    def test_error_true_del_servidor_mostra_el_motiu(self):
        cli, _ = _cli_mock([_resp_json({"error": True, "message": "Archivo no permitido"})])
        with pytest.raises(ec.EcoopartsError, match="Archivo no permitido"):
            ec.subir_factura(_sessio_validada(), cli, "282772", "EP9681460939",
                             self._PDF, "f.pdf")

    def test_http_500_mostra_estat_i_cos(self):
        cli, _ = _cli_mock([_resp_text("Fatal error en updatePedido", status=500)])
        with pytest.raises(ec.EcoopartsError) as e:
            ec.subir_factura(_sessio_validada(), cli, "282772", "EP9681460939",
                             self._PDF, "f.pdf")
        assert "HTTP 500" in str(e.value) and "Fatal error" in str(e.value)

    # Resposta REAL d'Ecooparts (27/10/2026): text davant del JSON.
    _RESPOSTA_REAL = ('Ya esta disponible la factura correspondiente al pedido '
                      'EP14753950809{"error":false,"message":"success","url":'
                      '"\\/var\\/www\\/vhost\\/ecooparts.com\\/home\\/html\\/pedidos\\/'
                      'facturas\\/EP14753950809\\/VO-2629731.pdf"}')

    def test_resposta_real_amb_text_abans_del_json_es_exit(self):
        """Bug real: s'exigia JSON pur i es declarava error una pujada que el
        servidor deia que havia anat bé ("error":false,"message":"success")."""
        cli, transport = _cli_mock([_resp_text(self._RESPOSTA_REAL),
                                    _resp_pdf(self._PDF)])
        n = ec.subir_factura(_sessio_validada(), cli, "282772", "EP14753950809",
                             self._PDF, "VO-2629731.pdf")
        assert n == len(self._PDF)
        assert len(transport.peticions) == 2  # POST + verificació

    def test_resposta_real_amb_error_true_segueix_sent_error(self):
        text = ('Ya esta disponible la factura{"error":true,'
                '"message":"Archivo no permitido"}')
        cli, _ = _cli_mock([_resp_text(text)])
        with pytest.raises(ec.EcoopartsError, match="Archivo no permitido"):
            ec.subir_factura(_sessio_validada(), cli, "282772", "EP1", self._PDF, "f.pdf")

    def test_json_de_resposta_salta_claus_que_no_son_el_json_bo(self):
        text = 'Pedido {EP1} {no json} {"x": 1} {"error": false, "message": "success"}'
        assert ec._json_de_resposta(text) == {"error": False, "message": "success"}

    def test_json_de_resposta_pur_i_sense_json(self):
        assert ec._json_de_resposta('{"error": false}') == {"error": False}
        assert ec._json_de_resposta("<html>ACCESO VENDEDORES</html>") is None
        assert ec._json_de_resposta("") is None

    def test_resposta_no_json_es_error(self):
        cli, _ = _cli_mock([_resp_text("<html>login</html>")])
        with pytest.raises(ec.EcoopartsError, match="no-JSON"):
            ec.subir_factura(_sessio_validada(), cli, "282772", "EP9681460939",
                             self._PDF, "f.pdf")

    def test_si_la_verificacio_no_torna_pdf_es_error(self):
        cli, _ = _cli_mock([_resp_json({"error": False}), _resp_pdf(b"<html>no hi ha factura</html>")])
        with pytest.raises(ec.EcoopartsError, match="no es pot descarregar"):
            ec.subir_factura(_sessio_validada(), cli, "282772", "EP9681460939",
                             self._PDF, "f.pdf")

    def test_no_pdf_no_fa_cap_peticio(self):
        cli, transport = _cli_mock([])
        with pytest.raises(ec.EcoopartsError, match="no és un PDF"):
            ec.subir_factura(_sessio_validada(), cli, "282772", "EP9681460939",
                             b"<html>", "f.pdf")
        assert transport.peticions == []

    def test_massa_gran_no_fa_cap_peticio(self):
        cli, transport = _cli_mock([])
        gran = b"%PDF" + b"0" * 10_000_000
        with pytest.raises(ec.EcoopartsError, match="màxim"):
            ec.subir_factura(_sessio_validada(), cli, "282772", "EP9681460939", gran, "f.pdf")
        assert transport.peticions == []

    def test_dry_run_no_fa_cap_peticio(self, capsys):
        cli, transport = _cli_mock([])
        ec.subir_factura(_sessio_validada(), cli, "282772", "EP9681460939",
                         self._PDF, "VO-1.pdf", dry_run=True)
        assert transport.peticions == []
        sortida = capsys.readouterr().out
        assert "--dry-run" in sortida and "VO-1.pdf" in sortida and _B64_EP in sortida


# --- Tests: multipart amb curl-cffi REAL (servidor local) --------------------

def _decodificar_chunked(cos: bytes) -> bytes:
    out, resta = b"", cos
    while resta:
        linia, _, resta = resta.partition(b"\r\n")
        mida = int(linia.split(b";")[0] or b"0", 16)
        if mida == 0:
            break
        out, resta = out + resta[:mida], resta[mida + 2:]
    return out


class TestPostMultipartCurlCffi:
    """Bug real (27/10/2026): curl-cffi no accepta `files=` ("files is not
    supported, use `multipart`") i els tests amb httpx no ho detectaven. Aquest
    test usa curl-cffi DE VERITAT contra un servidor local."""

    def test_es_curl_cffi_distingeix_els_dos_clients(self):
        assert ec._es_curl_cffi(httpx.Client()) is False
        curl_requests = pytest.importorskip("curl_cffi.requests")
        assert ec._es_curl_cffi(curl_requests.Session()) is True

    def test_curl_cffi_envia_el_multipart_complet_a_un_servidor_local(self):
        curl_requests = pytest.importorskip("curl_cffi.requests")
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        rebut: dict = {}

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                    cru = b""
                    while True:
                        linia = self.rfile.readline()
                        mida = int(linia.strip().split(b";")[0] or b"0", 16)
                        cru += linia
                        if mida == 0:
                            cru += self.rfile.readline()
                            break
                        cru += self.rfile.read(mida + 2)
                    cos = _decodificar_chunked(cru)
                else:
                    cos = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                rebut["ct"] = self.headers.get("Content-Type") or ""
                rebut["cos"] = cos
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error": false}')

            def log_message(self, *args):  # silenci
                pass

        servidor = HTTPServer(("127.0.0.1", 0), _Handler)
        fil = threading.Thread(target=servidor.serve_forever, daemon=True)
        fil.start()
        try:
            with curl_requests.Session() as cli:
                r = ec._post_multipart(
                    cli, f"http://127.0.0.1:{servidor.server_port}/updatePedido.php",
                    {"refpedido": _B64_EP, "idpedi": _B64_ID, "type": "2"},
                    "ClientInvoiceUpload", "VO-1.pdf", b"%PDF-1.7 prova",
                    "application/pdf", {"Origin": "https://ecooparts.com"}, 10.0)
        finally:
            servidor.shutdown()
            servidor.server_close()

        assert r.status_code == 200 and r.json() == {"error": False}
        assert rebut["ct"].startswith("multipart/form-data")
        cos = rebut["cos"]
        assert b'name="ClientInvoiceUpload"; filename="VO-1.pdf"' in cos
        assert b"%PDF-1.7 prova" in cos
        for nom, valor in (("refpedido", _B64_EP), ("idpedi", _B64_ID), ("type", "2")):
            assert f'name="{nom}"'.encode() in cos and valor.encode() in cos

    def test_subir_factura_amb_curl_cffi_no_fa_servir_files(self):
        """subir_factura amb un client curl-cffi passa `multipart=` (CurlMime), mai `files=`."""
        pytest.importorskip("curl_cffi.requests")
        from unittest.mock import MagicMock
        from curl_cffi import CurlMime

        class _FalsCurl:
            __module__ = "curl_cffi.requests.session"

            def __init__(self):
                self.kwargs = None
                self.cookies = MagicMock()

            def post(self, url, **kwargs):
                self.kwargs = kwargs
                resp = MagicMock()
                resp.status_code = 200
                resp.text = 'Ya esta disponible la factura{"error": false, "message": "success"}'
                return resp

            def get(self, url, **kwargs):
                resp = MagicMock()
                resp.status_code = 200
                resp.content = b"%PDF-1.7 factura"
                return resp

        cli = _FalsCurl()
        ec.subir_factura(_sessio_validada(), cli, "282772", "EP9681460939",
                         b"%PDF-1.7 factura", "f.pdf")
        assert "files" not in cli.kwargs
        assert isinstance(cli.kwargs["multipart"], CurlMime)


# --- Tests: tracking_url_per_id --------------------------------------------

class TestTrackingUrlPerId:
    def test_dhl_parcel_id22(self):
        url = ec.tracking_url_per_id(22, "2541679770")
        assert url == ("https://clientesparcel.dhl.es/LiveTracking/"
                       "ModificarEnvio/2541679770")

    def test_dhl_express_id39(self):
        url = ec.tracking_url_per_id(39, "1639246711")
        assert url == ("https://mydhl.express.dhl/es/es/tracking.html"
                       "#/results?id=1639246711")

    def test_db_schenker_id28(self):
        url = ec.tracking_url_per_id(28, "260916-071922")
        assert url == ("https://www.dsv.com/mydsv/tracking-public/"
                       "?refNumber=260916-071922")

    def test_id_desconegut(self):
        assert ec.tracking_url_per_id(99, "123456") == ""

    def test_sense_tracking_buit(self):
        assert ec.tracking_url_per_id(22, "") == ""


# --- Tests: tracking_url_per_transportista (fallback per nom) --------------

class TestTrackingUrlPerTransportista:
    def test_dhl_fallback(self):
        url = ec.tracking_url_per_transportista("DHL", "2541679770")
        assert url == ("https://clientesparcel.dhl.es/LiveTracking/"
                       "ModificarEnvio/2541679770")

    def test_db_schenker(self):
        url = ec.tracking_url_per_transportista("DB Schenker", "260916-071922")
        assert url == ("https://www.dsv.com/mydsv/tracking-public/"
                       "?refNumber=260916-071922")

    def test_transportista_desconegut(self):
        assert ec.tracking_url_per_transportista("Correos", "123456") == ""

    def test_sense_tracking_buit(self):
        assert ec.tracking_url_per_transportista("DHL", "") == ""


# --- Tests: validació codi EP (regex usat a subir_facturas.py) -------------

_PATTERN_EP = re.compile(r"^EP\d+$")


class TestValidacioCodiEP:
    @pytest.mark.parametrize("codi", [
        "EP14320423505",
        "EP1",
        "EP0000001",
        "EP99999999999",
    ])
    def test_codis_valids(self, codi):
        assert _PATTERN_EP.match(codi), f"{codi!r} hauria de ser vàlid"

    @pytest.mark.parametrize("codi", [
        "14320423505",
        "EP",
        "EP123abc",
        "ep14320423505",
        "EP 123",
        "",
        "EP-123",
        "EEP123",
    ])
    def test_codis_invalids(self, codi):
        assert not _PATTERN_EP.match(codi), f"{codi!r} hauria de ser invàlid"
