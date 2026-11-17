"""Reembolso «Pieza faltante» (opisto/reembolso.py). XML sintético, sin red.

El caso real (captura 17/11/2026) se comprobó fuera del repo: con las lecturas
capturadas, AddCommande, AddReglement y los AlterCommande salen idénticos a lo
que mandó Opisto Connect. Aquí se fijan las reglas y el orden de las llamadas.
"""
from __future__ import annotations

import pytest

import recomotor_conectors.marketplaces.opisto.client as oc
import recomotor_conectors.marketplaces.opisto.reembolso as rb

NS = 'xmlns="http://schemas.datacontract.org/2004/07/Opisto.Shared.Models.Specific"'
NSM = 'xmlns="http://schemas.datacontract.org/2004/07/Opisto.Shared.Models"'
Z = ('xmlns:i="http://www.w3.org/2001/XMLSchema-instance" '
     'xmlns:z="http://schemas.microsoft.com/2003/10/Serialization/"')
SER = 'xmlns="http://schemas.microsoft.com/2003/10/Serialization/"'


def _piece(id_="555", ht="273.6", red="27.36", port="207.93") -> str:
    return (f'<Piece z:Id="20"><Id {NSM}>{id_}</Id><Casse z:Ref="5" i:nil="true"/>'
            f'<FraisDePort>{port}</FraisDePort><MontantReductionTTC>{red}</MontantReductionTTC>'
            f'<PieceCommandeId>777</PieceCommandeId><PrixHT>{ht}</PrixHT>'
            '<Remboursable>true</Remboursable></Piece>')


def _commande(*, piezas=None, pagado="454.17", statut="CommandeTraitee",
              livraison="Canceled", id_="1000") -> str:
    piezas = [_piece()] if piezas is None else piezas
    pads = "".join('<Piece i:nil="true"/>' for _ in range(4 - len(piezas)))
    return (
        f'<Commande {NS} {Z}><Id {NSM}>{id_}</Id><ALivrer>true</ALivrer>'
        '<Casse z:Id="5"><ClientId>1</ClientId></Casse>'
        '<Client z:Id="6"><Nom>CLIENTE</Nom></Client><ClientIsPro>true</ClientIsPro>'
        '<CommandeInternet>true</CommandeInternet>'
        '<FacturationAddress z:Id="7"><Town>X</Town></FacturationAddress>'
        '<FrameGroupCasseId>41</FrameGroupCasseId>'
        '<LivraisonAddress z:Id="8"><Town>X</Town></LivraisonAddress>'
        f'<LstPiece z:Id="9"><items z:Id="10"><_items z:Id="11" z:Size="4">{"".join(piezas)}{pads}'
        f'</_items><_size>{len(piezas)}</_size><_version>1</_version></items></LstPiece>'
        '<NotesExpedition>Nota</NotesExpedition><Provenance>OpistoProWebSite</Provenance>'
        '<Reglements z:Id="12"><items z:Id="13"><_items z:Id="14" z:Size="4">'
        f'<CommandeReglement z:Id="15"><Id {NSM}>4242</Id>'
        '<CommandeReglementState>AutomaticDebitWait</CommandeReglementState>'
        f'<Paye>{pagado}</Paye><TypeReglement>NonRegle</TypeReglement></CommandeReglement>'
        '<CommandeReglement i:nil="true"/><CommandeReglement i:nil="true"/>'
        '<CommandeReglement i:nil="true"/></_items><_size>1</_size><_version>1</_version>'
        '</items></Reglements>'
        f'<Statut>{statut}</Statut><StatutLivraison>{livraison}</StatutLivraison>'
        f'<TVAClient z:Ref="16" i:nil="true"/>'
        f'<Vendeur z:Id="17"><Id {NSM}>17361</Id><CasseName z:Id="16">CASSE</CasseName>'
        '<_identifiant z:Id="18">USUARIO</_identifiant></Vendeur></Commande>')


def _xml(texto: str):
    return oc.ET.fromstring(texto)


# --- Reglas (no se escribe nada si no es el caso verificado) ------------------

