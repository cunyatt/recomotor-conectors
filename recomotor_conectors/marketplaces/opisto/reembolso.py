"""Reembolso «Pieza faltante» de un pedido Opisto ya cancelado (API 3.12).

Reproduce lo que hace Opisto Connect 3.12.0.2 al reembolsar un pedido
cancelado (captura mitmproxy real del 17/11/2026, pedido 32810178 → abono
32820346). La secuencia que persiste en el servidor:

1. Lecturas de control: GetRefundInformations (nada reembolsado aún),
   GetSoldeVADMonth (saldo y sin SCA) y CanMangoPayDebitRemboursementClient.
2. ``AddCommande``: crea el abono vacío (Statut «Remboursement»,
   MotifAvoir «PieceManquante», NumFactAvantAvoir = pedido original).
3. ``MangoPayDebitRemboursementClient``: **mueve el dinero al cliente**.
4. ``AddLineAuditTrail`` (323) por línea anulada.
5. ``AlterCommande`` del abono con sus líneas en negativo y el Remboursement.
6. ``AddReglement`` −importe en el abono, ``RemoveReglement`` del cobro
   pendiente del original, ``AddReglement`` +importe en el original.
7. ``AnalyseStatistiquesVenteAccess`` del abono.
8. ``AlterCommande`` del original (nota «Reembolso generado #A») y del abono
   (DatePaiement, nota, reglement); al final el abono pasa a «Canceled»
   (lo hace el operario a mano en Opisto Connect).

Solo se cubre el caso verificado: UNA pieza, reembolso TOTAL y que la suma
de las líneas cuadre al céntimo con lo cobrado (el pedido capturado era sin
IVA). Cualquier otra cosa → ``ReembolsoNoSoportadoError`` ANTES de escribir
nada, para hacerlo a mano en Opisto Connect.

Todo documento que se mezcla con otro (pieza, direcciones, Casse) se copia
con los ``z:Ref`` resueltos y ``z:Id`` nuevos (``_aplanar``), para que no
queden referencias a ids de otro documento.
"""
from __future__ import annotations

import copy
import itertools
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime

import httpx

from recomotor_conectors.marketplaces.opisto import client as oc

NS_SPEC = oc._NS_SPECIFIC
NS_MODELS = "http://schemas.datacontract.org/2004/07/Opisto.Shared.Models"
NS_OBJMODEL = "http://schemas.datacontract.org/2004/07/System.Collections.ObjectModel"
_ZID = f"{{{oc._NS_Z}}}Id"
_ZREF = f"{{{oc._NS_Z}}}Ref"
_ZTYPE = f"{{{oc._NS_Z}}}Type"
_ZASM = f"{{{oc._NS_Z}}}Assembly"
_ZSIZE = f"{{{oc._NS_Z}}}Size"
_NIL = f"{{{oc._NS_XSI}}}nil"

MOTIF_AVOIR = "PieceManquante"
MOTIF_AVOIR_COMENTARIO = "Pieza faltante"
ACCION_AUDIT_ANULAR_LINEA = 323
# Banco «AVOIR» de la sucursal (Opisto Connect lo tiene en caché de
# GetBanqueForCasse; en la captura, 108 para la casse 6245).
BANQUE_AVOIR_POR_CASSE = {6245: 108}
# Las colecciones vacías del abono, en el orden alfabético de DataMember.
_COLECCIONES = (("Expeditions", "CommandeExpedition"), ("FraisSupplementaires", "FraisSupplementaire"),
                ("LstFichiers", "CommandeFichier"), ("LstForfait", "Forfait"),
                ("LstPiece", "Piece"), ("LstRemboursement", "Remboursement"),
                ("LstVehicule", "VehiculeCommande"), ("Reglements", "CommandeReglement"))
_TIPO_LISTA = ("System.Collections.Generic.List`1[[Opisto.Shared.Models.Specific.{0}, "
               "SharedLibrary, Version=1.0.0.0, Culture=neutral, PublicKeyToken=null]]")

_ids = itertools.count(920000)


class ReembolsoNoSoportadoError(RuntimeError):
    """El pedido no es el caso verificado: no se ha escrito nada en Opisto."""


