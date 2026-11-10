"""Chats de eBay: solo la Trading API (``ebay_trading``).

Decisión del usuario 07/11/2026 (la Commerce Message API REST daba datos
parados; ver ``ebay_trading``).

- Conversación = comprador + anuncio (los mensajes sin anuncio van juntos por
  comprador). Se arma con las cabeceras de recibidos y enviados.
- Pendiente = el último mensaje es del comprador y eBay no lo marca como
  respondido (``Replied``) ni leído (``Read``).
- Responder = ``AddMemberMessageRTQ`` al último mensaje del comprador.
- Ofertas (Best Offer, 08/11/2026): las activas (``GetBestOffers``) van en la
  conversación comprador + anuncio (o crean una si no hay mensajes) y la dejan
  pendiente. Aceptar / rechazar / contraoferta = ``RespondToBestOffer``.
- Factura: el pedido del comprador en ese anuncio (``GetItemTransactions``) es el
  ``codigo_pedido`` de la venta en VO.

Credenciales: las de siempre (``cred_ebay.json``); el token ya sirve para la
Trading API.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

import recomotor_conectors.marketplaces.ebay.client as eb
from recomotor_conectors.chats import ebay_trading as et
from recomotor_conectors.chats.errores import ChatConectorError, SinCredencialesChatError
from recomotor_conectors.chats.modelo import (
    ENTRANTE,
    IMAGEN,
    SALIENTE,
    VIA_API,
    Adjunto,
    Capacidades,
    Conversacion,
    Mensaje,
)

MAX_TEXTO = 2000              # límite de la web de eBay para un mensaje
VENTANA_DIAS = 14            # conversaciones con actividad en estos días
HILO_DIAS = 30                # lo que se lee al abrir una conversación
URL_ANUNCIO = "https://www.ebay.es/itm/{}"
URL_MENSAJES = "https://www.ebay.es/cnt/ViewMessage"
TEXTO_SOLO_IMAGEN = "📷"     # eBay no acepta mensajes sin texto


def clave_conversacion(comprador: str, item_id: str) -> str:
    return f"{comprador}|{item_id}"


def _agrupar(cabs: list[et.Cabecera]) -> dict[str, list[et.Cabecera]]:
    grupos: dict[str, list[et.Cabecera]] = {}
    for c in cabs:
        if c.comprador:
            grupos.setdefault(clave_conversacion(c.comprador, c.item_id), []).append(c)
    for lista in grupos.values():
        lista.sort(key=lambda c: c.fecha)
    return grupos


def _resumen(detalle) -> str:
    """Texto para la lista: el escrito o, si solo hay adjuntos, «[imagen]»…"""
    if not detalle:
        return ""
    texto, adjuntos = detalle
    return texto or " ".join(f"[{a.tipo}]" for a in adjuntos)


def _dinero(valor: float | None, moneda: str = "EUR") -> str:
    if valor is None:
        return ""
    simbolo = {"EUR": "€", "GBP": "£", "USD": "$"}.get(moneda, moneda)
    texto = f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{texto} {simbolo}"


def texto_oferta(o: et.Oferta) -> str:
    anuncio = (f" (anuncio: {_dinero(o.precio_anuncio, o.moneda)})"
               if o.precio_anuncio is not None else "")
    cantidad = f" × {o.cantidad}" if o.cantidad > 1 else ""
    quien = "Contraoferta del comprador" if o.contraoferta else "El comprador envió una oferta"
    caduca = (f" Caduca el {o.caduca.astimezone().strftime('%d/%m %H:%M')}."
              if o.caduca else "")
    return f"💶 {quien}: {_dinero(o.precio, o.moneda)}{cantidad}{anuncio}.{caduca}"


def mensajes_oferta(o: et.Oferta) -> list[Mensaje]:
    """La oferta (en castellano, sin traducir) y, si escribió algo, su mensaje."""
    salida = [Mensaje(id_externo=f"oferta-{o.id}", direccion=ENTRANTE, texto=texto_oferta(o),
                      fecha=o.fecha, autor=o.comprador, idioma="ES",
                      original={"negotiation_id": o.id, "oferta_moneda": o.moneda,
                                "oferta_precio": o.precio, "oferta_cantidad": o.cantidad})]
    if o.mensaje:
        salida.append(Mensaje(id_externo=f"oferta-{o.id}-texto", direccion=ENTRANTE,
                              texto=o.mensaje, fecha=o.fecha, autor=o.comprador))
    return salida


def _pendiente(cabs: list[et.Cabecera]) -> bool:
    """El último es del comprador, sin responder y SIN LEER. Leído = no pendiente
    (decisión del usuario 07/11/2026: suelen ser «ok», «gracias»…)."""
    ultimo = cabs[-1]
    return ultimo.entrante and not ultimo.respondido and not ultimo.leido


class ConectorEbay:
    clave = "ebay"
    nombre = "eBay"
    capacidades = Capacidades(leer=True, responder=True, via=VIA_API, adjuntos=(IMAGEN,))
    # Cada consulta reevalúa TODO lo de los últimos días: «Replied»/«Read» cambian sin
    # que llegue ningún mensaje nuevo (fallo real 07/11/2026: los leídos seguían
    # como pendientes). Lo que ya no viene (más antiguo) sale de la bandeja.
    instantanea = True

    def __init__(self, sesion: eb.SesionEbay | None = None) -> None:
        try:
            self._sesion = sesion or eb.SesionEbay()
        except eb.SinCredencialesEbayError as e:
            raise SinCredencialesChatError(str(e)) from None
        # Las de eBay que ya hay en la caché (las pone el servicio): para no volver a
        # pedir el texto de un último mensaje que no ha cambiado.
        self.conocidas: list[Conversacion] = []

    def _token(self, cli: httpx.Client) -> str:
        try:
            return self._sesion.token(cli)
        except eb.EbayError as e:
            raise ChatConectorError(str(e)) from None

    def _cabeceras(self, cli: httpx.Client, desde: datetime) -> list[et.Cabecera]:
        token, ahora = self._token(cli), datetime.now(timezone.utc)
        return (et.cabeceras(cli, token, et.RECIBIDOS, desde, ahora)
                + et.cabeceras(cli, token, et.ENVIADOS, desde, ahora))

    # --- Lectura --------------------------------------------------------------
    def conversaciones(self, cli: httpx.Client, desde: datetime | None) -> list[Conversacion]:
        # ``desde`` no se usa: siempre la ventana entera (ver ``instantanea``).
        inicio = datetime.now(timezone.utc) - timedelta(days=VENTANA_DIAS)
        grupos = _agrupar(self._cabeceras(cli, inicio))
        ofertas = self._ofertas(cli)
        if not grupos and not ofertas:
            return []
        textos = {c.extra.get("ultimo_id"): c.ultimo_texto for c in self.conocidas
                  if c.extra.get("ultimo_id") and c.ultimo_texto}
        faltan = [g[-1].message_id for g in grupos.values() if g[-1].message_id not in textos]
        if faltan:
            det = et.detalles(cli, self._token(cli), faltan)
            textos.update({i: _resumen(det.get(i)) for i in faltan})
        convs = {clave: self._conv(clave, cabs, textos.get(cabs[-1].message_id, ""))
                 for clave, cabs in grupos.items()}
        for clave, lista in ofertas.items():
            convs[clave] = self._con_ofertas(convs.get(clave), clave, lista)
        return list(convs.values())

    def _ofertas(self, cli: httpx.Client, item_id: str = "") -> dict[str, list[et.Oferta]]:
        """Ofertas activas por conversación. Si eBay falla, los chats siguen."""
        try:
            lista = et.ofertas(cli, self._token(cli), item_id)
        except ChatConectorError:
            return {}
        grupos: dict[str, list[et.Oferta]] = {}
        for o in sorted(lista, key=lambda o: o.fecha):
            if o.comprador:
                grupos.setdefault(clave_conversacion(o.comprador, o.item_id), []).append(o)
        return grupos

    def _con_ofertas(self, conv: Conversacion | None, clave: str,
                     ofertas: list[et.Oferta]) -> Conversacion:
        """Una oferta activa deja la conversación pendiente (hay que responderla)."""
        ultima = ofertas[-1]
        if conv is None:
            conv = Conversacion(
                plataforma=self.clave, id_externo=clave, cliente=ultima.comprador,
                referencia=f"Anuncio {ultima.item_id}"
                + (f" · {ultima.titulo[:60]}" if ultima.titulo else ""),
                fecha_ultimo=ultima.fecha, ultimo_texto="", ultima_direccion=ENTRANTE,
                url_portal=URL_ANUNCIO.format(ultima.item_id),
                extra={"comprador": ultima.comprador, "anuncio": ultima.item_id})
        conv.ultima_direccion = ENTRANTE
        conv.no_leidos = max(conv.no_leidos, 1)
        conv.estado_plataforma = "Oferta pendiente"
        conv.ultimo_texto = texto_oferta(ultima)
        if conv.fecha_ultimo is None or ultima.fecha > conv.fecha_ultimo:
            conv.fecha_ultimo = ultima.fecha
        conv.extra["ofertas"] = [o.id for o in ofertas]
        return conv

    def _conv(self, clave: str, cabs: list[et.Cabecera], ultimo_texto: str) -> Conversacion:
        ultimo = cabs[-1]
        item = next((c.item_id for c in cabs if c.item_id), "")
        titulo = next((c.titulo for c in reversed(cabs) if c.titulo), "")
        conv = Conversacion(
            plataforma=self.clave, id_externo=clave, cliente=ultimo.comprador,
            referencia=(f"Anuncio {item}" + (f" · {titulo[:60]}" if titulo else "")) if item
            else "",
            fecha_ultimo=ultimo.fecha, ultimo_texto=ultimo_texto,
            ultima_direccion=ENTRANTE if _pendiente(cabs) else SALIENTE,
            no_leidos=1 if _pendiente(cabs) else 0,
            estado_plataforma="Sin responder" if _pendiente(cabs) else "Respondida",
            url_portal=URL_ANUNCIO.format(item) if item else URL_MENSAJES,
            extra={"comprador": ultimo.comprador, "anuncio": item,
                   "ultimo_id": ultimo.message_id})
        self._recordar_padre(conv, cabs)
        return conv

    @staticmethod
    def _recordar_padre(conv: Conversacion, cabs: list[et.Cabecera]) -> None:
        """Último mensaje del comprador al que se puede responder (ParentMessageID)."""
        for c in reversed(cabs):
            if c.entrante and c.externo:
                conv.extra["responder_a"] = c.externo
                conv.extra["se_puede_responder"] = c.se_puede_responder
                return

    def mensajes(self, cli: httpx.Client, conv: Conversacion) -> list[Mensaje]:
        desde = datetime.now(timezone.utc) - timedelta(days=HILO_DIAS)
        cabs = _agrupar(self._cabeceras(cli, desde)).get(conv.id_externo, [])
        item = str(conv.extra.get("anuncio") or "")
        ofertas = self._ofertas(cli, item).get(conv.id_externo, []) if item else []
        salida = [m for o in ofertas for m in mensajes_oferta(o)]
        if not cabs:
            return salida
        self._recordar_padre(conv, cabs)
        det = et.detalles(cli, self._token(cli), [c.message_id for c in cabs])
        for c in cabs:
            texto, adjuntos = det.get(c.message_id, ("", []))
            salida.append(Mensaje(id_externo=c.message_id,
                                  direccion=ENTRANTE if c.entrante else SALIENTE,
                                  texto=texto, fecha=c.fecha,
                                  autor=c.comprador if c.entrante else "", adjuntos=adjuntos))
        return sorted(salida, key=lambda m: m.fecha)

    # --- Ofertas y pedido ---------------------------------------------------------
    def responder_oferta(self, cli: httpx.Client, conv: Conversacion, oferta_id: str,
                         accion: str, *, precio: float | None = None, moneda: str = "EUR",
                         cantidad: int = 1) -> None:
        item = str(conv.extra.get("anuncio") or "")
        if not item:
            raise ChatConectorError("eBay: esta conversación no va ligada a un anuncio.")
        et.responder_oferta(cli, self._token(cli), item, oferta_id, accion,
                            precio=precio, moneda=moneda, cantidad=cantidad)

    def pedido(self, cli: httpx.Client, conv: Conversacion) -> str:
        """Número de pedido de eBay del comprador en este anuncio (= VO codigo_pedido)."""
        if conv.extra.get("pedido"):
            return str(conv.extra["pedido"])
        item = str(conv.extra.get("anuncio") or "")
        comprador = str(conv.extra.get("comprador") or conv.cliente)
        if not item:
            raise ChatConectorError("eBay: esta conversación no va ligada a un anuncio.")
        pedido = et.pedido_de(cli, self._token(cli), item, comprador)
        if not pedido:
            raise ChatConectorError(f"eBay: {comprador} no tiene ningún pedido de este "
                                    f"anuncio en los últimos {et.DIAS_PEDIDO} días.")
        conv.extra["pedido"] = pedido
        return pedido

    # --- Escritura ------------------------------------------------------------
    def responder(self, cli: httpx.Client, conv: Conversacion, texto: str,
                  adjuntos: list[Path] | None = None) -> Mensaje:
        adjuntos = list(adjuntos or [])
        if len(adjuntos) > et.MAX_IMAGENES:
            raise ValueError(f"eBay admite como mucho {et.MAX_IMAGENES} imágenes por mensaje.")
        for ruta in adjuntos:
            if ruta.suffix.lower() not in et.EXTENSIONES_IMAGEN:
                raise ValueError(f"{ruta.name}: eBay solo admite imágenes "
                                 f"({', '.join(et.EXTENSIONES_IMAGEN)}).")
            if not ruta.is_file():
                raise ValueError(f"No se encuentra {ruta}.")
        texto = (texto or "").strip()
        if not texto and not adjuntos:   # solo imágenes, sin texto: vale (como en la web)
            raise ValueError("El mensaje está vacío.")
        if len(texto) > MAX_TEXTO:
            raise ValueError(f"eBay admite como mucho {MAX_TEXTO} caracteres "
                             f"(este tiene {len(texto)}).")
        padre = str(conv.extra.get("responder_a") or "")
        item = str(conv.extra.get("anuncio") or "")
        comprador = str(conv.extra.get("comprador") or conv.cliente)
        if not padre:
            raise ChatConectorError("eBay: no hay ningún mensaje del comprador al que "
                                    "responder en los últimos 30 días. Ábrelo en eBay.")
        if not item:
            raise ChatConectorError("eBay: este mensaje no va ligado a un anuncio; "
                                    "respóndelo desde la web de eBay.")
        token = self._token(cli)
        # Primero las imágenes a eBay Picture Services; si una falla, no se envía nada.
        subidas = [(et.subir_imagen(cli, token, r), r) for r in adjuntos]
        # Solo imágenes: AddMemberMessageRTQ exige texto («El mensaje no tiene texto»,
        # visto de verdad 07/11/2026); se pone «📷» (decisión del usuario).
        if not texto:
            texto = TEXTO_SOLO_IMAGEN
        et.responder(cli, token, item, padre, comprador, texto,
                     [(url, r.name) for url, r in subidas])
        ahora = datetime.now(timezone.utc)
        # Id provisional: al volver a leer el hilo llega el real (desde «enviados»)
        # y este se descarta (``fusionar_mensajes``).
        return Mensaje(f"local-{ahora.timestamp():.0f}", SALIENTE, texto, ahora,
                       autor="VOTools",
                       adjuntos=[Adjunto(IMAGEN, url, r.name, local=str(r)) for url, r in subidas])
