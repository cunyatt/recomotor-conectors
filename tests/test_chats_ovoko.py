"""Chats de Ovoko (SendBird), sin red: la cadena login → chat/init → session_key
y las formas de SendBird, con datos inventados."""

import json
from datetime import datetime, timezone

import httpx
import pytest

from recomotor_conectors.chats import ovoko as ov
from recomotor_conectors.chats.modelo import ENTRANTE, IMAGEN, SALIENTE

AHORA_MS = int(datetime.now(timezone.utc).timestamp() * 1000)


@pytest.fixture(autouse=True)
def _sin_curl_cffi(monkeypatch):
    """Sin red de verdad: los archivos van como ``files=`` de httpx (sin CurlMime)."""
    import sys
    monkeypatch.setitem(sys.modules, "curl_cffi", None)


class _ClientePrueba:
    """httpx con los parámetros de curl-cffi que usa el conector (allow_redirects).
    Desde que el conector crea su propio cliente (curl-cffi), hay que dárselo con
    ``crear_cliente``: si no, las pruebas salían a SendBird de verdad."""

    def __init__(self, transporte) -> None:
        self._cli = httpx.Client(transport=transporte)

    def _arreglar(self, kwargs: dict) -> dict:
        if "allow_redirects" in kwargs:
            kwargs["follow_redirects"] = kwargs.pop("allow_redirects")
        return kwargs

    def get(self, url, **kwargs):
        return self._cli.get(url, **self._arreglar(kwargs))

    def post(self, url, **kwargs):
        return self._cli.post(url, **self._arreglar(kwargs))

    def request(self, metodo, url, **kwargs):
        return self._cli.request(metodo, url, **self._arreglar(kwargs))
HORA = 3600 * 1000

CANALES = {"channels": [
    {"channel_url": "sendbird_group_channel_1_a", "name": "Soporte filtro aceite Peugeot 308",
     "custom_type": "PART", "unread_message_count": 1, "created_at": AHORA_MS - 5 * HORA,
     "members": [{"user_id": ov.USUARIO, "nickname": "Recomotor"},
                 {"user_id": "MARKETPLACE-9", "nickname": "Israel"}],
     "last_message": {"type": "MESG", "message": "Hola, ¿sirve para 308?",
                      "created_at": AHORA_MS - HORA, "user": {"user_id": "MARKETPLACE-9"}}},
    {"channel_url": "sendbird_group_channel_1_b", "name": "Faro", "custom_type": "PART",
     "members": [{"user_id": "MARKETPLACE-8", "nickname": "Ana"}],
     "last_message": {"type": "MESG", "message": "Sí", "created_at": AHORA_MS - 2 * HORA,
                      "user": {"user_id": ov.USUARIO}}},
    {"channel_url": "sendbird_group_channel_1_c", "name": "Viejo", "custom_type": "PART",
     "members": [], "last_message": {"type": "MESG", "message": "ok",
                                     "created_at": AHORA_MS - 40 * 24 * HORA,
                                     "user": {"user_id": ov.USUARIO}}},
]}
MENSAJES = {"messages": [
    {"message_id": 1, "type": "ADMM", "message": "Mantenga sus conversaciones en Ovoko",
     "created_at": AHORA_MS - 3 * HORA},
    {"message_id": 2, "type": "MESG", "message": "Hola, ¿sirve para 308?",
     "created_at": AHORA_MS - 2 * HORA, "user": {"user_id": "MARKETPLACE-9", "nickname": "Israel"}},
    {"message_id": 3, "type": "FILE", "created_at": AHORA_MS - HORA,
     "user": {"user_id": ov.USUARIO, "nickname": "Recomotor"},
     "file": {"url": "https://file.sendbird.com/x.jpg", "name": "foto.jpg", "type": "image/jpeg"}},
]}


def _conector(tmp_path, llamadas, *, sb_caduca=False, jwt_caducado=False):
    estado = {"sb_caduca": sb_caduca, "jwt_caducado": jwt_caducado}

    def manejar(req: httpx.Request):
        llamadas.append((req.method, req.url.path, req))
        if req.url.path == "/api/auth":
            assert json.loads(req.content) == {"username": "info@x.com", "password": "pw"}
            return httpx.Response(200, json={"token": "JWT2", "refresh_token": "R2"})
        if req.url.path == "/v2/api/chat/init":
            if estado["jwt_caducado"]:
                estado["jwt_caducado"] = False
                return httpx.Response(302, headers={"Location": "/v2/login"})
            return httpx.Response(200, json={"token": "SBTOKEN40"})
        if req.url.path.endswith("/session_key"):
            assert req.headers["Access-token"] == "SBTOKEN40"
            return httpx.Response(200, json={"key": "SKEY", "expires_at": 1, "services": ["chat"]})
        assert req.headers["App-Id"] == ov.APP_ID
        if estado["sb_caduca"]:
            estado["sb_caduca"] = False
            return httpx.Response(401, json={"error": True, "code": 400302})
        assert req.headers["Session-key"] == "SKEY"
        if req.url.path.endswith("/my_group_channels"):
            return httpx.Response(200, json=CANALES)
        if req.method == "GET" and req.url.path.endswith("/messages"):
            return httpx.Response(200, json=MENSAJES)
        if req.method == "POST" and req.url.path.endswith("/messages"):
            return httpx.Response(200, json={"message_id": 9,
                                             "file": {"url": "https://file.sendbird.com/y.jpg"}})
        return httpx.Response(404)

    sesion = tmp_path / "ses.json"
    sesion.write_text(json.dumps({"jwt": "JWT1", "refresh": "R1",
                                  "sb_key": "VIEJA" if sb_caduca else "SKEY"}))
    cli = _ClientePrueba(httpx.MockTransport(manejar))
    con = ov.ConectorOvoko(("info@x.com", "pw"), sesion, crear_cliente=lambda: cli)
    return con, cli, sesion