class ReembolsoIncompletoError(RuntimeError):
    """Falló a mitad. ``hecho`` dice qué se escribió ya (¡puede incluir el dinero!)."""

    def __init__(self, mensaje: str, hecho: list[str]):
        super().__init__(mensaje)
        self.hecho = hecho


# --- XML: utilidades ----------------------------------------------------------

def _nuevo_id() -> str:
    return str(next(_ids))


def _el(nombre: str, texto: str | None = None, ns: str = NS_SPEC, *, con_id: bool = False) -> ET.Element:
    e = ET.Element(f"{{{ns}}}{nombre}")
    if con_id:
        e.set(_ZID, _nuevo_id())
    if texto is not None:
        e.text = texto
    return e


def _indice(raiz: ET.Element) -> dict[str, ET.Element]:
    return {e.get(_ZID): e for e in raiz.iter() if e.get(_ZID)}


def _aplanar(elem: ET.Element, indice: dict[str, ET.Element]) -> ET.Element:
    """Copia profunda con cada ``z:Ref`` sustituido por una copia de su objeto
    y todos los ``z:Id`` renumerados: el resultado no depende de su documento."""
    def copiar(e: ET.Element, en_curso: frozenset[str]) -> ET.Element:
        ref = e.get(_ZREF)
        if ref is not None:
            destino = indice.get(ref)
            if destino is None or ref in en_curso:
                raise ReembolsoNoSoportadoError(f"Referencia z:Ref={ref} sin resolver en el pedido.")
            nuevo = copiar(destino, en_curso | {ref})
            nuevo.tag = e.tag
            return nuevo
        nuevo = ET.Element(e.tag, dict(e.attrib))
        if nuevo.get(_ZID) is not None:
            nuevo.set(_ZID, _nuevo_id())
        nuevo.text = e.text
        propio = {e.get(_ZID)} if e.get(_ZID) else set()
        for hijo in e:
            nuevo.append(copiar(hijo, en_curso | propio))
        return nuevo
    return copiar(elem, frozenset())


def aplanar_documento(raiz: ET.Element) -> ET.Element:
    return _aplanar(raiz, _indice(raiz))


def _quitar(raiz: ET.Element, nombre: str) -> None:
    el = oc._hijo(raiz, nombre)
    if el is not None:
        raiz.remove(el)


def _reemplazar(raiz: ET.Element, nuevo: ET.Element) -> None:
    """Pone ``nuevo`` en el sitio del hijo con su mismo nombre (o en orden alfabético)."""
    nombre = oc._local(nuevo.tag)
    for i, hijo in enumerate(raiz):
        if oc._local(hijo.tag) == nombre:
            raiz.remove(hijo)
            raiz.insert(i, nuevo)
            return
    oc._insertar_en_orden_alfabetico(raiz, nuevo)


def _poner_texto(raiz: ET.Element, nombre: str, valor: str) -> None:
    el = oc._hijo(raiz, nombre)
    if el is None:
        oc._insertar_en_orden_alfabetico(raiz, _el(nombre, valor))
        return
    for k in (_NIL, _ZREF):
        el.attrib.pop(k, None)
    el.text = valor


def _coleccion(nombre: str, tipo: str, elementos: list[ET.Element] = ()) -> ET.Element:
    """ObservableCollection como la serializa Opisto Connect (huecos de 4 con i:nil)."""
    col = _el(nombre, con_id=True)
    items = ET.SubElement(col, f"{{{NS_SPEC}}}items")
    items.set(_ZID, _nuevo_id())
    items.set(_ZTYPE, _TIPO_LISTA.format(tipo))
    items.set(_ZASM, "0")
    arr = ET.SubElement(items, f"{{{NS_SPEC}}}_items")
    arr.set(_ZID, _nuevo_id())
    if elementos:
        arr.set(_ZSIZE, "4")
        for e in elementos:
            arr.append(e)
        for _ in range(max(0, 4 - len(elementos))):
            ET.SubElement(arr, f"{{{NS_SPEC}}}{tipo}").set(_NIL, "true")
    else:
        arr.set(_ZSIZE, "0")
    ET.SubElement(items, f"{{{NS_SPEC}}}_size").text = str(len(elementos))
    ET.SubElement(items, f"{{{NS_SPEC}}}_version").text = "1" if elementos else "0"
    monitor = ET.SubElement(col, f"{{{NS_SPEC}}}_monitor")
    monitor.set(_ZID, _nuevo_id())
    ET.SubElement(monitor, f"{{{NS_OBJMODEL}}}_busyCount").text = "0"
    return col


