"""Credencials: variables d'entorn CRED_<NOM>__<CAMP> abans que el fitxer d'APPDATA."""

import json
import os

import pytest

from recomotor_conectors import credencials as c


@pytest.fixture(autouse=True)
def _sense_cred_entorn(monkeypatch):
    for clave in list(os.environ):
        if clave.upper().startswith(c.PREFIX_ENTORN):
            monkeypatch.delenv(clave, raising=False)


def _fitxer(nom, datos):
    (c.appdata_dir() / nom).write_text(json.dumps(datos), encoding="utf-8")


def test_prefix():
    assert c.prefijo_entorno("cred_ebay.json") == "CRED_EBAY__"
    assert c.prefijo_entorno("cred_ovoko_web.json") == "CRED_OVOKO_WEB__"
    assert c.prefijo_entorno("cred_gmail_token.json") == "CRED_GMAIL_TOKEN__"


def test_sense_entorn_llegeix_el_fitxer():
    _fitxer("cred_ebay.json", {"app_id": "fitxer"})
    assert c.leer_cred("cred_ebay.json") == {"app_id": "fitxer"}


def test_entorn_mana_i_no_es_barreja(monkeypatch):
    _fitxer("cred_ebay.json", {"app_id": "fitxer", "cert_id": "fitxer"})
    monkeypatch.setenv("CRED_EBAY__APP_ID", "entorn")
    monkeypatch.setenv("CRED_EBAY__REFRESH_TOKEN", " amb-espais ")
    assert c.leer_cred("cred_ebay.json") == {"app_id": "entorn", "refresh_token": "amb-espais"}


def test_variables_buides_no_compten(monkeypatch):
    _fitxer("cred_ebay.json", {"app_id": "fitxer"})
    monkeypatch.setenv("CRED_EBAY__APP_ID", "")
    assert c.leer_cred("cred_ebay.json") == {"app_id": "fitxer"}


def test_no_confon_noms_amb_prefix_comu(monkeypatch):
    monkeypatch.setenv("CRED_OVOKO_WEB__EMAIL", "web@example.test")
    assert c.leer_cred("cred_ovoko.json") == {}
    assert c.leer_cred("cred_ovoko_web.json") == {"email": "web@example.test"}


def test_nivells(monkeypatch):
    monkeypatch.setenv("CRED_GMAIL_CLIENTE__INSTALLED__CLIENT_ID", "id")
    monkeypatch.setenv("CRED_GMAIL_CLIENTE__INSTALLED__CLIENT_SECRET", "secret")
    assert c.leer_cred("cred_gmail_cliente.json") == {"installed": {"client_id": "id", "client_secret": "secret"}}


def test_lineas_entorno_fan_el_cami_invers(monkeypatch):
    datos = {"installed": {"client_id": "id", "client_secret": "s", "redirect_uris": ["http://localhost"]},
             "buit": "", "res": None}
    linies = c.lineas_entorno("cred_gmail_cliente.json", datos)
    assert linies == ["CRED_GMAIL_CLIENTE__INSTALLED__CLIENT_ID=id", "CRED_GMAIL_CLIENTE__INSTALLED__CLIENT_SECRET=s"]
    for linia in linies:
        clau, valor = linia.split("=", 1)
        monkeypatch.setenv(clau, valor)
    assert c.leer_cred("cred_gmail_cliente.json") == {"installed": {"client_id": "id", "client_secret": "s"}}


def test_main(capsys):
    _fitxer("cred_respondio.json", {"token": "t", "space_id": 123})
    assert c.main(["respondio", "noexisteix"]) == 0
    sortida = capsys.readouterr()
    assert "CRED_RESPONDIO__TOKEN=t" in sortida.out and "CRED_RESPONDIO__SPACE_ID=123" in sortida.out
    assert "cred_noexisteix.json" in sortida.err


def test_connectors_llegeixen_de_l_entorn(monkeypatch):
    from recomotor_conectors.chats import respondio
    from recomotor_conectors.correo import gmail
    from recomotor_conectors.marketplaces.ebay import client as ebay
    from recomotor_conectors.marketplaces.ecooparts import client as ecooparts
    from recomotor_conectors.marketplaces.opisto import client as opisto

    for clau, valor in {
        "CRED_EBAY__APP_ID": "a", "CRED_EBAY__CERT_ID": "b", "CRED_EBAY__REFRESH_TOKEN": "c",
        "CRED_RESPONDIO__TOKEN": "t", "CRED_RESPONDIO__SPACE_ID": "9",
        "CRED_ECOOPARTS__USERNAME": "u", "CRED_ECOOPARTS__PASSWORD": "p",
        "CRED_OPISTO__LOGIN": "l", "CRED_OPISTO__PASSWORD": "p",
        "CRED_GMAIL_CLIENTE__CLIENT_ID": "id", "CRED_GMAIL_CLIENTE__CLIENT_SECRET": "s",
        "CRED_GMAIL_TOKEN__REFRESH_TOKEN": "r",
    }.items():
        monkeypatch.setenv(clau, valor)
    assert ebay.cargar_credenciales() == ("a", "b", "c")
    assert respondio.cargar_credenciales() == ("t", "9")
    assert ecooparts.cargar_credenciales() == ("u", "p", "")
    assert opisto.cargar_credenciales() == ("l", "p", "6245")
    assert gmail.cargar_cliente() == gmail.ClienteOAuth("id", "s")
    assert gmail.autorizado() and gmail.SesionGmail().refresh_token == "r"


def test_error_diu_on_es_busquen_sense_valors():
    from recomotor_conectors.marketplaces.opisto import client as opisto
    with pytest.raises(opisto.SinCredencialesOpistoError, match="CRED_OPISTO__"):
        opisto.cargar_credenciales()
