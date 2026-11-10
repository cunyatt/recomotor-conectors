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