def _num(txt: str) -> float:
    return float((txt or "0").strip().replace(",", "."))


def _fmt(valor: float) -> str:
    return f"{valor:.2f}"


# --- Sobre de la petición -----------------------------------------------------

def _arg_objeto(tipo: str, hijos: list[ET.Element]) -> ET.Element:
    a = ET.Element(f"{{{oc._NS_ARRAYS}}}anyType")
    a.set(_ZID, _nuevo_id())
    a.set(_ZTYPE, f"Opisto.Shared.Models.Specific.{tipo}")
    a.set(_ZASM, oc._ASM_SHARED)
    for h in hijos:
        a.append(h)
    return a


def _arg_simple(tipo: str, valor: str) -> ET.Element:
    a = ET.Element(f"{{{oc._NS_ARRAYS}}}anyType")
    a.set(_ZID, _nuevo_id())
    a.set(_ZTYPE, tipo)
    a.set(_ZASM, "0")
    a.text = valor
    return a


def construir_peticion(operacion: str, argumentos: list[ET.Element]) -> bytes:
    ET.register_namespace("z", oc._NS_Z)
    ET.register_namespace("i", oc._NS_XSI)
    ET.register_namespace("a", oc._NS_ARRAYS)
    main = ET.Element(f"{{{oc._NS_SERVICES}}}MainServiceRequest")
    main.set(_ZID, _nuevo_id())
    main.set(_ZTYPE, "Opisto.Shared.Models.Services.MainServiceRequest")
    main.set(_ZASM, oc._ASM_SHARED)
    args = ET.SubElement(main, f"{{{oc._NS_SERVICES}}}Arguments")
    args.set(_ZID, _nuevo_id())
    args.set(_ZSIZE, str(len(argumentos)))
    for a in argumentos:
        args.append(a)
    op = ET.SubElement(main, f"{{{oc._NS_SERVICES}}}OperationName")
    op.set(_ZID, _nuevo_id())
    op.text = operacion
    return b'<?xml version="1.0" encoding="utf-8"?>' + ET.tostring(main, encoding="utf-8")


def _llamar(sesion: oc.SesionOpisto, cli: httpx.Client, operacion: str,
            argumentos: list[ET.Element]) -> str:
    return sesion.llamar(cli, operacion, construir_peticion(operacion, argumentos))


def _int(txt: str) -> int:
    return int((ET.fromstring(txt).text or "0").strip())


def _bool(txt: str) -> bool:
    return (ET.fromstring(txt).text or "").strip().lower() == "true"


# --- Lecturas de control --------------------------------------------------------

def get_refund_informations(sesion: oc.SesionOpisto, cli: httpx.Client, order_id: int) -> dict:
    raiz = ET.fromstring(_llamar(sesion, cli, "GetRefundInformations",
                                 [_arg_simple("System.Int32", str(order_id))]))
    partes = oc._hijo(raiz, "RefundedParts")
    n_partes = sum(1 for e in partes.iter() if oc._local(e.tag) != "RefundedParts"
                   and len(e) and e.get(_NIL) != "true") if partes is not None else 0
    return {"ya_reembolsado": _num(oc._texto(oc._hijo(raiz, "AlreadyRefunded"))),
            "lineas_reembolsadas": n_partes}


def get_solde_vad(sesion: oc.SesionOpisto, cli: httpx.Client) -> dict:
    raiz = ET.fromstring(_llamar(sesion, cli, "GetSoldeVADMonth", []))
    return {"saldo": _num(oc._texto(oc._hijo(raiz, "BalanceAmount"))),
            "sca": oc._texto(oc._hijo(raiz, "IsScaRequired")).lower() == "true"}


def puede_reembolsar_mangopay(sesion: oc.SesionOpisto, cli: httpx.Client, order_id: int) -> bool:
    return _bool(_llamar(sesion, cli, "CanMangoPayDebitRemboursementClient",
                         [_arg_simple("System.Int32", str(order_id))]))


