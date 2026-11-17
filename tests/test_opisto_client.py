"""Tests unitaris per a opisto/client.py — release_commande /
liberar_commande_silencioso.

Usa mocks simples (httpx.MockTransport) — cap test crida endpoints reals,
cap credencial real.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import recomotor_conectors.marketplaces.opisto.client as oc


class _MockTransport(httpx.BaseTransport):
    def __init__(self, respostes: list[httpx.Response]) -> None:
        self._cua = list(respostes)
        self.peticions: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.peticions.append(request)
        if not self._cua:
            raise RuntimeError(f"Cap resposta mock per a {request.method} {request.url}")
        return self._cua.pop(0)


def _resp_xml(body: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status_code=status,
                          headers=[("content-type", "application/octet-stream")],
                          content=body.encode("utf-8"))


def _cli_mock(respostes: list[httpx.Response]) -> tuple[httpx.Client, _MockTransport]:
    transport = _MockTransport(respostes)
    return httpx.Client(transport=transport), transport


def _sesion_amb_token_cachat() -> oc.SesionOpisto:
    """Sessió amb token ja "cachejat" — evita login real i fitxers reals."""
    with patch.object(oc, "cargar_credenciales", return_value=("user", "pass", "6245")):
        sesion = oc.SesionOpisto()
    return sesion


_BOOLEAN_TRUE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<boolean xmlns="http://schemas.microsoft.com/2003/10/Serialization/" '
    'z:Type="System.Boolean" '
    'xmlns:z="http://schemas.microsoft.com/2003/10/Serialization/">true</boolean>'
)
_BOOLEAN_FALSE = _BOOLEAN_TRUE.replace(">true<", ">false<")


def test_release_commande_parseja_true():
    cli, transport = _cli_mock([_resp_xml(_BOOLEAN_TRUE)])
    sesion = _sesion_amb_token_cachat()
    with patch.object(oc, "_cargar_sesion", return_value="faketoken"), \
         patch.object(oc, "_guardar_sesion"):
        resultat = oc.release_commande(sesion, cli, 32050959)
    assert resultat is True
    req = transport.peticions[0]
    assert req.method == "POST"
    assert req.url.path.endswith("/Operation/ReleaseCommande")
    body = req.content.decode()
    assert "<OperationName z:Id=\"4\">ReleaseCommande</OperationName>" in body
    assert 'z:Size="1"' in body
    assert ">32050959<" in body


def test_release_commande_parseja_false():
    cli, _ = _cli_mock([_resp_xml(_BOOLEAN_FALSE)])
    sesion = _sesion_amb_token_cachat()
    with patch.object(oc, "_cargar_sesion", return_value="faketoken"), \
         patch.object(oc, "_guardar_sesion"):
        resultat = oc.release_commande(sesion, cli, 32050959)
    assert resultat is False


def test_liberar_commande_silencioso_mai_llenca():
    """Encara que release_commande peti (xarxa, XML invàlid, credencials...),
    liberar_commande_silencioso mai propaga l'excepció — és neteja best-effort."""
    cli, _ = _cli_mock([httpx.Response(500, content=b"boom")])
    sesion = _sesion_amb_token_cachat()
    with patch.object(oc, "_cargar_sesion", return_value="faketoken"), \
         patch.object(oc, "_guardar_sesion"):
        oc.liberar_commande_silencioso(sesion, cli, 32050959)  # no ha de petar


def test_liberar_commande_silencioso_amb_xml_invalid_no_peta():
    cli, _ = _cli_mock([_resp_xml("no és XML vàlid")])
    sesion = _sesion_amb_token_cachat()
    with patch.object(oc, "_cargar_sesion", return_value="faketoken"), \
         patch.object(oc, "_guardar_sesion"):
        oc.liberar_commande_silencioso(sesion, cli, 32050959)  # no ha de petar


# --- Cerca de pedidos: Preparado + Enviado (29/09/2026) --------------------

def test_argumento_busqueda_preparado_sense_statut():
    xml = oc._xml_argumento_busqueda_pedidos(casse_id=6245)
    assert ">2</EtatPreparation>" in xml
    assert "<Statut xmlns" not in xml


def test_argumento_busqueda_enviado_amb_statut_3():
    xml = oc._xml_argumento_busqueda_pedidos(
        casse_id=6245, etat_preparacion=3, statut_filtro=3)
    assert ">3</EtatPreparation>" in xml
    assert "<Statut xmlns" in xml and ">3</Statut>" in xml


def _commande_light_xml(id_: str, statut: str) -> str:
    return (f'<CommandeLight><Id>{id_}</Id><ClientDenomination>Client {id_}</ClientDenomination>'
            f'<NumOrder>{id_}</NumOrder><Total>10.00</Total>'
            f'<DateCreation>2026-01-01T00:00:00</DateCreation>'
            f'<Statut>{statut}</Statut><StatutLivraison></StatutLivraison></CommandeLight>')


def _resp_pedidos(ids_statuts: list[tuple[str, str]]) -> httpx.Response:
    items = "".join(_commande_light_xml(i, s) for i, s in ids_statuts)
    return _resp_xml(f'<ArrayOfCommandeLight><Items>{items}</Items></ArrayOfCommandeLight>')


