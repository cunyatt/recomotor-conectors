"""eBay Trading API (XML) para las PREGUNTAS de compradores sobre anuncios.

Por qué (visto de verdad 07/11/2026): la Commerce Message API no recibía las
preguntas nuevas (su conversación más nueva era de las 01:16 UTC y el total
no cambiaba en todo el día); una pregunta de prueba de las 16:32 UTC salía en
la Trading API y no en la Message API, ni filtrando por el anuncio.

- ``GetMemberMessages`` (probado de verdad): ``MailMessageType=All`` +
  ``StartCreationTime``/``EndCreationTime`` → ``MemberMessageExchange[]`` con
  ``Item{ItemID, Title, ListingDetails/ViewItemURL}``, ``Question{MessageType,
  SenderID, RecipientID, Subject, Body, MessageID}``, ``Response[]`` (texto),
  ``MessageStatus`` Answered | Unanswered, ``CreationDate``, ``LastModifiedDate``.
- ``AddMemberMessageRTQ`` (responder a la pregunta): ``ItemID`` +
  ``MemberMessage{Body, ParentMessageID, RecipientID, DisplayToPublic}``.
  **No confirmado** hasta el primer envío real.

Autenticación: el mismo token OAuth de usuario, en ``X-EBAY-API-IAF-TOKEN``
(ya usado con GeteBayDetails el 04/11/2026). Sitio 186 = España.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

import httpx

from src.chats.errores import ChatConectorError
from src.chats.modelo import fecha_iso

URL = "https://api.ebay.com/ws/api.dll"
NS = "{urn:ebay:apis:eBLBaseComponents}"
SITIO_ES = "186"
COMPATIBILIDAD = "1349"
_POR_PAGINA = 100
_MAX_PAGINAS = 10
_TIMEOUT = 60.0


@dataclass
class Pregunta:
    message_id: str
    item_id: str
    titulo: str
    url: str
    remitente: str
    texto: str
    respuestas: list[str] = field(default_factory=list)
    respondida: bool = False
    creada: datetime | None = None
    modificada: datetime | None = None


def _iso(fecha: datetime) -> str:
    return fecha.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _txt(nodo: ET.Element | None, ruta: str) -> str:
    """Texto de ``ruta`` («A/B/C», sin espacio de nombres) bajo ``nodo``."""
    if nodo is None:
        return ""
    hallado = nodo.find("/".join(f"{NS}{p}" for p in ruta.split("/")))
    return (hallado.text or "").strip() if hallado is not None else ""


def llamar(cli: httpx.Client, token: str, nombre: str, cuerpo: str) -> ET.Element:
    xml = (f'<?xml version="1.0" encoding="utf-8"?><{nombre}Request '
           f'xmlns="urn:ebay:apis:eBLBaseComponents">{cuerpo}</{nombre}Request>')
    try:
        r = cli.post(URL, content=xml.encode("utf-8"), timeout=_TIMEOUT, headers={
            "X-EBAY-API-IAF-TOKEN": token, "X-EBAY-API-CALL-NAME": nombre,
            "X-EBAY-API-SITEID": SITIO_ES, "X-EBAY-API-COMPATIBILITY-LEVEL": COMPATIBILIDAD,
            "Content-Type": "text/xml"})
    except httpx.HTTPError as e:
        raise ChatConectorError(f"eBay (Trading): error de red en {nombre}: {e}") from None
    try:
        raiz = ET.fromstring(r.content)
    except ET.ParseError:
        raise ChatConectorError(f"eBay (Trading): respuesta no válida en {nombre} "
                                f"(HTTP {r.status_code}).") from None
    if _txt(raiz, "Ack") not in ("Success", "Warning"):
        motivo = _txt(raiz, "Errors/LongMessage") or _txt(raiz, "Errors/ShortMessage")
        raise ChatConectorError(f"eBay (Trading): {nombre} ha fallado: "
                                f"{motivo or r.status_code}")
    return raiz


def _pregunta(ex: ET.Element) -> Pregunta | None:
    q = ex.find(f"{NS}Question")
    mid = _txt(q, "MessageID")
    if not mid:
        return None
    return Pregunta(
        message_id=mid,
        item_id=_txt(ex, "Item/ItemID"),
        titulo=_txt(ex, "Item/Title"),
        url=_txt(ex, "Item/ListingDetails/ViewItemURL"),
        remitente=_txt(q, "SenderID"),
        texto=_txt(q, "Body"),
        respuestas=[(r.text or "").strip() for r in ex.findall(f"{NS}Response") if r.text],
        respondida=_txt(ex, "MessageStatus") == "Answered",
        creada=fecha_iso(_txt(ex, "CreationDate")),
        modificada=fecha_iso(_txt(ex, "LastModifiedDate")),
    )


def preguntas(cli: httpx.Client, token: str, desde: datetime, hasta: datetime | None = None,
              item_id: str = "") -> list[Pregunta]:
    hasta = hasta or datetime.now(timezone.utc)
    salida: list[Pregunta] = []
    for pagina in range(1, _MAX_PAGINAS + 1):
        cuerpo = (f"<ItemID>{escape(item_id)}</ItemID>" if item_id else "") + (
            "<MailMessageType>All</MailMessageType>"
            f"<StartCreationTime>{_iso(desde)}</StartCreationTime>"
            f"<EndCreationTime>{_iso(hasta)}</EndCreationTime>"
            f"<Pagination><EntriesPerPage>{_POR_PAGINA}</EntriesPerPage>"
            f"<PageNumber>{pagina}</PageNumber></Pagination>")
        raiz = llamar(cli, token, "GetMemberMessages", cuerpo)
        for ex in raiz.iter(f"{NS}MemberMessageExchange"):
            p = _pregunta(ex)
            if p:
                salida.append(p)
        if _txt(raiz, "HasMoreItems") != "true":
            break
    return salida


def pregunta(cli: httpx.Client, token: str, item_id: str, message_id: str,
             creada: datetime | None) -> Pregunta | None:
    """La pregunta concreta, con sus respuestas al día."""
    ahora = datetime.now(timezone.utc)
    desde = (creada or ahora - timedelta(days=30)) - timedelta(minutes=5)
    for p in preguntas(cli, token, desde, ahora, item_id=item_id):
        if p.message_id == message_id:
            return p
    return None


def responder(cli: httpx.Client, token: str, item_id: str, message_id: str,
              destinatario: str, texto: str) -> None:
    cuerpo = (f"<ItemID>{escape(item_id)}</ItemID><MemberMessage>"
              f"<Body>{escape(texto)}</Body><DisplayToPublic>false</DisplayToPublic>"
              f"<ParentMessageID>{escape(message_id)}</ParentMessageID>"
              f"<RecipientID>{escape(destinatario)}</RecipientID></MemberMessage>")
    llamar(cli, token, "AddMemberMessageRTQ", cuerpo)