def get_casse_logged(sesion: oc.SesionOpisto, cli: httpx.Client) -> ET.Element:
    """La Casse completa de la sucursal (GetCasseForLoggedUser). Lleva secretos:
    nunca registrarla ni guardarla."""
    cuerpo = oc._xml_envoltorio("GetCasseForLoggedUser", "", operation_id=3, argument_count=0)
    return ET.fromstring(sesion.llamar(cli, "GetCasseForLoggedUser", cuerpo))


# --- Plan (solo lectura, antes de escribir nada) --------------------------------

@dataclass
class PlanReembolso:
    order_id: int
    casse_id: int
    importe: float
    pieza_id: str
    reglement_pendiente_id: str
    banque_id: int
    original: ET.Element                 # O aplanado (tal cual se leyó)
    pieza_abono: ET.Element              # la pieza en negativo, aplanada
    avisos: list[str] = field(default_factory=list)


def _piezas(commande: ET.Element) -> list[ET.Element]:
    lst = oc._hijo(commande, "LstPiece")
    items = oc._hijo(oc._hijo(lst, "items"), "_items") if lst is not None else None
    return [p for p in (items if items is not None else [])
            if oc._local(p.tag) == "Piece" and p.get(_NIL) != "true" and len(p)]


def _reglements(commande: ET.Element) -> list[ET.Element]:
    regs = oc._hijo(commande, "Reglements")
    items = oc._hijo(oc._hijo(regs, "items"), "_items") if regs is not None else None
    return [r for r in (items if items is not None else [])
            if oc._local(r.tag) == "CommandeReglement" and r.get(_NIL) != "true" and len(r)]


def importe_cobrado(commande: ET.Element) -> float | None:
    """Lo que se le cobró al cliente (el reglement NonRegle pendiente), para
    enseñarlo al confirmar. None si no hay exactamente uno."""
    o_ = aplanar_documento(commande)
    pendientes = [r for r in _reglements(o_) if oc._texto(oc._hijo(r, "TypeReglement")) == "NonRegle"]
    if len(pendientes) != 1:
        return None
    return _num(oc._texto(oc._hijo(pendientes[0], "Paye")))


def preparar_reembolso(commande_original: ET.Element, casse_id: int) -> PlanReembolso:
    """Comprueba que es el caso verificado y calcula el abono. No escribe nada.

    ``commande_original``: GetCommandesById del pedido ya cancelado y facturado."""
    o_ = aplanar_documento(commande_original)
    order_id = int(oc._texto(oc._hijo(o_, "Id")) or 0)
    if oc._texto(oc._hijo(o_, "Statut")) != "CommandeTraitee":
        raise ReembolsoNoSoportadoError("El pedido aún no tiene la factura (Statut ≠ CommandeTraitee).")
    if oc.statut_livraison(o_) != oc.ESTADO_CANCELADO:
        raise ReembolsoNoSoportadoError("El pedido no está cancelado.")
    if oc._texto(oc._hijo(o_, "MotifAvoir")):
        raise ReembolsoNoSoportadoError("El pedido ya es un abono.")
    banque = BANQUE_AVOIR_POR_CASSE.get(casse_id)
    if banque is None:
        raise ReembolsoNoSoportadoError(f"Sin banco «AVOIR» conocido para la sucursal {casse_id}.")
    piezas = _piezas(o_)
    if len(piezas) != 1:
        raise ReembolsoNoSoportadoError(f"El pedido tiene {len(piezas)} piezas: solo se automatiza 1.")
    pieza = piezas[0]
    pendientes = [r for r in _reglements(o_)
                  if oc._texto(oc._hijo(r, "TypeReglement")) == "NonRegle"
                  and oc._texto(oc._hijo(r, "CommandeReglementState")) == "AutomaticDebitWait"]
    if len(pendientes) != 1:
        raise ReembolsoNoSoportadoError("No hay exactamente un cobro pendiente (NonRegle) que anular.")
    cobrado = _num(oc._texto(oc._hijo(pendientes[0], "Paye")))
    ht = _num(oc._texto(oc._hijo(pieza, "PrixHT")))
    descuento = _num(oc._texto(oc._hijo(pieza, "MontantReductionTTC")))
    portes = _num(oc._texto(oc._hijo(pieza, "FraisDePort")))
    linea = round(ht - descuento, 2)
    importe = round(linea + portes, 2)
    if cobrado <= 0 or abs(importe - cobrado) > 0.005:
        raise ReembolsoNoSoportadoError(
            f"Las líneas suman {_fmt(importe)} € y el cliente pagó {_fmt(cobrado)} € "
            "(¿IVA?): solo se automatiza cuando cuadra al céntimo.")

    abono = copy.deepcopy(pieza)
    _poner_texto(abono, "PrixHT", _fmt(-linea))
    _poner_texto(abono, "FraisDePort", _fmt(-portes))
    for nombre in ("MontantReductionTTC", "PieceCommandeId", "Remboursable"):
        _quitar(abono, nombre)
    oc._insertar_en_orden_alfabetico(abono, _el("IdOldPieceBeforAv", oc._texto(oc._hijo(pieza, "Id"))))
    return PlanReembolso(order_id=order_id, casse_id=casse_id, importe=importe,
                         pieza_id=oc._texto(oc._hijo(pieza, "Id")),
                         reglement_pendiente_id=oc._texto(oc._hijo(pendientes[0], "Id")),
                         banque_id=banque, original=o_, pieza_abono=abono)


