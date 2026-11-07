"""Chats de eBay: API oficial Commerce Message v1 (REST, OAuth).

Documentación (OpenAPI oficial, leída 07/11/2026):
https://developer.ebay.com/develop/api/spec/message_api.json

- ``GET /conversation?conversation_type=FROM_MEMBERS&start_time=…&limit≤50&offset``
  → ``{conversations[{conversationId, conversationStatus, createdDate,
  latestMessage{messageId, messageBody, createdDate, readStatus,
  senderUsername, recipientUsername}, referenceId, referenceType, unreadCount}],
  total, next}``.
- ``GET /conversation/{id}?conversation_type=FROM_MEMBERS&limit≤50&offset``
  → ``{messages[…], total, conversationTitle}``.
- ``POST /send_message {conversationId, messageText ≤ 2000}`` → 201
  (``senderUserName`` con N mayúscula, distinto del listado).
- ``POST /update_conversation {conversationId, conversationType, read}`` → 204.

Comprobado de verdad (solo lectura, 07/11/2026): el refresh token de
``cred_ebay.json`` ya tiene el scope ``commerce.message`` (200, 1.560
conversaciones); el hilo incluye también NUESTROS mensajes y llega del más
nuevo al más viejo; ``messageBody`` falta cuando solo hay adjuntos
(``messageMedia``); ``conversationTitle`` solo sale en el detalle.

Nuestro usuario de eBay: el campo opcional ``usuario`` de ``cred_ebay.json``;
si no está, se deduce (es el que aparece en todas las conversaciones).
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone

import httpx

import src.marketplaces.ebay.client as eb
from src.chats import ebay_trading as et
from src.chats.errores import ChatConectorError, SinCredencialesChatError
from src.chats.modelo import (
    ENTRANTE,
    SALIENTE,
    VIA_API,
    Capacidades,
    Conversacion,
    Mensaje,
    fecha_iso,
)
from src.lib.credencials import appdata_dir, leer_json

API = "https://api.ebay.com/commerce/message/v1"
TIPO = "FROM_MEMBERS"          # conversaciones con compradores (FROM_EBAY = avisos de eBay)
MAX_TEXTO = 2000
_LIMITE = 50
_MAX_PAGINAS = 20              # 1.000 conversaciones por consulta como mucho
_TIMEOUT = 40.0
URL_ANUNCIO = "https://www.ebay.es/itm/{}"
PREFIJO_PREGUNTA = "pregunta-"   # conversaciones que vienen de la Trading API
PREGUNTAS_DIAS = 14              # primera búsqueda de preguntas (sin ninguna en caché)


def _iso(fecha: datetime) -> str:
    return fecha.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class ConectorEbay:
    clave = "ebay"
    nombre = "eBay"
    capacidades = Capacidades(leer=True, responder=True, via=VIA_API)
    _deducido = ""

    def __init__(self, sesion: eb.SesionEbay | None = None, usuario: str = "") -> None:
        try:
            self._sesion = sesion or eb.SesionEbay()
        except eb.SinCredencialesEbayError as e:
            raise SinCredencialesChatError(str(e)) from None
        if not usuario:
            usuario = str(leer_json(appdata_dir() / eb.FICHERO).get("usuario") or "").strip()
        # El deducido se recuerda para todo el proceso: cada hilo abre un conector
        # nuevo y, sin él, los mensajes ya leídos se quedaban sin dirección (visto
        # de verdad 07/11/2026).
        self.usuario = usuario or ConectorEbay._deducido
        # Las de eBay que ya hay en la caché (las pone el servicio antes de consultar).
        self.conocidas: list[Conversacion] = []

    # --- HTTP -----------------------------------------------------------------
    def _pedir(self, cli: httpx.Client, metodo: str, ruta: str, **kwargs) -> httpx.Response:
        for intento in range(2):
            try:
                r = cli.request(metodo, f"{API}{ruta}", timeout=_TIMEOUT,
                                headers={"Authorization": f"Bearer {self._sesion.token(cli)}",
                                         "Content-Type": "application/json"}, **kwargs)
            except httpx.HTTPError as e:
                raise ChatConectorError(self._sesion._secretos(
                    f"eBay: error de red en {ruta}: {e}")) from None
            if r.status_code == 401 and intento == 0:
                self._sesion._token = ""
                continue
            if r.status_code == 403:
                raise ChatConectorError("eBay: el token no tiene permiso para los mensajes "
                                        "(scope commerce.message). Hay que volver a autorizar "
                                        "la app en ebay-refresh-token.")
            if r.status_code >= 400:
                raise ChatConectorError(self._sesion._secretos(
                    f"eBay: HTTP {r.status_code} en {ruta}: {r.text[:300]}"))
            return r
        raise ChatConectorError("eBay: token rechazado.")

    # --- Quién es quién -------------------------------------------------------
    def _deducir_usuario(self, convs: list[dict]) -> None:
        if self.usuario:
            return
        cuenta: Counter[str] = Counter()
        for c in convs:
            lm = c.get("latestMessage") or {}
            for nombre in {lm.get("senderUsername"), lm.get("recipientUsername")}:
                if nombre:
                    cuenta[nombre] += 1
        comunes = cuenta.most_common(2)
        # Con una sola conversación no se sabe cuál de los dos somos.
        if len(comunes) == 2 and comunes[0][1] > comunes[1][1]:
            self.usuario = ConectorEbay._deducido = comunes[0][0]

    def _deducir_en_hilo(self, mensajes: list[dict]) -> None:
        """Último recurso: en el hilo, un mensaje sin leer es del comprador, así
        que su destinatario somos nosotros."""
        if self.usuario:
            return
        for m in mensajes:
            if m.get("readStatus") is False and m.get("recipientUsername"):
                self.usuario = ConectorEbay._deducido = m["recipientUsername"]
                return

    def _direccion(self, emisor: str | None, sin_leer: bool) -> str:
        if self.usuario:
            return SALIENTE if emisor == self.usuario else ENTRANTE
        # Sin saber quién somos: un mensaje sin leer solo puede ser del comprador.
        return ENTRANTE if sin_leer else ""

    def _otra_parte(self, lm: dict) -> str:
        emisor, receptor = lm.get("senderUsername") or "", lm.get("recipientUsername") or ""
        if self.usuario:
            return receptor if emisor == self.usuario else emisor
        return emisor

    # --- Lectura --------------------------------------------------------------
    def conversaciones(self, cli: httpx.Client, desde: datetime | None) -> list[Conversacion]:
        crudas: list[dict] = []
        offset = 0
        for _ in range(_MAX_PAGINAS):
            params = {"conversation_type": TIPO, "limit": str(_LIMITE), "offset": str(offset)}
            if desde:
                params["start_time"] = _iso(desde)
            datos = self._pedir(cli, "GET", "/conversation", params=params).json()
            pagina = datos.get("conversations") or []
            crudas.extend(pagina)
            offset += len(pagina)
            if not pagina or offset >= int(datos.get("total") or 0):
                break
        self._deducir_usuario(crudas)
        salida = [self._conv(c) for c in crudas if c.get("conversationId")]
        # Preguntas de la Trading API que la Message API todavía no tiene. Su
        # ventana va aparte: si la caché aún no tiene ninguna pregunta, se buscan
        # las de PREGUNTAS_DIAS días (fallo real 07/11/2026: la última consulta de
        # la Message API era posterior a la pregunta y no salía nunca).
        ahora = datetime.now(timezone.utc)
        hay_preguntas = any(c.id_externo.startswith(PREFIJO_PREGUNTA) for c in self.conocidas)
        inicio = desde if (desde and hay_preguntas) else ahora - timedelta(days=PREGUNTAS_DIAS)
        referencia = salida + [c for c in self.conocidas
                               if not c.id_externo.startswith(PREFIJO_PREGUNTA)]
        for p in et.preguntas(cli, self._sesion.token(cli), inicio, ahora):
            if not _cubierta(p, referencia):
                salida.append(self._conv_pregunta(p))
        return salida

    def _conv_pregunta(self, p: et.Pregunta) -> Conversacion:
        ultimo = p.respuestas[-1] if p.respondida and p.respuestas else p.texto
        titulo = f" · {p.titulo[:60]}" if p.titulo else ""
        return Conversacion(
            plataforma=self.clave,
            id_externo=f"{PREFIJO_PREGUNTA}{p.message_id}",
            cliente=p.remitente or "Comprador de eBay",
            referencia=f"Anuncio {p.item_id}{titulo}" if p.item_id else "",
            fecha_ultimo=p.modificada or p.creada,
            ultimo_texto=ultimo,
            ultima_direccion=SALIENTE if p.respondida else ENTRANTE,
            no_leidos=0 if p.respondida else 1,
            estado_plataforma="Pregunta respondida" if p.respondida else "Pregunta sin responder",
            url_portal=p.url or (URL_ANUNCIO.format(p.item_id) if p.item_id else ""),
            extra={"tipo": "pregunta", "anuncio": p.item_id, "message_id": p.message_id,
                   "creada": p.creada.isoformat() if p.creada else ""},
        )

    def _mensajes_pregunta(self, p: et.Pregunta) -> list[Mensaje]:
        base = p.creada or datetime.now(timezone.utc)
        salida = [Mensaje(p.message_id, ENTRANTE, p.texto, base, autor=p.remitente)]
        # La Trading API no da la hora de cada respuesta: la de la última modificación.
        hora = max(p.modificada or base, base)
        for i, texto in enumerate(p.respuestas):
            salida.append(Mensaje(f"{p.message_id}-r{i}", SALIENTE, texto,
                                  hora + timedelta(seconds=i + 1), autor=self.usuario))
        return salida

    def _conv(self, c: dict) -> Conversacion:
        lm = c.get("latestMessage") or {}
        sin_leer = int(c.get("unreadCount") or 0)
        ref = str(c.get("referenceId") or "")
        es_anuncio = bool(c.get("referenceType") == "LISTING" and ref)
        return Conversacion(
            plataforma=self.clave,
            id_externo=str(c["conversationId"]),
            cliente=self._otra_parte(lm) or "Comprador de eBay",
            referencia=f"Anuncio {ref}" if es_anuncio else "",
            fecha_ultimo=fecha_iso(lm.get("createdDate")) or fecha_iso(c.get("createdDate")),
            ultimo_texto=_texto(lm),
            ultima_direccion=self._direccion(lm.get("senderUsername"), sin_leer > 0),
            no_leidos=sin_leer,
            estado_plataforma=str(c.get("conversationStatus") or ""),
            url_portal=URL_ANUNCIO.format(ref) if es_anuncio else "",
            extra={"anuncio": ref} if es_anuncio else {},
        )

    def _pregunta_de(self, cli: httpx.Client, conv: Conversacion) -> et.Pregunta:
        p = et.pregunta(cli, self._sesion.token(cli), str(conv.extra.get("anuncio") or ""),
                        str(conv.extra.get("message_id") or ""),
                        fecha_iso(conv.extra.get("creada")))
        if p is None:
            raise ChatConectorError("eBay: ya no se encuentra esta pregunta en eBay.")
        return p

    def mensajes(self, cli: httpx.Client, conv: Conversacion) -> list[Mensaje]:
        if conv.extra.get("tipo") == "pregunta":
            return self._mensajes_pregunta(self._pregunta_de(cli, conv))
        crudos: list[dict] = []
        offset = 0
        for _ in range(_MAX_PAGINAS):
            datos = self._pedir(cli, "GET", f"/conversation/{conv.id_externo}", params={
                "conversation_type": TIPO, "limit": str(_LIMITE), "offset": str(offset)}).json()
            pagina = datos.get("messages") or []
            crudos.extend(pagina)
            offset += len(pagina)
            if not pagina or offset >= int(datos.get("total") or 0):
                break
        self._deducir_en_hilo(crudos)
        salida = []
        for m in crudos:
            fecha = fecha_iso(m.get("createdDate"))
            if not m.get("messageId") or fecha is None:
                continue
            emisor = m.get("senderUsername") or ""
            salida.append(Mensaje(
                id_externo=str(m["messageId"]),
                direccion=self._direccion(emisor, m.get("readStatus") is False),
                texto=_texto(m), fecha=fecha, autor=emisor, original=m))
        return sorted(salida, key=lambda x: x.fecha)

    # --- Escritura ------------------------------------------------------------
    def responder(self, cli: httpx.Client, conv: Conversacion, texto: str) -> Mensaje:
        texto = (texto or "").strip()
        if not texto:
            raise ValueError("El mensaje está vacío.")
        if len(texto) > MAX_TEXTO:
            raise ValueError(f"eBay admite como mucho {MAX_TEXTO} caracteres "
                             f"(este tiene {len(texto)}).")
        if conv.extra.get("tipo") == "pregunta":
            p = self._pregunta_de(cli, conv)
            et.responder(cli, self._sesion.token(cli), p.item_id, p.message_id, p.remitente,
                         texto)
            # Mismo id que tendrá al volver a leerla (respuesta n.º len(respuestas)).
            return Mensaje(f"{p.message_id}-r{len(p.respuestas)}", SALIENTE, texto,
                           datetime.now(timezone.utc), autor=self.usuario)
        r = self._pedir(cli, "POST", "/send_message",
                        json={"conversationId": conv.id_externo, "messageText": texto})
        datos = r.json() if r.content else {}
        # Respondido = leído (para que no siga «sin leer» en la web de eBay).
        try:
            self._pedir(cli, "POST", "/update_conversation", json={
                "conversationId": conv.id_externo, "conversationType": TIPO, "read": True})
        except ChatConectorError:
            pass
        ahora = datetime.now(timezone.utc)
        return Mensaje(
            id_externo=str(datos.get("messageId") or f"local-{ahora.timestamp():.0f}"),
            direccion=SALIENTE, texto=str(datos.get("messageBody") or texto),
            fecha=fecha_iso(datos.get("createdDate")) or ahora,
            autor=str(datos.get("senderUserName") or self.usuario), original=datos)


def _cubierta(p: et.Pregunta, convs: list[Conversacion]) -> bool:
    """¿La Message API ya tiene ESTA pregunta? Mismo comprador y anuncio con un
    mensaje igual o más nuevo. Una conversación antigua del mismo anuncio no la
    tapa."""
    for c in convs:
        if (c.extra.get("anuncio") == p.item_id and c.cliente == p.remitente and p.creada
                and c.fecha_ultimo and c.fecha_ultimo >= p.creada - timedelta(minutes=1)):
            return True
    return False


def _texto(m: dict) -> str:
    texto = str(m.get("messageBody") or "").strip()
    adjuntos = [a.get("mediaName") or a.get("mediaType") or "adjunto"
                for a in m.get("messageMedia") or []]
    if adjuntos:
        texto = (texto + "\n" if texto else "") + " ".join(f"[{a}]" for a in adjuntos)
    return texto