def test_listar_pedidos_pendientes_combina_preparado_i_enviado_sense_duplicar():
    cli, transport = _cli_mock([
        _resp_pedidos([("101", "Commande"), ("102", "CommandeTraitee")]),  # Preparado
        _resp_pedidos([("201", "Commande"), ("101", "Commande")]),         # Enviado (101 repetit)
    ])
    sesion = _sesion_amb_token_cachat()
    with patch.object(oc, "_cargar_sesion", return_value="faketoken"), \
         patch.object(oc, "_guardar_sesion"):
        resultat = oc.listar_pedidos_pendientes(sesion, cli, 6245)

    ids = sorted(p.id for p in resultat)
    assert ids == ["101", "201"]  # 102 fora (CommandeTraitee), 101 no duplicat

    assert len(transport.peticions) == 2
    body_preparado = transport.peticions[0].content.decode()
    body_enviado = transport.peticions[1].content.decode()
    assert ">2</EtatPreparation>" in body_preparado and "<Statut xmlns" not in body_preparado
    assert ">3</EtatPreparation>" in body_enviado and ">3</Statut>" in body_enviado


# --- API 3.12: FraisContreRemboursement ve de GetCasseForLoggedUser ----------
#
# Captura mitmproxy real 17/11/2026: el Casse de cada peça és el mínim (9
# camps) i ja no porta FraisContreRemboursement; Opisto Connect envia igualment
# FraisContreRemb (17) i el treu de GetCasseForLoggedUser.

_NS = "http://schemas.datacontract.org/2004/07/Opisto.Shared.Models.Specific"
_CASSE_LOGGED = (
    f'<Casse z:Id="1" z:Type="Opisto.Shared.Models.Specific.Casse" xmlns="{_NS}" '
    'xmlns:i="http://www.w3.org/2001/XMLSchema-instance" '
    'xmlns:z="http://schemas.microsoft.com/2003/10/Serialization/">'
    '<Fax z:Ref="4" i:nil="true"/><FraisContreRemboursement>17</FraisContreRemboursement>'
    '<HasFiscalYearConclude>true</HasFiscalYearConclude></Casse>'
)


def _commande_312(statut_livraison: str = "ToPrepare") -> "oc.ET.Element":
    """Commande sintètic amb la forma 3.12: Casse de la peça sense el camp."""
    xml = (
        f'<Commande xmlns="{_NS}" xmlns:i="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:z="http://schemas.microsoft.com/2003/10/Serialization/">'
        '<Id xmlns="http://schemas.datacontract.org/2004/07/Opisto.Shared.Models">1</Id>'
        '<Expeditions><items><_items z:Size="0"/><_size>0</_size><_version>0</_version>'
        '</items></Expeditions>'
        '<LstFichiers><items><_items z:Size="0"/><_size>0</_size><_version>0</_version>'
        '</items></LstFichiers>'
        '<LstPiece><items><_items z:Size="1"><Piece><Casse><ClientId>1</ClientId></Casse>'
        '</Piece></_items></items></LstPiece>'
        '<Statut>Commande</Statut>'
        f'<StatutLivraison>{statut_livraison}</StatutLivraison></Commande>'
    )
    return oc.ET.fromstring(xml)


def test_get_frais_contre_remboursement_llegeix_la_casse():
    cli, transport = _cli_mock([_resp_xml(_CASSE_LOGGED)])
    sesion = _sesion_amb_token_cachat()
    with patch.object(oc, "_cargar_sesion", return_value="faketoken"), \
         patch.object(oc, "_guardar_sesion"):
        assert oc.get_frais_contre_remboursement(sesion, cli) == "17"
    body = transport.peticions[0].content.decode()
    assert transport.peticions[0].url.path.endswith("/Operation/GetCasseForLoggedUser")
    assert 'z:Size="0"' in body
    assert '<OperationName z:Id="3">GetCasseForLoggedUser</OperationName>' in body


def test_preparado_312_sense_frais_a_la_peca_falla_sense_valor():
    with pytest.raises(oc.AlterCommandeInseguroError):
        oc.mutar_commande_estado_preparacion(_commande_312(), oc.ESTADO_PREPARADO)


def test_preparado_312_amb_frais_de_la_casse():
    mutat = oc.mutar_commande_estado_preparacion(
        _commande_312(), oc.ESTADO_PREPARADO, frais_contre_remb="17")
    assert oc._texto(oc._hijo(mutat, "FraisContreRemb")) == "17"
    assert oc.statut_livraison(mutat) == oc.ESTADO_PREPARADO
    assert oc._texto(oc._hijo(mutat, "MailPret")) == "true"


def test_factura_312_amb_frais_de_la_casse():
    mutat = oc.mutar_commande_para_factura(
        _commande_312(), duplicate_invoice_id="D1", frais_contre_remb="17")
    assert oc._texto(oc._hijo(mutat, "FraisContreRemb")) == "17"
    assert oc._texto(oc._hijo(mutat, "Statut")) == "CommandeTraitee"


def test_el_frais_de_la_peca_311_mana_sobre_el_de_la_casse():
    root = _commande_312()
    casse = next(e for e in root.iter() if oc._local(e.tag) == "Casse")
    oc.ET.SubElement(casse, oc._clark("FraisContreRemboursement")).text = "12"
    assert oc._valor_frais_contre_remb(root, "17") == "12"