# --- Constructores (puros: probados contra la captura) ---------------------------

def fecha_creacion_abono(ahora: datetime | None = None) -> str:
    """Como Opisto Connect: hora local con 7 decimales y una «Z» literal."""
    return (ahora or datetime.now()).strftime("%Y-%m-%dT%H:%M:%S.%f") + "0Z"


def commande_abono_vacio(plan: PlanReembolso, *, frais_contre_remb: str, taux_tva: str,
                         fecha_creacion: str, tracker: str | None = None) -> list[ET.Element]:
    """Hijos del Commande de ``AddCommande`` (abono vacío), en orden alfabético."""
    o_ = plan.original
    hijos = {
        "Client": copy.deepcopy(oc._hijo(o_, "Client")),
        "CommandeInternet": _el("CommandeInternet", oc._texto(oc._hijo(o_, "CommandeInternet"))),
        "DateCreation": _el("DateCreation", fecha_creacion),
        "FraisContreRemb": _el("FraisContreRemb", frais_contre_remb),
        "LivraisonAddress": copy.deepcopy(oc._hijo(o_, "LivraisonAddress")),
        "MotifAvoir": _el("MotifAvoir", MOTIF_AVOIR),
        "MotifAvoirComment": _el("MotifAvoirComment", MOTIF_AVOIR_COMENTARIO, con_id=True),
        "NumFactAvantAvoir": _el("NumFactAvantAvoir", str(plan.order_id)),
        "Provenance": _el("Provenance", oc._texto(oc._hijo(o_, "Provenance"))),
        "Statut": _el("Statut", "Remboursement"),
        "TauxTvaCasse": _el("TauxTvaCasse", taux_tva),
        "TrackerId": _el("TrackerId", tracker or str(uuid.uuid4())),
        "Vendeur": copy.deepcopy(oc._hijo(o_, "Vendeur")),
    }
    for nombre, tipo in _COLECCIONES:
        hijos[nombre] = _coleccion(nombre, tipo)
    faltan = [k for k, v in hijos.items() if v is None]
    if faltan:
        raise ReembolsoNoSoportadoError(f"Al pedido le falta {', '.join(faltan)}.")
    return [hijos[k] for k in sorted(hijos)]


def peticion_add_commande(hijos_abono: list[ET.Element]) -> bytes:
    return construir_peticion("AddCommande", [
        _arg_objeto("Commande", hijos_abono), _arg_simple("System.Boolean", "true"),
        _arg_simple("System.Boolean", "true"), _arg_simple("System.Boolean", "false")])


def peticion_mangopay(abono_creado: ET.Element, importe: float, order_id: int) -> bytes:
    return construir_peticion("MangoPayDebitRemboursementClient", [
        _arg_objeto("Commande", [copy.deepcopy(h) for h in abono_creado]),
        _arg_simple("System.Double", _fmt(importe)),
        _arg_simple("System.Int32", str(order_id))])