def test_lista_y_renueva_la_clave_caducada(tmp_path):
    llamadas = []
    con, cli, sesion = _conector(tmp_path, llamadas, sb_caduca=True)
    convs = con.conversaciones(cli, None)
    assert [c.id_externo for c in convs] == ["sendbird_group_channel_1_a",
                                             "sendbird_group_channel_1_b"]   # la vieja fuera
    pend, resp = convs
    assert pend.pendiente and pend.cliente == "Israel" and pend.referencia.startswith("Soporte")
    assert not resp.pendiente and resp.ultima_direccion == SALIENTE
    rutas = [p for _m, p, _r in llamadas]
    assert rutas[1] == "/v2/api/chat/init" and rutas[2].endswith("/session_key")
    init = llamadas[1][2]
    assert "jwt_token=JWT1" in init.headers["cookie"]
    assert init.headers["Authorization"] == "Bearer JWT1"
    assert json.loads(sesion.read_text())["sb_key"] == "SKEY"            # se recuerda


def test_jwt_caducado_vuelve_a_entrar(tmp_path):
    llamadas = []
    con, cli, sesion = _conector(tmp_path, llamadas, sb_caduca=True, jwt_caducado=True)
    con.conversaciones(cli, None)
    assert "/api/auth" in [p for _m, p, _r in llamadas]
    assert json.loads(sesion.read_text())["jwt"] == "JWT2"


def test_hilo_sin_avisos_del_sistema_y_con_archivos(tmp_path):
    con, cli, _s = _conector(tmp_path, [])
    msgs = con.mensajes(cli, con._conv(CANALES["channels"][0]))
    assert [m.id_externo for m in msgs] == ["2", "3"]
    assert msgs[0].direccion == ENTRANTE and msgs[0].autor == "Israel"
    assert msgs[1].direccion == SALIENTE and msgs[1].adjuntos[0].tipo == IMAGEN


def test_responder_texto_y_archivo(tmp_path):
    llamadas = []
    con, cli, _s = _conector(tmp_path, llamadas)
    foto = tmp_path / "foto.jpg"
    foto.write_bytes(b"jpeg")
    enviado = con.responder(cli, con._conv(CANALES["channels"][0]), "Sí, sirve", [str(foto)])
    posts = [r for m, p, r in llamadas if m == "POST" and p.endswith("/messages")]
    assert json.loads(posts[0].content) == {"message_type": "MESG", "user_id": ov.USUARIO,
                                            "message": "Sí, sirve"}
    assert b'name="file"; filename="foto.jpg"' in posts[1].content
    assert b'name="message_type"' in posts[1].content and b"FILE" in posts[1].content
    assert enviado.adjuntos[0].url == "https://file.sendbird.com/y.jpg"


def test_validaciones_y_credenciales(tmp_path, monkeypatch):
    con, cli, _s = _conector(tmp_path, [])
    conv = con._conv(CANALES["channels"][0])
    with pytest.raises(ValueError):
        con.responder(cli, conv, "  ")
    exe = tmp_path / "a.exe"
    exe.write_bytes(b"x")
    with pytest.raises(ValueError, match="solo imágenes y PDF"):
        con.responder(cli, conv, "hola", [str(exe)])
    from recomotor_conectors.chats.errores import SinCredencialesChatError
    monkeypatch.setattr(ov, "appdata_dir", lambda: tmp_path)
    with pytest.raises(SinCredencialesChatError):
        ov.ConectorOvoko()


def test_token_tambien_del_turbo_stream_de_la_web():
    flujo = httpx.Response(200, json=[{"_1": 2}, "api_chat_init", {"_3": 4}, "data", {"_5": 6},
                                      "token", "16b7abc"])
    assert ov._token_de(flujo) == "16b7abc"
    assert ov._token_de(httpx.Response(200, json={"token": "T"})) == "T"
    assert ov._token_de(httpx.Response(200, text="<html>login</html>")) is None


def test_ofertas_se_leen_en_lugar_de_view_offer_on_desktop():
    oferta = {"custom_type": "PRICE_NEGOTIATION_STARTED", "message": "View offer on desktop.",
              "data": json.dumps({"offer_price": {"amount": "8.30", "currency": "EUR"},
                                  "is_price_with_vat": True, "is_counter": False,
                                  "message_initiated_by": "buyer"})}
    assert ov.es_oferta(oferta) and not ov.es_oferta({"custom_type": ""})
    assert ov.texto_oferta(oferta, "11.8400") == (
        "💶 El comprador envió una oferta: 8,30 € IVA incl. (anuncio: 11,84 €).")
    contra = {**oferta, "data": json.dumps({"offer_price": {"amount": "1250"},
                                            "is_counter": True,
                                            "message_initiated_by": "seller"})}
    assert ov.texto_oferta(contra).startswith("💶 Has enviado una oferta: 1.250,00 €.")
    aceptada = {**oferta, "custom_type": "PRICE_NEGOTIATION_ACCEPTED"}
    assert ov.texto_oferta(aceptada) == "✅ Oferta aceptada: 8,30 € IVA incl."
