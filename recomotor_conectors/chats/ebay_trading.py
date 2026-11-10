"""eBay Trading API (XML): buzón de mensajes con compradores.

Decisión del usuario 07/11/2026: eBay SOLO por la Trading API. La Commerce
Message API (REST) devolvía datos parados: su conversación más nueva era de las
01:16 UTC, el total no cambiaba en todo el día y no tenía una pregunta de prueba
de las 16:32 UTC que la Trading API sí tenía.

Comprobado de verdad (solo lectura, 07/11/2026):

- ``GetMyMessages`` ``DetailLevel=ReturnHeaders`` + ``FolderID`` (0 = recibidos,
  1 = enviados) + ``StartTime``/``EndTime``: cabeceras ``Message{MessageID,
  ExternalMessageID, Sender, SendToName, RecipientUserID, ItemID, ItemTitle,
  ReceiveDate, MessageType, Replied, ResponseDetails/ResponseEnabled, Read}``.
  Los avisos de eBay vienen con ``Sender`` = «eBay» y se descartan. 14 días = 428
  cabeceras en una sola llamada.
- ``GetMyMessages`` ``DetailLevel=ReturnMessages`` + ``MessageIDs`` (hasta 10):
  el cuerpo en ``Text`` es el correo HTML entero (~28 KB); lo escrito por la
  persona está en el elemento ``id="UserInputtedText"`` (entrantes y enviados).
- ``ExternalMessageID`` del recibido = ``MessageID`` de la pregunta en
  ``GetMemberMessages`` = el ``ParentMessageID`` para responder.
- ``AddMemberMessageRTQ`` (responder): ``ItemID`` + ``MemberMessage{Body,
  ParentMessageID, RecipientID, DisplayToPublic, MessageMedia}``. Confirmado
  de verdad 07/11/2026 (texto, y también solo imagen con «📷»): llegó al
  comprador de prueba (cuny-53). Sin texto falla: «El mensaje no tiene texto».

Autenticación: el token OAuth de usuario de siempre, en ``X-EBAY-API-IAF-TOKEN``.
Sitio 186 = España.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from xml.sax.saxutils import escape

import httpx

from recomotor_conectors.chats.errores import ChatConectorError
from recomotor_conectors.chats.modelo import Adjunto, fecha_iso, tipo_adjunto

URL = "https://api.ebay.com/ws/api.dll"
NS = "{urn:ebay:apis:eBLBaseComponents}"
SITIO_ES = "186"
COMPATIBILIDAD = "1349"
RECIBIDOS, ENVIADOS = "0", "1"
REMITENTE_EBAY = "eBay"
_POR_DETALLE = 10             # máximo de MessageIDs por llamada
_TIMEOUT = 90.0


@dataclass
class Cabecera:
    message_id: str           # id interno del buzón (para pedir el detalle)
    externo: str              # ExternalMessageID (ParentMessageID para responder)
    entrante: bool            # True = del comprador; False = nuestro (enviados)
    comprador: str
    item_id: str
    titulo: str
    fecha: datetime
    tipo: str
    respondido: bool          # «Replied» de eBay (solo tiene sentido en recibidos)
    se_puede_responder: bool
    leido: bool = False       # «Read» de eBay: alguien lo abrió (web de eBay o API)


class _TextoUsuario(HTMLParser):
    """Texto del elemento ``id="UserInputtedText"`` del HTML del mensaje (lo que
    escribió la persona, sin la plantilla de correo de eBay)."""

    _VACIOS = {"br", "img", "hr", "meta", "input", "link"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.profundidad = 0
        self.partes: list[str] = []

    def handle_starttag(self, tag, attrs):
        if self.profundidad:
            if tag == "br":
                self.partes.append("\n")
            elif tag not in self._VACIOS:
                self.profundidad += 1
                if tag in ("p", "div"):
                    self.partes.append("\n")
        elif dict(attrs).get("id") == "UserInputtedText" and tag not in self._VACIOS:
            self.profundidad = 1

    def handle_endtag(self, tag):
        if self.profundidad and tag not in self._VACIOS:
            self.profundidad -= 1

    def handle_data(self, data):
        if self.profundidad:
            self.partes.append(data)


def texto_de_html(html: str) -> str:
    p = _TextoUsuario()
    try:
        p.feed(html or "")
    except Exception:  # noqa: BLE001 — HTML raro: mejor vacío que reventar
        return ""
    lineas = [" ".join(x.split()) for x in "".join(p.partes).splitlines()]
    return "\n".join(x for x in lineas if x).strip()


def iso(fecha: datetime) -> str:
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
        raise ChatConectorError(f"eBay: error de red en {nombre}: {e}") from None
    try:
        raiz = ET.fromstring(r.content)
    except ET.ParseError:
        raise ChatConectorError(f"eBay: respuesta no válida en {nombre} "
                                f"(HTTP {r.status_code}).") from None
    if _txt(raiz, "Ack") not in ("Success", "Warning"):
        motivo = _txt(raiz, "Errors/LongMessage") or _txt(raiz, "Errors/ShortMessage")
        raise ChatConectorError(f"eBay: {nombre} ha fallado: {motivo or r.status_code}")
    return raiz


def cabeceras(cli: httpx.Client, token: str, carpeta: str, desde: datetime,
              hasta: datetime) -> list[Cabecera]:
    raiz = llamar(cli, token, "GetMyMessages",
                  f"<DetailLevel>ReturnHeaders</DetailLevel><FolderID>{carpeta}</FolderID>"
                  f"<StartTime>{iso(desde)}</StartTime><EndTime>{iso(hasta)}</EndTime>")
    entrante = carpeta == RECIBIDOS
    salida = []
    for m in raiz.iter(f"{NS}Message"):
        emisor = _txt(m, "Sender")
        fecha = fecha_iso(_txt(m, "ReceiveDate"))
        if emisor == REMITENTE_EBAY or not _txt(m, "MessageID") or fecha is None:
            continue
        comprador = emisor if entrante else (_txt(m, "SendToName") or
                                             _txt(m, "RecipientUserID"))
        salida.append(Cabecera(
            message_id=_txt(m, "MessageID"), externo=_txt(m, "ExternalMessageID"),
            entrante=entrante, comprador=comprador, item_id=_txt(m, "ItemID"),
            titulo=_txt(m, "ItemTitle"), fecha=fecha, tipo=_txt(m, "MessageType"),
            respondido=_txt(m, "Replied") == "true",
            se_puede_responder=_txt(m, "ResponseDetails/ResponseEnabled") == "true",
            leido=_txt(m, "Read") == "true"))
    return salida


def detalles(cli: httpx.Client, token: str, ids: list[str]) -> dict[str, tuple[str, list[Adjunto]]]:
    """``MessageID`` → (texto escrito por la persona, adjuntos). Los adjuntos van en
    ``MessageMedia{MediaName, MediaURL}`` (visto de verdad 07/11/2026); las
    imágenes del HTML son píxeles de publicidad y no cuentan."""
    salida: dict[str, tuple[str, list[Adjunto]]] = {}
    for i in range(0, len(ids), _POR_DETALLE):
        lote = "".join(f"<MessageID>{escape(x)}</MessageID>" for x in ids[i:i + _POR_DETALLE])
        raiz = llamar(cli, token, "GetMyMessages",
                      f"<DetailLevel>ReturnMessages</DetailLevel><MessageIDs>{lote}</MessageIDs>")
        for m in raiz.iter(f"{NS}Message"):
            adjuntos = []
            for media in m.iter(f"{NS}MessageMedia"):
                url, nombre = _txt(media, "MediaURL"), _txt(media, "MediaName")
                if url:
                    adjuntos.append(Adjunto(tipo_adjunto("", nombre or url), url, nombre))
            salida[_txt(m, "MessageID")] = (texto_de_html(_txt(m, "Text")), adjuntos)
    return salida


MAX_IMAGENES = 5                       # MessageMedia por mensaje
MAX_BYTES_IMAGEN = 12 * 1024 * 1024    # límite de eBay Picture Services
EXTENSIONES_IMAGEN = (".jpg", ".jpeg", ".png", ".gif", ".webp")


URL_MEDIA = "https://apim.ebay.com/commerce/media/v1_beta/image/create_image_from_file"
_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
         ".gif": "image/gif", ".webp": "image/webp"}


def subir_imagen(cli: httpx.Client, token: str, ruta: Path) -> str:
    """Sube la imagen a eBay Picture Services con la **Media API** (REST, el mismo
    token OAuth): ``POST create_image_from_file`` multipart con el campo ``image``.

    Visto de verdad 07/11/2026: ``UploadSiteHostedPictures`` de la Trading API ya
    no existe (HTTP 404 «Resource not found», también con XML simple); la
    Media API responde 201 con ``{imageUrl, maxDimensionImageUrl,
    expirationDate}`` (i.ebayimg.com, caduca a los 30 días)."""
    datos = ruta.read_bytes()
    if len(datos) > MAX_BYTES_IMAGEN:
        raise ValueError(f"{ruta.name} pasa de 12 MB.")
    try:
        r = cli.post(URL_MEDIA, timeout=_TIMEOUT, headers={"Authorization": f"Bearer {token}"},
                     files={"image": (ruta.name, datos,
                                      _MIME.get(ruta.suffix.lower(), "application/octet-stream"))})
    except httpx.HTTPError as e:
        raise ChatConectorError(f"eBay: error de red subiendo {ruta.name}: {e}") from None
    try:
        datos_r = r.json() if r.content else {}
    except ValueError:
        datos_r = {}
    url = str(datos_r.get("maxDimensionImageUrl") or datos_r.get("imageUrl") or "")
    if r.status_code not in (200, 201) or not url:
        errores = datos_r.get("errors") or [{}]
        motivo = errores[0].get("longMessage") or errores[0].get("message") or r.status_code
        raise ChatConectorError(f"eBay: no se ha podido subir {ruta.name}: {motivo}")
    return url


def responder(cli: httpx.Client, token: str, item_id: str, padre: str,
              destinatario: str, texto: str,
              imagenes: list[tuple[str, str]] = ()) -> None:
    """``imagenes`` = [(url en eBay, nombre)]; van en ``MessageMedia`` (máx. 5;
    confirmado de verdad 07/11/2026)."""
    media = "".join(f"<MessageMedia><MediaURL>{escape(u)}</MediaURL>"
                    f"<MediaName>{escape(n[:100])}</MediaName></MessageMedia>"
                    for u, n in list(imagenes)[:MAX_IMAGENES])
    cuerpo = (f"<ItemID>{escape(item_id)}</ItemID><MemberMessage>"
              f"<Body>{escape(texto)}</Body><DisplayToPublic>false</DisplayToPublic>"
              f"<ParentMessageID>{escape(padre)}</ParentMessageID>"
              f"<RecipientID>{escape(destinatario)}</RecipientID>{media}</MemberMessage>")
    llamar(cli, token, "AddMemberMessageRTQ", cuerpo)


# --- Ofertas (Best Offer) ---------------------------------------------------------
# Visto de verdad (solo lectura, 08/11/2026): ``GetBestOffers`` con
# ``DetailLevel=ReturnAll`` devuelve SOLO las activas (aviso 21916936 si se pide
# otra cosa): ``ItemBestOffersArray/ItemBestOffers{BestOfferArray/BestOffer{
# BestOfferID, ExpirationTime, Buyer{UserID, …}, Price@currencyID, Status «Pending»,
# Quantity, BestOfferCodeType «BuyerBestOffer»}, Item{ItemID, Title,
# BuyItNowPrice@currencyID}}``. No trae la fecha de la oferta: dura 48 h, así que
# se calcula desde la caducidad. Las libras salen en GBP (anuncios de eBay UK).
# Responder = ``RespondToBestOffer`` (Accept / Decline / Counter), sin probar aún.

DURACION_OFERTA = timedelta(hours=48)
ACCIONES_OFERTA = {"accept": "Accept", "reject": "Decline", "counter": "Counter"}
_MAX_PAGINAS = 10


@dataclass
class Oferta:
    id: str
    item_id: str
    titulo: str
    comprador: str
    precio: float
    moneda: str
    estado: str               # «Pending» (solo llegan las activas)
    caduca: datetime | None
    cantidad: int = 1
    mensaje: str = ""         # BuyerMessage, si el comprador escribió algo
    precio_anuncio: float | None = None
    contraoferta: bool = False   # BestOfferCodeType = BuyerCounterOffer

    @property
    def fecha(self) -> datetime:
        return (self.caduca - DURACION_OFERTA) if self.caduca else datetime.now(timezone.utc)


def _importe(nodo: ET.Element | None, ruta: str) -> tuple[float | None, str]:
    if nodo is None:
        return None, ""
    hallado = nodo.find("/".join(f"{NS}{p}" for p in ruta.split("/")))
    if hallado is None or not (hallado.text or "").strip():
        return None, ""
    try:
        return float(hallado.text), hallado.get("currencyID") or ""
    except ValueError:
        return None, hallado.get("currencyID") or ""


def ofertas(cli: httpx.Client, token: str, item_id: str = "") -> list[Oferta]:
    """Ofertas activas de los compradores (todas o solo las de ``item_id``)."""
    salida: list[Oferta] = []
    for pagina in range(1, _MAX_PAGINAS + 1):
        filtro = f"<ItemID>{escape(item_id)}</ItemID>" if item_id else ""
        raiz = llamar(cli, token, "GetBestOffers",
                      f"{filtro}<DetailLevel>ReturnAll</DetailLevel>"
                      f"<Pagination><EntriesPerPage>200</EntriesPerPage>"
                      f"<PageNumber>{pagina}</PageNumber></Pagination>")
        # Con ItemID la respuesta es plana: BestOfferArray + Item en la raíz (visto
        # de verdad 08/11/2026); sin él, un ItemBestOffers por anuncio.
        grupos = list(raiz.iter(f"{NS}ItemBestOffers")) or [raiz]
        for grupo in grupos:
            item = grupo.find(f"{NS}Item")
            anuncio, _ = _importe(item, "BuyItNowPrice")
            for o in grupo.iter(f"{NS}BestOffer"):
                precio, moneda = _importe(o, "Price")
                if not _txt(o, "BestOfferID") or precio is None:
                    continue
                try:
                    cantidad = int(_txt(o, "Quantity") or 1)
                except ValueError:
                    cantidad = 1
                salida.append(Oferta(
                    id=_txt(o, "BestOfferID"), item_id=_txt(item, "ItemID") or item_id,
                    titulo=_txt(item, "Title"), comprador=_txt(o, "Buyer/UserID"),
                    precio=precio, moneda=moneda or "EUR", estado=_txt(o, "Status"),
                    caduca=fecha_iso(_txt(o, "ExpirationTime")), cantidad=cantidad,
                    mensaje=_txt(o, "BuyerMessage"), precio_anuncio=anuncio,
                    contraoferta=_txt(o, "BestOfferCodeType") == "BuyerCounterOffer"))
        try:
            total = int(_txt(raiz, "PaginationResult/TotalNumberOfPages") or 1)
        except ValueError:
            total = 1
        if pagina >= total:
            break
    return salida


def responder_oferta(cli: httpx.Client, token: str, item_id: str, oferta_id: str,
                     accion: str, *, precio: float | None = None, moneda: str = "EUR",
                     cantidad: int = 1, mensaje: str = "") -> None:
    """``accion`` = accept | reject | counter (``precio`` en la moneda del anuncio)."""
    if accion not in ACCIONES_OFERTA:
        raise ValueError(f"Acción de oferta no válida: {accion}")
    cuerpo = (f"<ItemID>{escape(item_id)}</ItemID><BestOfferID>{escape(oferta_id)}</BestOfferID>"
              f"<Action>{ACCIONES_OFERTA[accion]}</Action>")
    if accion == "counter":
        if not precio or precio <= 0:
            raise ValueError("Falta el precio de la contraoferta.")
        cuerpo += (f'<CounterOfferPrice currencyID="{escape(moneda)}">{precio:.2f}'
                   f"</CounterOfferPrice><CounterOfferQuantity>{cantidad}</CounterOfferQuantity>")
    if mensaje:
        cuerpo += f"<SellerResponse>{escape(mensaje[:250])}</SellerResponse>"
    llamar(cli, token, "RespondToBestOffer", cuerpo)


# --- Pedido de un comprador (para buscar la venta en VO) ---------------------------
# Visto de verdad 08/11/2026: ``GetItemTransactions`` (ItemID + NumberOfDays ≤ 30)
# → ``Transaction{Buyer/UserID, ExtendedOrderID «11-15317-90214», …}``; ese número
# es el ``codigo_pedido`` de la venta en VO (plataforma 4).

DIAS_PEDIDO = 120            # hasta dónde se busca el pedido hacia atrás
_VENTANA_PEDIDO = timedelta(days=30)


def pedido_de(cli: httpx.Client, token: str, item_id: str, comprador: str,
              ahora: datetime | None = None) -> str:
    """Número de pedido de eBay más reciente de ``comprador`` en ``item_id`` ('' si no)."""
    ahora = ahora or datetime.now(timezone.utc)
    hasta = ahora
    while hasta > ahora - timedelta(days=DIAS_PEDIDO):
        desde = hasta - _VENTANA_PEDIDO
        raiz = llamar(cli, token, "GetItemTransactions",
                      f"<ItemID>{escape(item_id)}</ItemID><ModTimeFrom>{iso(desde)}</ModTimeFrom>"
                      f"<ModTimeTo>{iso(hasta)}</ModTimeTo>")
        hallados = [(_txt(t, "CreatedDate"),
                     _txt(t, "ExtendedOrderID") or _txt(t, "ContainingOrder/OrderID"))
                    for t in raiz.iter(f"{NS}Transaction")
                    if _txt(t, "Buyer/UserID").lower() == comprador.lower()]
        hallados = [h for h in hallados if h[1]]
        if hallados:
            return max(hallados)[1]
        hasta = desde
    return ""