def commande_abono_con_lineas(abono_creado: ET.Element, plan: PlanReembolso,
                              casse_completa: ET.Element) -> ET.Element:
    """El abono que devolvió AddCommande + cabecera del original + líneas (AlterCommande)."""
    a = aplanar_documento(abono_creado)
    o_ = plan.original
    for nombre in ("ALivrer", "ClientIsPro", "FrameGroupCasseId", "TVAClient"):
        el = oc._hijo(o_, nombre)
        if el is not None:
            _reemplazar(a, copy.deepcopy(el))
    _reemplazar(a, copy.deepcopy(oc._hijo(o_, "FacturationAddress")))
    _poner_texto(a, "Comment", f"Reembolso para la transacción: {plan.order_id}")
    casse = aplanar_documento(casse_completa)
    casse.tag = f"{{{NS_SPEC}}}Casse"
    for k in (_ZTYPE, _ZASM):
        casse.attrib.pop(k, None)
    _reemplazar(a, casse)
    pieza = copy.deepcopy(plan.pieza_abono)
    if pieza.get(_ZID) is None:
        pieza.set(_ZID, _nuevo_id())
    _reemplazar(a, _coleccion("LstPiece", "Piece", [pieza]))
    remb = _el("Remboursement", con_id=True)
    ET.SubElement(remb, f"{{{NS_SPEC}}}DateRemboursement").text = oc._texto(oc._hijo(a, "DateCreation"))
    ref = ET.SubElement(remb, f"{{{NS_SPEC}}}Piece")
    ref.set(_ZREF, pieza.get(_ZID))
    ref.set(_NIL, "true")
    _reemplazar(a, _coleccion("LstRemboursement", "Remboursement", [remb]))
    return a


def commande_reglement(plan: PlanReembolso, *, commande_id: int, paye: float,
                       numero_cheque: str, fecha: str, reglement_id: int | None = None) -> list[ET.Element]:
    """Hijos de un CommandeReglement «Avoir» (AddReglement / lista Reglements)."""
    vendeur = oc._hijo(plan.original, "Vendeur")
    user_id = oc._texto(oc._hijo(vendeur, "Id"))
    login = oc._texto(oc._hijo(vendeur, "_identifiant"))
    if not (user_id and login):
        raise ReembolsoNoSoportadoError("El pedido no trae el usuario (Vendeur) para el cobro.")
    banque = _el("Banque", con_id=True)
    banque.append(_el("Id", str(plan.banque_id), NS_MODELS))
    caissier = _el("CaissierName", login, con_id=True)
    stub = _el("Commande", con_id=True)
    stub.append(_el("Id", str(commande_id), NS_MODELS))
    for nombre, tipo in _COLECCIONES:
        stub.append(_coleccion(nombre, tipo))
    stub.append(_el("TrackerId", str(uuid.uuid4())))
    encaisseur = _el("Encaisseur", con_id=True)
    encaisseur.append(_el("Id", user_id, NS_MODELS))
    encaisseur.append(_el("CanCreateOrphanPieces", "false"))
    encaisseur.append(_el("CasseName", oc._texto(oc._hijo(vendeur, "CasseName")), con_id=True))
    encaisseur.append(_el("PasswordLastUpdate", "0001-01-01T00:00:00"))
    encaisseur.append(_el("Profil", "0"))
    ident = _el("_identifiant")
    ident.set(_ZREF, caissier.get(_ZID))
    ident.set(_NIL, "true")
    encaisseur.append(ident)
    hijos = [banque, _el("CaissierId", user_id), caissier, stub, _el("Date", fecha), encaisseur,
             _el("NomBanque", "Auto", con_id=True), _el("NumeroCheque", numero_cheque, con_id=True),
             _el("Paye", _fmt(paye)), _el("TypeReglement", "Avoir")]
    if reglement_id is not None:
        hijos.insert(0, _el("Id", str(reglement_id), NS_MODELS))
    return hijos


def _con_reglement(commande: ET.Element, hijos_reglement: list[ET.Element]) -> None:
    reg = _el("CommandeReglement", con_id=True)
    for h in hijos_reglement:
        reg.append(h)
    _reemplazar(commande, _coleccion("Reglements", "CommandeReglement", [reg]))


