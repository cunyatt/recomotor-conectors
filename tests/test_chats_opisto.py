"""Chats de Opisto (Opisto Connect, WCF/XML), sin red y con datos inventados con la
forma de la captura real del 08/11/2026."""

import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import pytest

from recomotor_conectors.chats import opisto as op
from recomotor_conectors.chats.errores import ChatConectorError
from recomotor_conectors.chats.modelo import ENTRANTE, SALIENTE

EX = op.NS_EXCHANGE
SP = "http://schemas.datacontract.org/2004/07/Opisto.Shared.Models.Specific"
Z = op.NS_Z
AHORA = datetime.now().replace(second=30, microsecond=0)


def _local(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%S") + ".2871234"


def _consulta(zid, cid, creada, *, cerrada=False, ref_fuera=False, cliente="Acknowledged"):
    estado = "<CasseState>Acknowledged</CasseState>" if cerrada else ""
    nulo = f'<a:Annee z:Ref="{"10" if ref_fuera else zid + 3}" i:nil="true"/>'
    return (f'<RequestBase z:Id="{zid}" z:Type="Opisto.Shared.Models.Specific.Exchange.PartInfoRequest"'
            f' z:Assembly="SharedLibrary"><Id xmlns="{op.NS_MODELS}">{cid}</Id>{estado}'
            f'<Client z:Id="{zid + 1}" xmlns:a="{SP}"><Id xmlns="{op.NS_MODELS}">96</Id>'
            f'<a:Mail z:Id="{zid + 2}">client@example.fr</a:Mail><a:Nom z:Id="{zid + 3}">Dupont'
            f"</a:Nom><a:Prenom>Jean</a:Prenom></Client><ClientState>{cliente}</ClientState>"
            f"<CreationDate>{_local(creada)}</CreationDate>"
            f"<FirstMessagePreview>Bonjour…</FirstMessagePreview>"
            f"<GlobalRequestID>7366</GlobalRequestID><LastUpdateDate>{_local(creada)}"
            f'</LastUpdateDate><Part z:Id="{zid + 4}" xmlns:a="{SP}"><Id xmlns="{op.NS_MODELS}">'
            f"1129</Id>{nulo}<a:GalaxyId>560557</a:GalaxyId><a:Marque>MITSUBISHI</a:Marque>"
            f"<a:ModeleAlim>GALLOPER</a:ModeleAlim><a:Nom>Cardán derecho</a:Nom>"
            f"<a:MessageMailCommandeExpediee>linea 1&#xD;\nlinea 2</a:MessageMailCommandeExpediee>"
            f"</Part></RequestBase>")


def _array(nombre, items):
    return (f'<ArrayOf{nombre} z:Id="1" xmlns="{EX}" xmlns:i="{op.NS_I}" xmlns:z="{Z}">'
            f"{''.join(items)}</ArrayOf{nombre}>")


def _msg(d, del_cliente, texto, leido=True):
    return (f"<RequestMessage><Id xmlns=\"{op.NS_MODELS}\">-1</Id><Date>{_local(d)}</Date>"
            f"<IsRead>{'true' if leido else 'false'}</IsRead><Message>{texto}</Message>"
            f"<SentByClient>{'true' if del_cliente else 'false'}</SentByClient></RequestMessage>")


class SesionFalsa:
    casse_id = "6245"

    def __init__(self, respuestas):
        self.respuestas, self.llamadas = respuestas, []

    def llamar(self, cli, operacion, cuerpo):
        self.llamadas.append((operacion, cuerpo.decode()))
        r = self.respuestas[operacion]
        return r(cuerpo.decode()) if callable(r) else r


def _sesion(**extra):
    creada = AHORA - timedelta(days=2)
    lista = _array("RequestBase", [_consulta(2, 45796772, creada),
                                   _consulta(20, 45795685, creada, cerrada=True)])

    def mensajes(cuerpo):
        if 'z:Id="5" z:Type="System.Int32" z:Assembly="0">0<' not in cuerpo:
            return _array("RequestMessage", [])
        return _array("RequestMessage", [_msg(creada, True, "Bonjour, diamètre ?", leido=False)])

    resp = {"GetInformationRequests": lista, "GetMessages": mensajes, **extra}
    return SesionFalsa(resp), creada


def test_lista_solo_abiertas_y_lee_el_hilo():
    ses, _creada = _sesion()
    con = op.ConectorOpisto(ses)
    convs = con.conversaciones(None, None)
    assert [c.id_externo for c in convs] == ["45796772"]          # la cerrada fuera
    c = convs[0]
    assert c.cliente == "Jean Dupont" and c.referencia == "ID 560557 · Cardán derecho · MITSUBISHI GALLOPER"
    assert c.pendiente and c.no_leidos == 1 and c.ultimo_texto == "Bonjour, diamètre ?"
    assert c.extra["galaxy_id"] == "560557"
    msgs = con.mensajes(None, c)
    assert [m.direccion for m in msgs] == [ENTRANTE] and msgs[0].autor == "Jean Dupont"
    paginas = [b for o, b in ses.llamadas if o == "GetMessages"]
    assert ">0</a:anyType><a:anyType z:Id=\"6\" z:Type=\"System.Int32\" z:Assembly=\"0\">25<" \
        in paginas[0]


def test_responder_solo_texto():
    ses, _ = _sesion(PostMessage=(
        f'<RequestMessage z:Id="1" xmlns="{EX}" xmlns:z="{Z}"><Id xmlns="{op.NS_MODELS}">1645557'
        f"</Id><Date>2026-11-08T12:11:35.080649+01:00</Date><Message>Hola</Message>"
        f"</RequestMessage>"))
    con = op.ConectorOpisto(ses)
    conv = con.conversaciones(None, None)[0]
    m = con.responder(None, conv, "  Hola  ")
    assert m.direccion == SALIENTE and m.id_externo == "opisto-1645557"
    assert m.fecha == datetime(2026, 11, 8, 11, 11, 35, 80649, tzinfo=timezone.utc)
    op_, cuerpo = ses.llamadas[-1]
    assert op_ == "PostMessage" and ">45796772<" in cuerpo and ">Hola</a:anyType>" in cuerpo
    with pytest.raises(ValueError, match="adjuntos"):
        con.responder(None, conv, "Hola", ["foto.jpg"])
    with pytest.raises(ValueError):
        con.responder(None, conv, "   ")


def test_cerrar_reenvia_la_consulta_con_casse_state():
    ses, creada = _sesion(UpdateRequest=_array("X", []).replace(
        "ArrayOfX", "PartInfoRequest").replace("></PartInfoRequest>",
                                               "><CasseState>Acknowledged</CasseState>"
                                               "</PartInfoRequest>"))
    con = op.ConectorOpisto(ses)
    conv = con.conversaciones(None, None)[0]
    con.cerrar(None, conv)
    op_, cuerpo = ses.llamadas[-1]
    assert op_ == "UpdateRequest"
    raiz = ET.fromstring(cuerpo)
    arg = raiz.find(f"{{{op.NS_SERVICES}}}Arguments")[1]
    nombres = [op._loc(c.tag) for c in arg]
    assert nombres[:3] == ["Id", "CasseState", "Client"]            # en su sitio
    assert arg.get(f"{{{Z}}}Id") == "4"                               # z:Id corridos +2
    assert arg.get(f"{{{Z}}}Type").endswith("PartInfoRequest")
    assert "&#xD;\nlinea 2" in cuerpo                                 # \r como en la captura
    ids = [int(e.get(f"{{{Z}}}Id")) for e in raiz.iter() if e.get(f"{{{Z}}}Id")]
    assert raiz.find(f"{{{op.NS_SERVICES}}}OperationName").get(f"{{{Z}}}Id") == str(max(ids))
    # La lista para cerrar es solo de su fecha de creación (± 1 s).
    pedida = [b for o, b in ses.llamadas if o == "GetInformationRequests"][-1]
    assert creada.strftime("%Y-%m-%dT%H:%M") in pedida


def test_cerrar_no_manda_una_consulta_incompleta():
    item = ET.fromstring(_array("RequestBase", [_consulta(30, 1, AHORA, ref_fuera=True)]))[0]
    with pytest.raises(ChatConectorError, match="completa"):
        op.cuerpo_cerrar(6245, item)


def test_fechas_de_opisto():
    d = op.fecha("2026-11-06T19:34:26.2871234")
    assert d.tzinfo is not None and d.microsecond == 287123
    assert op.fecha("2026-11-08T12:11:35.080649+01:00") == datetime(
        2026, 11, 8, 11, 11, 35, 80649, tzinfo=timezone.utc)
    assert op.fecha("") is None and op.fecha("ayer") is None


def test_cerrar_la_segunda_del_dia_copia_lo_que_referencia_de_la_primera():
    """Visto de verdad: el filtro va por días y la 2.ª consulta del día apunta (z:Ref) a
    objetos escritos en la 1.ª. Se copian dentro y se renumera desde 4."""
    primera = _consulta(2, 111, AHORA)
    segunda = _consulta(40, 222, AHORA, ref_fuera=True).replace('z:Ref="10"', 'z:Ref="5"')
    lista = ET.fromstring(_array("RequestBase", [primera, segunda]))
    cuerpo = op.cuerpo_cerrar(6245, lista[1], lista).decode()
    raiz = ET.fromstring(cuerpo)
    arg = raiz.find(f"{{{op.NS_SERVICES}}}Arguments")[1]
    anio = next(e for e in arg.iter() if op._loc(e.tag) == "Annee")
    assert anio.get(f"{{{Z}}}Ref") is None and anio.text == "Dupont"   # objeto copiado
    vistos = set()
    for e in raiz.iter():
        assert e.get(f"{{{Z}}}Ref") in (None, *vistos)                 # definido antes
        if e.get(f"{{{Z}}}Id"):
            vistos.add(e.get(f"{{{Z}}}Id"))
    assert sorted(int(i) for i in vistos) == list(range(1, len(vistos) + 1))


def test_por_defecto_la_lista_no_pide_las_leidas():
    ses, _creada = _sesion()
    op.ConectorOpisto(ses).conversaciones(None, None)
    lista = next(b for o, b in ses.llamadas if o == "GetInformationRequests")
    assert "IncludeReadRequest" not in lista


def test_incluir_leidas_y_cerradas_por_el_cliente():
    """Captura del 12/11/2026: «Leído» = CasseState Acknowledged (solo llega con
    IncludeReadRequest), «Cerrada por el internauta» = ClientState «Acknowledged Closed».
    Ninguna de las dos tiene nada que contestar; «Para leer» sí, aunque IsRead sea true."""
    creada = AHORA - timedelta(days=2)
    lista = _array("RequestBase", [
        _consulta(2, 45822996, creada),
        _consulta(20, 45807433, creada, cerrada=True),
        _consulta(40, 45744048, creada, cliente="Acknowledged Closed"),
    ])
    hilo = _array("RequestMessage", [_msg(creada, True, "avez vous le code peinture", leido=True)])
    ses = SesionFalsa({"GetInformationRequests": lista,
                       "GetMessages": lambda c: hilo if '>0</a:anyType><a:anyType z:Id="6"' in c
                       else _array("RequestMessage", [])})
    con = op.ConectorOpisto(ses)
    con.incluir_leidas = True
    convs = {c.id_externo: c for c in con.conversaciones(None, None)}

    filtro = next(b for o, b in ses.llamadas if o == "GetInformationRequests")
    assert ("</EndDate><IncludeReadRequest xmlns=\"" + op.NS_EXCHANGE + "\">true</IncludeReadRequest>"
            "<RequestTypeArray") in filtro

    para_leer, leida, cerrada = convs["45822996"], convs["45807433"], convs["45744048"]
    assert para_leer.no_leidos == 1 and not para_leer.extra["leida"]
    assert leida.no_leidos == 0 and leida.extra["leida"] and leida.estado_plataforma == "Leída"
    assert cerrada.no_leidos == 0 and cerrada.extra["cerrada_cliente"]
    assert cerrada.estado_plataforma == "Cerrada por el cliente"