def test_plan_del_caso_capturado():
    plan = rb.preparar_reembolso(_xml(_commande()), 6245)
    assert plan.importe == 454.17 and plan.pieza_id == "555"
    assert plan.reglement_pendiente_id == "4242" and plan.banque_id == 108
    abono = plan.pieza_abono
    assert oc._texto(oc._hijo(abono, "PrixHT")) == "-246.24"
    assert oc._texto(oc._hijo(abono, "FraisDePort")) == "-207.93"
    assert oc._texto(oc._hijo(abono, "IdOldPieceBeforAv")) == "555"
    for quitado in ("MontantReductionTTC", "PieceCommandeId", "Remboursable"):
        assert oc._hijo(abono, quitado) is None
    # Todo copiado sin referencias a otro documento:
    assert not [e for e in plan.original.iter() if e.get(rb._ZREF)]


@pytest.mark.parametrize("kw, motivo", [
    ({"pagado": "549.55"}, "IVA"),
    ({"piezas": [_piece("1"), _piece("2")]}, "2 piezas"),
    ({"livraison": "ToPrepare"}, "no está cancelado"),
    ({"statut": "Commande"}, "factura"),
])
def test_no_soportado_no_escribe(kw, motivo):
    with pytest.raises(rb.ReembolsoNoSoportadoError, match=motivo):
        rb.preparar_reembolso(_xml(_commande(**kw)), 6245)


def test_sucursal_sin_banco_conocido():
    with pytest.raises(rb.ReembolsoNoSoportadoError, match="banco"):
        rb.preparar_reembolso(_xml(_commande()), 1)


def test_abono_vacio_como_opisto_connect():
    plan = rb.preparar_reembolso(_xml(_commande()), 6245)
    hijos = rb.commande_abono_vacio(plan, frais_contre_remb="17", taux_tva="21",
                                    fecha_creacion="2026-11-17T12:15:23.1075218Z")
    nombres = [oc._local(h.tag) for h in hijos]
    assert nombres == sorted(nombres)
    assert "Id" not in nombres and "Casse" not in nombres
    valores = {oc._local(h.tag): (h.text or "") for h in hijos}
    assert valores["Statut"] == "Remboursement" and valores["MotifAvoir"] == "PieceManquante"
    assert valores["MotifAvoirComment"] == "Pieza faltante" and valores["NumFactAvantAvoir"] == "1000"
    assert valores["FraisContreRemb"] == "17" and valores["TauxTvaCasse"] == "21"


def test_reglement_avoir():
    plan = rb.preparar_reembolso(_xml(_commande()), 6245)
    hijos = rb.commande_reglement(plan, commande_id=900, paye=-454.17,
                                  numero_cheque="Utilisé pour la transaction 1000",
                                  fecha="2026-11-17T12:15:51", reglement_id=31)
    v = {oc._local(h.tag): h for h in hijos}
    assert list(v)[0] == "Id" and v["Id"].text == "31"
    assert v["Paye"].text == "-454.17" and v["TypeReglement"].text == "Avoir"
    assert v["CaissierId"].text == "17361" and v["CaissierName"].text == "USUARIO"
    assert oc._texto(oc._hijo(v["Banque"], "Id")) == "108"
    assert oc._texto(oc._hijo(v["Commande"], "Id")) == "900"
    assert oc._hijo(v["Encaisseur"], "_identifiant").get(rb._ZREF) == v["CaissierName"].get(rb._ZID)


# --- Orquestación con un Opisto falso -----------------------------------------