def commande_original_final(plan: PlanReembolso, abono_id: int,
                            hijos_reglement_con_id: list[ET.Element]) -> ET.Element:
    """El original con el reglement «Provenance avoir» y la nota (#97 de la captura)."""
    o_ = aplanar_documento(plan.original)
    _con_reglement(o_, hijos_reglement_con_id)
    notas = oc._texto(oc._hijo(o_, "NotesExpedition"))
    _poner_texto(o_, "NotesExpedition", f"{notas}\nReembolso generado #{abono_id}")
    return o_


def commande_abono_final(abono_leido: ET.Element, hijos_reglement_con_id: list[ET.Element], *,
                         fecha_pago: str) -> ET.Element:
    """El abono releído + DatePaiement + nota + su reglement (#98 de la captura).
    ``fecha_pago``: la misma cadena que se mandó como DateCreation en AddCommande."""
    a = aplanar_documento(abono_leido)
    _poner_texto(a, "DatePaiement", fecha_pago)
    _poner_texto(a, "NotesExpedition", f"Raison du remboursement : {MOTIF_AVOIR_COMENTARIO}")
    _con_reglement(a, hijos_reglement_con_id)
    return a


def commande_abono_cancelado(abono_leido: ET.Element) -> ET.Element:
    """El abono con StatutLivraison=Canceled (lo que hace el operario, #110)."""
    a = aplanar_documento(abono_leido)
    _poner_texto(a, "StatutLivraison", oc.ESTADO_CANCELADO)
    return a


# --- Orquestación (ESCRIBE: mueve dinero) ---------------------------------------

def reembolsar_pieza_faltante(sesion: oc.SesionOpisto, cli: httpx.Client, order_id: int,
                              casse_id: int, *, log=lambda _t: None) -> dict:
    """Reembolso total «Pieza faltante» de un pedido ya cancelado y facturado.

    ``ReembolsoNoSoportadoError``: no se ha escrito nada.
    ``ReembolsoIncompletoError``: falló a mitad; ``hecho`` lo detalla."""
    original = oc.get_commande(sesion, cli, order_id, casse_id)
    plan = preparar_reembolso(original, casse_id)
    info = get_refund_informations(sesion, cli, order_id)
    if info["ya_reembolsado"] > 0 or info["lineas_reembolsadas"]:
        raise ReembolsoNoSoportadoError(
            f"Opisto ya tiene un reembolso de {_fmt(info['ya_reembolsado'])} € en este pedido.")
    solde = get_solde_vad(sesion, cli)
    if solde["sca"]:
        raise ReembolsoNoSoportadoError("MangoPay pide autenticación reforzada (SCA): hazlo a mano.")
    if solde["saldo"] < plan.importe:
        raise ReembolsoNoSoportadoError(
            f"Saldo MangoPay {_fmt(solde['saldo'])} € < {_fmt(plan.importe)} €.")
    if not puede_reembolsar_mangopay(sesion, cli, order_id):
        raise ReembolsoNoSoportadoError("Opisto dice que no se puede reembolsar por MangoPay.")
    casse = get_casse_logged(sesion, cli)
    frais = oc._texto(oc._hijo(casse, "FraisContreRemboursement"))
    tva = oc._texto(oc._hijo(casse, "TauxTvaOccasion"))
    fecha_abono = fecha_creacion_abono()
    hijos_abono = commande_abono_vacio(plan, frais_contre_remb=frais, taux_tva=tva,
                                       fecha_creacion=fecha_abono)

    # Lo que podría fallar después de escribir, se comprueba antes (usuario del cobro).
    commande_reglement(plan, commande_id=order_id, paye=plan.importe, numero_cheque="", fecha="")

    hecho: list[str] = []
    try:
        return _escribir_reembolso(sesion, cli, plan, casse, hijos_abono, fecha_abono, hecho, log)
    except ReembolsoIncompletoError:
        raise
    except Exception as e:  # noqa: BLE001 — ya se escribió algo: nunca decir «no hecho»
        raise ReembolsoIncompletoError(str(e), list(hecho)) from e


