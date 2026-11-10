"""Chats de FranceCasse (08/11/2026): «Messages» del portal de vendedor (HTML)."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from recomotor_conectors.chats import francecasse as fc
from recomotor_conectors.chats.errores import ChatConectorError
from recomotor_conectors.chats.modelo import ARCHIVO, ENTRANTE, SALIENTE, Conversacion


def _dia(dias_atras: int) -> str:
    d = datetime.now() - timedelta(days=dias_atras)
    return d.strftime("%d/%m/%Y")


def _fila(inc, cliente, motivo, ultima, *, no_leida=False, pedido="49572 - WHBCATGTT"):
    clase = "not_readed_row" if no_leida else ""
    return f"""<tr class="{clase}"><td class="item">114984</td><td class="item">{motivo}</td>
      <td class="item">{pedido}</td><td class="item"><span class="badge">Expédié</span></td>
      <td class="item">{cliente}</td>
      <td class="first_item"><i class="fa fa-calendar"></i> - {ultima} - <i></i>09:00</td>
      <td class="item"><i class="fa fa-calendar"></i> - {ultima} - <i></i>10:30</td>
      <td class="last_item"><a class="btn open_incidence"
        href="https://pro.francecasse.fr/module/jmarketplace/sellermessages?id_seller_incidence={inc}">Voir</a></td></tr>"""


def _lista(*filas, paginas=1):
    return f"""<html><body><a href="/module/jmarketplace/sellermessages">Messages</a>
    <table class="table table-bordered"><thead><tr><th>Référence</th></tr></thead>
    <tbody>{''.join(filas)}</tbody></table>
    <form method="get"><input class="input-pagination" max="{paginas}" min="1" name="page"
     type="number" value="1"/></form></body></html>"""


def _msg(id_, quien, nombre, fecha, desc, original="", adjunto=""):
    adj = (f'<div class="attachment"><a href="http://boutique.francecasse.fr/modules/'
           f'jmarketplace/attachment/1/{adjunto}" target="_blank"><i class="fa fa-paperclip">'
           f'</i> {adjunto}</a></div>') if adjunto else ""
    rol = "Client" if quien == "customer" else "Vendeur"
    return f"""<div class="message {quien}" id="message-{id_}">
      <div class="author">{rol} {nombre} - <i></i> - {fecha} - <i></i> 10:30</div>
      <div class="description">{desc}</div>
      <div><div class="translated-message-notice"><a class="show-original">voir</a>
        <div class="original-message">{original}</div></div></div>{adj}</div>"""


def _detalle(inc, *mensajes, produit="", pedido=True):
    fila_pedido = ('<tr><td class="first_item">Référence de la commande</td><td class="item">'
                   '<a href="https://pro.francecasse.fr/module/jmarketplace/orders?id_order=49572">'
                   'WHBCATGTT</a></td></tr>') if pedido else ""
    fila_prod = (f'<tr><td class="first_item">Produit</td><td class="item">{produit}</td></tr>'
                 if produit else "")
    return f"""<html><body><a href="/module/jmarketplace/sellermessages">Messages</a>
    <div class="incidence_messages"><table class="table">
      <tr><td class="first_item">Motif</td><td class="item">Réclamation</td></tr>
      {fila_pedido}{fila_prod}</table>
    <div id="messages-container"><h3>Historique</h3>{''.join(mensajes)}</div>
    <form action="?id_seller_incidence={inc}" method="post" enctype="multipart/form-data">
      <input type="hidden" name="id_incidence" value="{inc}"/>
      <input type="hidden" name="id_customer" value="777"/>
      <textarea name="description"></textarea><input type="file" name="attachment"/>
      <button name="submitResponse" type="submit">Envoyer</button></form></div></body></html>"""


class _Sesion:
    _validated = True

    def preparar(self, cli):
        pass


def _con(handler):
    cli = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    return fc.ConectorFranceCasse(sesion=_Sesion(), crear_cliente=lambda: cli)


def test_texto_fecha_e_id_de_pieza():
    hilo = fc.parsear_incidencia(_detalle("1", _msg(
        "9", "customer", "Ana Puig", _dia(1),
        "<div><ul><li><br></li><li>N.º de referencia interno de la pieza: "
        "<span>125365</span><br></li></ul></div><p><br><b>Marca: BMW</b><br></p><br>"
        "<div>Mensaje del cliente:<br>¿Precio?</div>",
        "Id interne de la pièce : 125365")))
    m = hilo["mensajes"][0]
    assert m["texto"] == ("• N.º de referencia interno de la pieza: 125365\nMarca: BMW\n"
                          "Mensaje del cliente:\n¿Precio?")
    assert fc.id_pieza_en(m["texto"]) == fc.id_pieza_en(m["original"]) == "125365"
    assert m["cliente"] and m["autor"] == "Ana Puig" and m["fecha"].tzinfo is not None
    assert hilo["id_customer"] == "777" and hilo["id_order"] == "49572"


def test_bandeja_no_abre_las_no_leidas_y_salta_las_viejas():
    abiertas = []

    def handler(req):
        inc = req.url.params.get("id_seller_incidence")
        if inc:
            abiertas.append(inc)
            return httpx.Response(200, text=_detalle(inc, _msg(
                "5", "customer", "Luc", _dia(3), "La pieza no funciona"), _msg(
                "6", "seller", "JG RECOMOTOR", _dia(2), "Envíenos fotos", "Envoyez des photos",
                "VO-1.pdf")))
        return httpx.Response(200, text=_lista(
            _fila("10", "Marie D", "Réclamation", _dia(1), no_leida=True),
            _fila("11", "Luc M", "Prise en charge par la garantie du vendeur", _dia(2)),
            _fila("12", "Viejo", "Autres", _dia(60))))

    con = _con(handler)
    convs = {c.id_externo: c for c in con.conversaciones(None, None)}
    assert abiertas == ["11"]                         # ni la no leída ni la de hace 60 días
    assert set(convs) == {"10", "11"}
    nueva, vista = convs["10"], convs["11"]
    assert nueva.pendiente and nueva.estado_plataforma == "Sin leer" and nueva.no_leidos == 1
    assert "Reclamación" in nueva.ultimo_texto and "Pedido 49572 - WHBCATGTT" in nueva.referencia
    assert not vista.pendiente and vista.estado_plataforma == "Respondida"
    assert vista.referencia.startswith("Garantía")
    con.conversaciones(None, None)
    assert abiertas == ["11"]                         # sin cambios: no se vuelve a abrir


def test_hilo_con_adjunto_y_original():
    def handler(req):
        return httpx.Response(200, text=_detalle("11", _msg(
            "5", "customer", "Luc", _dia(3), "No funciona", "Ne marche pas"), _msg(
            "6", "seller", "JG RECOMOTOR", _dia(2), "Adjuntamos factura", "", "VO-1.pdf")))

    conv = Conversacion("francecasse", "11", "Luc", extra={"motivo": "Réclamation"})
    mensajes = _con(handler).mensajes(None, conv)
    assert [m.direccion for m in mensajes] == [ENTRANTE, SALIENTE]
    assert mensajes[0].original == {"original": "Ne marche pas"} and mensajes[0].idioma == "ES"
    adj = mensajes[1].adjuntos[0]
    assert adj.tipo == ARCHIVO and adj.nombre == "VO-1.pdf" and adj.url.startswith("https://")
    assert conv.extra["id_order"] == "49572" and conv.extra["idioma"] == "ES"


def test_responder_envia_el_formulario_y_confirma(tmp_path):
    enviados = []
    hilo = [_msg("5", "customer", "Luc", _dia(1), "¿Factura?")]

    def handler(req):
        if req.method == "POST":
            enviados.append(req.content)
            hilo.append(_msg("8", "seller", "JG RECOMOTOR", _dia(0), "Adjuntamos factura",
                             "Ci-joint la facture", "VO-1.pdf"))
        return httpx.Response(200, text=_detalle("11", *hilo))

    pdf = tmp_path / "VO-1.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    m = _con(handler).responder(None, Conversacion("francecasse", "11", "Luc"),
                                "Adjuntamos factura", [str(pdf)])
    cuerpo = enviados[0]
    for campo in (b'name="id_incidence"', b'name="id_customer"', b"777",
                  b'name="description"', b"Adjuntamos factura", b'name="submitResponse"',
                  b'name="attachment"; filename="VO-1.pdf"', b"%PDF-1.4"):
        assert campo in cuerpo
    assert m.id_externo == "fc-8" and m.direccion == SALIENTE and m.adjuntos[0].nombre == "VO-1.pdf"


def test_responder_sin_confirmacion_avisa_y_limites(tmp_path):
    def handler(req):
        return httpx.Response(200, text=_detalle("11", _msg("5", "customer", "Luc", _dia(1),
                                                              "Hola")))

    con, conv = _con(handler), Conversacion("francecasse", "11", "Luc")
    with pytest.raises(ChatConectorError, match="no ha guardado"):
        con.responder(None, conv, "Buenos días")
    a, b = tmp_path / "a.pdf", tmp_path / "b.pdf"
    a.write_bytes(b"x")
    b.write_bytes(b"x")
    with pytest.raises(ValueError, match="un solo archivo"):
        con.responder(None, conv, "x", [str(a), str(b)])
    with pytest.raises(ValueError, match="vacío"):
        con.responder(None, conv, "  ")


def test_archivar_y_sesion_caducada():
    vistos = []

    def handler(req):
        vistos.append((req.method, req.url.params.get("id_seller_incidence"), req.content))
        if req.method == "POST":
            return httpx.Response(200, text=_lista())
        return httpx.Response(200, text='<form id="login-form"></form>')

    con = _con(handler)
    con.cerrar(None, Conversacion("francecasse", "11", "Luc"))
    assert vistos[0][0] == "POST" and vistos[0][1] == "11"
    assert b"submitArchiveIncidence" in vistos[0][2] and b"id_incidence=11" in vistos[0][2]
    with pytest.raises(ChatConectorError, match="sesión"):
        con.mensajes(None, Conversacion("francecasse", "11", "Luc"))
    assert sum(1 for v in vistos if v[0] == "GET") == 2     # vuelve a entrar una vez


def test_fecha_es_hora_de_espana():
    d = fc.fecha("- 05/11/2026 - 11:18")
    assert d == datetime(2026, 11, 5, 11, 18).astimezone().astimezone(timezone.utc)
    assert fc.fecha("sin fecha") is None
