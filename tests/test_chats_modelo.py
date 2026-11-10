"""Bandeja de chats: modelo común, sin duplicados y caché local. Sin red."""

from datetime import datetime, timedelta, timezone

from recomotor_conectors.chats import cache as ch
from recomotor_conectors.chats.modelo import (
    ENTRANTE,
    SALIENTE,
    Conversacion,
    Mensaje,
    fecha_epoch,
    fecha_iso,
    fusionar_conversaciones,
    fusionar_mensajes,
    ordenar,
)

T0 = datetime(2026, 11, 7, 10, 0, tzinfo=timezone.utc)


def _m(id_, minutos, direccion=ENTRANTE, texto="hola"):
    return Mensaje(id_, direccion, texto, T0 + timedelta(minutes=minutos))


def _c(id_, minutos, direccion=ENTRANTE, plataforma="respondio"):
    return Conversacion(plataforma, id_, f"Cliente {id_}", fecha_ultimo=T0 + timedelta(
        minutes=minutos), ultima_direccion=direccion, ultimo_texto="x")


def test_fechas():
    assert fecha_iso("2026-11-07T10:00:00.000Z") == T0
    assert fecha_iso("2026-11-07T11:00:00+01:00") == T0
    assert fecha_iso("") is None and fecha_iso("no") is None
    assert fecha_epoch(T0.timestamp()) == T0
    assert fecha_epoch(T0.timestamp() * 1000) == T0
    assert fecha_epoch(None) is None


def test_mensaje_repetido_no_se_duplica():
    existentes = [_m("a", 0), _m("b", 1)]
    nuevos = [_m("b", 1, texto="hola (repetido)"), _m("c", 2)]
    unidos = fusionar_mensajes(existentes, nuevos)
    assert [m.id_externo for m in unidos] == ["a", "b", "c"]
    assert unidos[1].texto == "hola (repetido)"
    # La misma consulta otra vez no cambia nada.
    assert fusionar_mensajes(unidos, nuevos) == unidos


def test_misma_fecha_desempata_por_id_numerico():
    unidos = fusionar_mensajes([_m("10", 0), _m("9", 0)], [_m("100", 0)])
    assert [m.id_externo for m in unidos] == ["9", "10", "100"]


def test_conversaciones_sin_duplicar_por_plataforma_e_id():
    a = _c("1", 0)
    b = _c("1", 0, plataforma="ebay")   # mismo id en otra plataforma: es otra
    unidas = fusionar_conversaciones([a], [b, _c("1", 5)])
    assert sorted(c.clave for c in unidas) == ["ebay:1", "respondio:1"]
    assert next(c for c in unidas if c.clave == "respondio:1").fecha_ultimo == T0 + timedelta(
        minutes=5)


def test_pendientes_primero_y_mas_recientes_arriba():
    convs = ordenar([_c("resp-vieja", 1, SALIENTE), _c("pend-vieja", 2),
                     _c("resp-nueva", 9, SALIENTE), _c("pend-nueva", 8)])
    assert [c.id_externo for c in convs] == ["pend-nueva", "pend-vieja", "resp-nueva",
                                             "resp-vieja"]
    assert convs[0].pendiente and not convs[-1].pendiente


def test_cache_guarda_y_carga_sin_json_original(tmp_path):
    ruta = tmp_path / ch.FICHERO
    c = ch.CacheChats(ruta)
    conv = _c("1", 0)
    conv.extra = {"canal": 5}
    c.poner_conversaciones([conv])
    msg = _m("m1", 0)
    msg.original = {"secreto": "no-guardar"}
    c.poner_mensajes(conv.clave, [msg, msg])
    c.ultima_consulta["respondio"] = T0
    c.guardar(ahora=T0)
    assert "no-guardar" not in ruta.read_text(encoding="utf-8")

    otra = ch.CacheChats(ruta)
    assert [x.clave for x in otra.conversaciones] == ["respondio:1"]
    assert otra.conversaciones[0].fecha_ultimo == T0
    assert otra.conversaciones[0].extra == {"canal": 5}
    assert [m.id_externo for m in otra.mensajes["respondio:1"]] == ["m1"]
    assert otra.ultima_consulta == {"respondio": T0}


def test_cache_descarta_lo_antiguo(tmp_path):
    c = ch.CacheChats(tmp_path / ch.FICHERO)
    c.poner_conversaciones([_c("vieja", 0), _c("nueva", 0)])
    c.conversaciones[0].fecha_ultimo = T0 - timedelta(days=ch.DIAS_RETENCION + 1)
    vieja = c.conversaciones[0].clave
    c.poner_mensajes(vieja, [_m("x", 0)])
    c.guardar(ahora=T0)
    assert vieja not in c.mensajes and len(c.conversaciones) == 1


def test_cache_corrupta_o_de_otra_version_empieza_vacia(tmp_path):
    ruta = tmp_path / ch.FICHERO
    ruta.write_text("{no es json", encoding="utf-8")
    assert ch.CacheChats(ruta).conversaciones == []
    ruta.write_text('{"version": 999, "conversaciones": [{"id_externo": "1"}]}',
                    encoding="utf-8")
    assert ch.CacheChats(ruta).conversaciones == []