def _escribir_reembolso(sesion, cli, plan: PlanReembolso, casse: ET.Element,
                        hijos_abono: list[ET.Element], fecha_abono: str, hecho: list[str],
                        log) -> dict:
    order_id, casse_id = plan.order_id, plan.casse_id

    def paso(nombre: str, fn):
        try:
            r = fn()
        except Exception as e:  # noqa: BLE001
            raise ReembolsoIncompletoError(f"{nombre}: {e}", list(hecho)) from e
        hecho.append(nombre)
        log(nombre)
        return r

    abono = paso("Abono creado", lambda: ET.fromstring(sesion.llamar(
        cli, "AddCommande", peticion_add_commande(hijos_abono))))
    abono_id = int(oc._texto(oc._hijo(abono, "Id")) or 0)
    if not abono_id:
        raise ReembolsoIncompletoError("AddCommande no devolvió el abono.", hecho)
    hecho[-1] = f"Abono {abono_id} creado"

    ok = paso(f"Reembolso MangoPay {_fmt(plan.importe)} €", lambda: _bool(sesion.llamar(
        cli, "MangoPayDebitRemboursementClient", peticion_mangopay(abono, plan.importe, order_id))))
    if not ok:
        hecho.pop()
        raise ReembolsoIncompletoError("MangoPay no aceptó el reembolso.", hecho)

    paso("Auditoría", lambda: _llamar(sesion, cli, "AddLineAuditTrail", [
        _arg_simple("System.Int32", str(ACCION_AUDIT_ANULAR_LINEA)),
        _arg_simple("System.String", f"Annulation ligne d'article P{plan.pieza_id}")]))
    paso("Líneas del abono", lambda: oc.alter_commande(
        sesion, cli, commande_abono_con_lineas(abono, plan, casse)))
    abono_leido = paso("Releer abono", lambda: oc.get_commande(sesion, cli, abono_id, casse_id))
    if len(_piezas(abono_leido)) != 1:
        raise ReembolsoIncompletoError("El abono no ha guardado la línea de la pieza.", hecho)
    fecha = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    reg_abono = commande_reglement(plan, commande_id=abono_id, paye=-plan.importe,
                                   numero_cheque=f"Utilisé pour la transaction {order_id}", fecha=fecha)
    id_reg_abono = paso("Cobro −importe en el abono", lambda: _int(_llamar(
        sesion, cli, "AddReglement", [_arg_objeto("CommandeReglement", reg_abono)])))
    paso("Quitar cobro pendiente del original", lambda: _llamar(
        sesion, cli, "RemoveReglement", [_arg_simple("System.Int32", plan.reglement_pendiente_id)]))
    reg_orig = commande_reglement(plan, commande_id=order_id, paye=plan.importe,
                                  numero_cheque=f"Provenance avoir : {abono_id}", fecha=fecha)
    id_reg_orig = paso("Cobro +importe en el original", lambda: _int(_llamar(
        sesion, cli, "AddReglement", [_arg_objeto("CommandeReglement", reg_orig)])))
    paso("Estadísticas", lambda: _llamar(sesion, cli, "AnalyseStatistiquesVenteAccess", [
        _arg_simple("System.Int32", str(abono_id)), _arg_simple("System.Int32", str(casse_id))]))
    paso("Nota en el original", lambda: oc.alter_commande(sesion, cli, commande_original_final(
        plan, abono_id, commande_reglement(plan, commande_id=order_id, paye=plan.importe,
                                           numero_cheque=f"Provenance avoir : {abono_id}",
                                           fecha=fecha, reglement_id=id_reg_orig))))
    paso("Cerrar abono", lambda: oc.alter_commande(sesion, cli, commande_abono_final(
        abono_leido, commande_reglement(plan, commande_id=abono_id, paye=-plan.importe,
                                        numero_cheque=f"Utilisé pour la transaction {order_id}",
                                        fecha=fecha, reglement_id=id_reg_abono),
        fecha_pago=fecha_abono)))
    paso("Abono cancelado", lambda: oc.alter_commande(sesion, cli, commande_abono_cancelado(
        oc.get_commande(sesion, cli, abono_id, casse_id))))
    oc.liberar_commande_silencioso(sesion, cli, abono_id)
    return {"abono": abono_id, "importe": plan.importe, "hecho": hecho}