class _OpistoFalso:
    def __init__(self, *, ya_reembolsado="0", mangopay="true", lineas_abono=1):
        self.ops: list[str] = []
        self.r = {"ya": ya_reembolsado, "mp": mangopay, "lin": lineas_abono}

    def llamar(self, cli, op, cuerpo):
        self.ops.append(op)
        texto = cuerpo.decode("utf-8")
        if op == "GetCommandesById":
            if ">900<" in texto:
                piezas = [_piece()] * self.r["lin"]
                return _commande(id_="900", piezas=piezas, statut="Remboursement", livraison="")
            return _commande()
        respuestas = {
            "GetRefundInformations": (f'<RefundInformations {NS} {Z}><AlreadyRefunded>{self.r["ya"]}'
                                      '</AlreadyRefunded><RefundedParts><_items z:Size="0"/>'
                                      '</RefundedParts></RefundInformations>'),
            "GetSoldeVADMonth": (f'<MangopaySoldeDto {NS}><BalanceAmount>1000</BalanceAmount>'
                                 '<IsScaRequired>false</IsScaRequired></MangopaySoldeDto>'),
            "CanMangoPayDebitRemboursementClient": f"<boolean {SER}>true</boolean>",
            "GetCasseForLoggedUser": (f'<Casse {NS}><FraisContreRemboursement>17'
                                      '</FraisContreRemboursement><TauxTvaOccasion>21'
                                      '</TauxTvaOccasion></Casse>'),
            "AddCommande": (f'<Commande {NS} {Z}><Id {NSM}>900</Id>'
                            '<DateCreation>2026-11-17T12:15:23.107</DateCreation></Commande>'),
            "MangoPayDebitRemboursementClient": f"<boolean {SER}>{self.r['mp']}</boolean>",
            "AddReglement": f"<int {SER}>31</int>",
            "RemoveReglement": f"<boolean {SER}>true</boolean>",
            "ReleaseCommande": f"<boolean {SER}>true</boolean>",
        }
        return respuestas.get(op, f"<int {SER}>1</int>")


_ESCRITURAS = ["AddCommande", "MangoPayDebitRemboursementClient", "AddLineAuditTrail",
               "AlterCommande", "AddReglement", "RemoveReglement", "AddReglement",
               "AnalyseStatistiquesVenteAccess", "AlterCommande", "AlterCommande", "AlterCommande"]


def _escrituras(ops):
    return [o for o in ops if not o.startswith(("Get", "Can", "Release"))]


def test_reembolso_completo_en_el_orden_de_opisto_connect():
    op = _OpistoFalso()
    r = rb.reembolsar_pieza_faltante(op, None, 1000, 6245)
    assert r["abono"] == 900 and r["importe"] == 454.17
    assert _escrituras(op.ops) == _ESCRITURAS
    assert op.ops.index("MangoPayDebitRemboursementClient") > op.ops.index("CanMangoPayDebitRemboursementClient")


def test_ya_reembolsado_no_escribe_nada():
    op = _OpistoFalso(ya_reembolsado="454.17")
    with pytest.raises(rb.ReembolsoNoSoportadoError, match="ya tiene un reembolso"):
        rb.reembolsar_pieza_faltante(op, None, 1000, 6245)
    assert _escrituras(op.ops) == []


def test_mangopay_rechaza_queda_solo_el_abono():
    op = _OpistoFalso(mangopay="false")
    with pytest.raises(rb.ReembolsoIncompletoError) as e:
        rb.reembolsar_pieza_faltante(op, None, 1000, 6245)
    assert e.value.hecho == ["Abono 900 creado"]
    assert _escrituras(op.ops) == ["AddCommande", "MangoPayDebitRemboursementClient"]


def test_abono_sin_linea_se_para_y_lo_dice():
    op = _OpistoFalso(lineas_abono=0)
    with pytest.raises(rb.ReembolsoIncompletoError, match="línea") as e:
        rb.reembolsar_pieza_faltante(op, None, 1000, 6245)
    assert "Reembolso MangoPay 454.17 €" in e.value.hecho
    assert "AddReglement" not in op.ops


def test_importe_cobrado_para_la_confirmacion():
    assert rb.importe_cobrado(_xml(_commande(pagado="99.90"))) == 99.90


def test_error_tras_crear_el_abono_nunca_dice_no_hecho(monkeypatch):
    op = _OpistoFalso()
    original = op.llamar

    def abono_sin_id(cli, oper, cuerpo):
        if oper == "AddCommande":
            op.ops.append(oper)
            return f'<Commande {NS} {Z}><Id {NSM}>no-es-un-numero</Id></Commande>'
        return original(cli, oper, cuerpo)

    op.llamar = abono_sin_id
    with pytest.raises(rb.ReembolsoIncompletoError):
        rb.reembolsar_pieza_faltante(op, None, 1000, 6245)
    assert "MangoPayDebitRemboursementClient" not in op.ops
