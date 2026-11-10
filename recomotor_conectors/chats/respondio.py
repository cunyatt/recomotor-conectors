"""Chats de WhatsApp a través de respond.io: Developer API v2 oficial.

Documentación (OpenAPI de developers.respond.io, leída 07/11/2026):

- Base ``https://api.respond.io/v2``, ``Authorization: Bearer <token>``
  (Settings > Integrations > Developer API). Límite: 5 peticiones/s por método
  y ruta; al pasarse, 429 con ``Retry-After``.
- ``POST /contact/list?limit=&cursorId=`` con filtro
  ``{search, timezone, filter{$and:[{category, field, operator, value}]}}``.
- ``GET /contact/{identifier}/channels`` → ``items[{id, name, source,
  lastMessageTime, lastIncomingMessageTime}]`` (Unix).
- ``GET /contact/{identifier}/message/list?limit≤50&cursorId=`` →
  ``items[{messageId, channelId, traffic incoming|outgoing, message{type, text},
  status[{value, timestamp}], sender{source, userId}}], pagination{next}``.
- ``POST /contact/{identifier}/message {message{type:"text", text}}`` →
  ``{messageId}``; sin ``channelId`` sale por el último canal usado.
- ``GET /space/user`` → nombres de los agentes (``sender.userId``).

La API NO tiene «listar conversaciones»: se piden los contactos con la
conversación abierta y, de cada uno, sus canales dicen si el último mensaje es
del cliente.

Comprobado de verdad (solo lectura, 07/11/2026, espacio 224963):

- ``contact/list`` va ordenado por fecha de ALTA del contacto, no por último
  mensaje (un cliente antiguo que vuelve a escribir queda muy abajo).
- Filtro por estado: ``{field: "status", operator: "isEqualTo", value: "open"}``
  funciona aunque la tabla de la documentación solo diga exists/doesNotExist;
  la API valida los valores open | pending | closed | done | snoozed | blocked.
  Los contactos «con asignado» NO sirven: de 28 abiertas, 13 sin asignar.
- Con ``exists`` el ``value`` tiene que ir a ``null`` (sin él, 400).
- ``message/list`` llega del más nuevo al más viejo; los ENTRANTES no traen
  ``status`` (sin fecha); los nuestros, ``status[].timestamp`` en milisegundos.
  La hora de los entrantes se estima con los vecinos; la del último entrante
  es exacta (``lastIncomingMessageTime`` del canal). ``sender.source`` del
  cliente = ``contact``.

- Enlace a la bandeja web: ``app.respond.io/space/224963/inbox/<id contacto>``
  (visto en la pestaña del usuario).
- ``message/list?limit=1`` da el último mensaje (texto de la lista y quién habló
  último; más fiable que comparar las horas del canal).

Ventana de 24 h de WhatsApp (pedido del usuario 09/11/2026): pasadas 24 h desde el
último mensaje del CLIENTE, WhatsApp solo deja enviar plantillas aprobadas por Meta.
Se mira ``lastIncomingMessageTime`` del canal (se relee justo antes de enviar). Con la
ventana cerrada, lo escrito va como parámetro {{1}} de la plantilla «mensaje limpio»
(``mensajerecomotor``: «Hola, {{1}}\n\nEquipo Recomotor.»). Visto de verdad
09/11/2026 con ``GET /space/channel`` (un canal, 299345 «Whatsapp Business») y
``GET /space/channel/{id}/template`` (3 plantillas aprobadas, todas ``es``; ninguna se
llama «mensaje_limpio»). Formato del envío: OpenAPI «Messaging» (``message {type:
whatsapp_template, template {name, languageCode, components [{type: body, text,
parameters [{type: text, text}]}]}}``); el ``text`` del cuerpo tiene que ir (si no,
respond.io no lo pinta en su bandeja).

Credenciales de ESTE PC (decisión del usuario 07/11/2026: cada PC a mano, NO
van en el paquete del instalador porque dan acceso a todos los WhatsApp):
``%APPDATA%\\RecomotorAHK\\cred_respondio.json`` ``{"token", "space_id"}``.
"""

from __future__ import annotations

import mimetypes
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from recomotor_conectors.chats.errores import ChatConectorError, SinCredencialesChatError
from recomotor_conectors.chats.modelo import (
    ARCHIVO,
    AUDIO,
    COMENTARIO,
    ENTRANTE,
    IMAGEN,
    SALIENTE,
    VIA_API,
    VIDEO,
    Adjunto,
    Capacidades,
    Conversacion,
    Mensaje,
    fecha_epoch,
    fecha_iso,
    tipo_adjunto,
)
from recomotor_conectors.credencials import appdata_dir, leer_json

FICHERO = "cred_respondio.json"
API = "https://api.respond.io/v2"
ESPACIO_VO = "224963"          # «Recomotor B2C Nou» (el 76809 es el de Drop)
URL_BANDEJA = "https://app.respond.io/space/{espacio}/inbox/{contacto}"
_LIMITE_CONTACTOS = 100
_LIMITE_MENSAJES = 50
_MAX_PAGINAS = 10
_MAX_PAGINAS_MENSAJES = 4      # los 200 más recientes (llegan del más nuevo al más viejo)
_TIMEOUT = 40.0
_ESPERA_MAX = 10.0             # segundos como mucho por un 429
ESTADOS_ABIERTOS = ("open", "pending")
MAX_COMENTARIO = 1000
MAX_ADJUNTOS = 5
MAX_BYTES_ADJUNTO = 16 * 1024 * 1024   # vídeos de WhatsApp: 16 MB
EXTENSIONES_ENVIO = (".jpg", ".jpeg", ".png", ".webp", ".mp4", ".3gp", ".mp3", ".ogg",
                     ".opus", ".m4a", ".aac", ".amr", ".pdf")
_TIPO_RIO = {IMAGEN: "image", VIDEO: "video", AUDIO: "audio", ARCHIVO: "file"}
FILTRO_ABIERTAS = {"$or": [{"category": "contactField", "field": "status",
                            "operator": "isEqualTo", "value": v} for v in ESTADOS_ABIERTOS]}

VENTANA = timedelta(hours=24)
PLANTILLA_LIBRE = "mensajerecomotor"            # la «mensaje limpio»: Hola, {{1}} …
TEXTO_PLANTILLA_LIBRE = "Hola, {{1}}\n\nEquipo Recomotor."
MAX_PARAMETRO = 900          # el cuerpo de una plantilla admite 1024 caracteres


def ventana_cerrada(ultimo_entrante: datetime | None, ahora: datetime | None = None) -> bool:
    """True si ya no se puede escribir libremente: más de 24 h desde el último mensaje
    del cliente (o el cliente nunca ha escrito)."""
    if ultimo_entrante is None:
        return True
    return (ahora or datetime.now(timezone.utc)) - ultimo_entrante > VENTANA


def parametro_plantilla(texto: str) -> str:
    """Meta no acepta saltos de línea, tabuladores ni más de 4 espacios seguidos dentro
    de un parámetro: todo a una línea."""
    limpio = " ".join((texto or "").split())
    if not limpio:
        raise ValueError("El mensaje está vacío.")
    if len(limpio) > MAX_PARAMETRO:
        raise ValueError(f"Con la ventana de 24 h cerrada, el mensaje admite como mucho "
                         f"{MAX_PARAMETRO} caracteres (va dentro de una plantilla).")
    return limpio


_ORIGEN = {"ai_agent": "Agente IA", "workflow": "Automatización", "broadcast": "Difusión",
           "api": "API", "echo": "WhatsApp (móvil / otra app)"}


# Campo de contacto «NombreEmpresa» (visto de verdad 08/11/2026 en POST /contact/list:
# ``custom_fields: [{name: "nombre_empresa", value}]``): «Particular» o el nombre de la
# empresa. Sirve para el precio que da el asistente (profesional o particular).
CAMPO_EMPRESA = "nombre_empresa"


def campo_contacto(contacto: dict, nombre: str) -> str:
    for campo in contacto.get("custom_fields") or []:
        if isinstance(campo, dict) and campo.get("name") == nombre:
            return str(campo.get("value") or "").strip()
    return ""


def cargar_credenciales() -> tuple[str, str]:
    datos = leer_json(appdata_dir() / FICHERO)
    token = str(datos.get("token") or "").strip()
    if not token:
        raise SinCredencialesChatError("Falta el token de respond.io (Contraseñas… → "
                                       "respond.io).")
    return token, str(datos.get("space_id") or ESPACIO_VO).strip()


class ConectorRespondio:
    clave = "respondio"
    nombre = "WhatsApp (respond.io)"
    capacidades = Capacidades(leer=True, responder=True, via=VIA_API,
                              adjuntos=(IMAGEN, VIDEO, AUDIO, ARCHIVO))
    instantanea = True   # cada consulta devuelve TODAS las abiertas: las que faltan se cerraron

    def __init__(self, credenciales: tuple[str, str] | None = None,
                 dormir=time.sleep, alojamiento=None) -> None:
        self._token, self.espacio = credenciales or cargar_credenciales()
        self._dormir = dormir
        self._alojamiento = alojamiento   # DriveTemporal (se crea al primer envío)
        self._usuarios: dict[str, str] | None = None   # id agente → nombre
        self._equipos: dict[str, str] = {}             # id agente → nombre del equipo
        self._id_equipo: dict[str, int] = {}           # nombre del equipo → id (orden)
        self._no_asignables: set[str] = set()          # agentes IA (rol agent, sin equipo)
        self._plantilla: dict | None = None            # la «mensaje limpio» (de la API)

    def _secretos(self, texto: str) -> str:
        return texto.replace(self._token, "<oculto>") if self._token else texto

    # --- HTTP -----------------------------------------------------------------
    def _pedir(self, cli: httpx.Client, metodo: str, url: str, **kwargs) -> dict:
        if not url.startswith("http"):
            url = f"{API}{url}"
        for intento in range(2):
            try:
                r = cli.request(metodo, url, timeout=_TIMEOUT,
                                headers={"Authorization": f"Bearer {self._token}",
                                         "Content-Type": "application/json"}, **kwargs)
            except httpx.HTTPError as e:
                raise ChatConectorError(self._secretos(f"respond.io: error de red: {e}")) from None
            if r.status_code == 429 and intento == 0:
                try:
                    espera = float(r.headers.get("retry-after") or 1)
                except ValueError:
                    espera = 1.0
                self._dormir(min(max(espera, 0.5), _ESPERA_MAX))
                continue
            if r.status_code == 401:
                raise ChatConectorError("respond.io: token no válido (Contraseñas… → "
                                        "respond.io).")
            if r.status_code >= 400:
                raise ChatConectorError(self._secretos(
                    f"respond.io: HTTP {r.status_code}: {r.text[:300]}"))
            return r.json() if r.content else {}
        raise ChatConectorError("respond.io: demasiadas peticiones; prueba en un minuto.")

    def _paginas(self, cli: httpx.Client, metodo: str, url: str, maximo: int = _MAX_PAGINAS,
                 **kwargs) -> list[dict]:
        items: list[dict] = []
        for _ in range(maximo):
            datos = self._pedir(cli, metodo, url, **kwargs)
            items.extend(datos.get("items") or [])
            siguiente = (datos.get("pagination") or {}).get("next")
            if not siguiente:
                break
            url = siguiente
            kwargs.pop("params", None)   # la URL de «next» ya lleva limit y cursorId
        return items

    def _nombres_agentes(self, cli: httpx.Client) -> dict[str, str]:
        if self._usuarios is None:
            try:
                items = self._paginas(cli, "GET", "/space/user", params={"limit": "100"})
            except ChatConectorError:
                items = []
            self._usuarios = {str(u.get("id")): " ".join(
                x for x in (u.get("firstName"), u.get("lastName")) if x).strip()
                for u in items if u.get("id") is not None}
            # Visto de verdad 07/11/2026: ``team`` = {..., name} o null (uno por agente).
            self._equipos = {str(u.get("id")): str((u.get("team") or {}).get("name") or "")
                             for u in items if u.get("id") is not None
                             and isinstance(u.get("team"), dict)}
            self._id_equipo = {str(u["team"].get("name") or ""): _entero(u["team"].get("id"))
                               for u in items if isinstance(u.get("team"), dict)}
            # Visto de verdad 08/11/2026: los agentes IA («Clasificador de reclamaciones
            # VO», «Recomotor»…) son rol «agent» sin equipo, y el menú «Asignar» de
            # respond.io no los ofrece.
            self._no_asignables = {str(u.get("id")) for u in items if u.get("id") is not None
                                   and u.get("role") == "agent" and not u.get("team")}
        return self._usuarios

    # --- Lectura --------------------------------------------------------------
    def conversaciones(self, cli: httpx.Client, desde: datetime | None) -> list[Conversacion]:
        # ``desde`` no sirve aquí: la API no filtra por último mensaje. Se piden
        # todas las abiertas y la caché se queda solo con esas (``instantanea``).
        contactos = self._paginas(cli, "POST", "/contact/list",
                                  params={"limit": str(_LIMITE_CONTACTOS)},
                                  json={"search": "", "timezone": "Europe/Madrid",
                                        "filter": FILTRO_ABIERTAS})
        self._nombres_agentes(cli)   # también carga el equipo de cada agente
        salida = []
        for c in contactos:
            if c.get("id") is None:
                continue
            canales = self._pedir(cli, "GET", f"/contact/id:{c['id']}/channels").get(
                "items") or []
            conv = self._conv(c, canales)
            # El último mensaje (1 petición más): texto para la lista y quién habló último.
            ultimo = (self._pedir(cli, "GET", f"/contact/id:{c['id']}/message/list",
                                  params={"limit": "1"}).get("items") or [None])[0]
            if ultimo:
                conv.ultimo_texto = _texto(ultimo.get("message") or {})
                conv.ultima_direccion = (ENTRANTE if ultimo.get("traffic") == "incoming"
                                         else SALIENTE)
            salida.append(conv)
        return salida

    def _conv(self, c: dict, canales: list[dict]) -> Conversacion:
        ultimo = max((f for f in (fecha_epoch(x.get("lastMessageTime")) for x in canales)
                      if f), default=None)
        entrante = max((f for f in (fecha_epoch(x.get("lastIncomingMessageTime"))
                                    for x in canales) if f), default=None)
        direccion = ""
        if ultimo:
            direccion = ENTRANTE if entrante and entrante >= ultimo else SALIENTE
        nombre = " ".join(x for x in (c.get("firstName"), c.get("lastName")) if x).strip()
        asignado = c.get("assignee") or {}
        quien = " ".join(x for x in (asignado.get("firstName"), asignado.get("lastName"))
                         if x).strip()
        return Conversacion(
            plataforma=self.clave,
            id_externo=str(c["id"]),
            cliente=nombre or str(c.get("phone") or c.get("email") or f"Contacto {c['id']}"),
            referencia=str(c.get("phone") or c.get("email") or ""),
            fecha_ultimo=ultimo,
            ultima_direccion=direccion,
            estado_plataforma=str(c.get("status") or ""),
            url_portal=URL_BANDEJA.format(espacio=self.espacio, contacto=c["id"]),
            extra={k: v for k, v in (("asignado", quien),
                                     ("equipo", self._equipos.get(str(asignado.get("id")), "")),
                                     ("ultimo_entrante", entrante.isoformat() if entrante
                                      else ""),
                                     ("empresa", campo_contacto(c, CAMPO_EMPRESA))) if v},
        )

    def mensajes(self, cli: httpx.Client, conv: Conversacion) -> list[Mensaje]:
        # Con los comentarios internos (visto de verdad 07/11/2026: items «comment»
        # {commentId, text, mentionedUserIds, sender} SIN fecha). La API da todo del más
        # nuevo al más viejo: se invierte (los ids de comentario y de mensaje no se
        # pueden comparar entre sí).
        self._ultimo_entrante(cli, conv)   # al día: ¿sigue abierta la ventana de 24 h?
        items = self._paginas(cli, "GET", f"/contact/id:{conv.id_externo}/message/list",
                              maximo=_MAX_PAGINAS_MENSAJES,
                              params={"limit": str(_LIMITE_MENSAJES),
                                      "includeComments": "true"})
        agentes = self._nombres_agentes(cli)
        crudos = [x for x in reversed(items)
                  if x.get("messageId") is not None or x.get("commentId") is not None]
        fechas = _fechas(crudos, fecha_iso(conv.extra.get("ultimo_entrante")),
                         conv.fecha_ultimo)
        # Estrictamente crecientes: con fechas estimadas iguales, el orden de la API
        # (el bueno) se mantiene al unir con la caché (que ordena por fecha).
        for i in range(1, len(fechas)):
            if fechas[i] <= fechas[i - 1]:
                fechas[i] = fechas[i - 1] + timedelta(milliseconds=1)
        salida = []
        for m, f in zip(crudos, fechas):
            if m.get("type") == "comment" or m.get("messageId") is None:
                salida.append(Mensaje(id_externo=f"c-{m.get('commentId')}",
                                      direccion=COMENTARIO, texto=str(m.get("text") or ""),
                                      fecha=f, autor=_autor(m.get("sender") or {}, agentes),
                                      original=m))
                continue
            msg = m.get("message") or {}
            adjuntos = _adjuntos(msg)
            salida.append(Mensaje(
                id_externo=str(m["messageId"]),
                direccion=ENTRANTE if m.get("traffic") == "incoming" else SALIENTE,
                # Con adjunto, el texto es el pie (si lo hay); el adjunto se pinta aparte.
                texto=str(msg.get("caption") or "") if adjuntos else _texto(msg), fecha=f,
                autor=_autor(m.get("sender") or {}, agentes), original=m, adjuntos=adjuntos))
        return salida

    def _ultimo_entrante(self, cli: httpx.Client, conv: Conversacion) -> datetime | None:
        """Relee ``lastIncomingMessageTime`` de los canales y lo guarda en la conversación."""
        canales = self._pedir(cli, "GET", f"/contact/id:{conv.id_externo}/channels").get(
            "items") or []
        entrante = max((f for f in (fecha_epoch(x.get("lastIncomingMessageTime"))
                                    for x in canales) if f), default=None)
        if entrante:
            conv.extra["ultimo_entrante"] = entrante.isoformat()
        else:
            conv.extra.pop("ultimo_entrante", None)
        return entrante

    def _plantilla_libre(self, cli: httpx.Client) -> dict:
        """La plantilla «mensaje limpio» tal como la tiene respond.io (idioma y texto);
        si la API no la da, la conocida."""
        if self._plantilla is None:
            self._plantilla = {"name": PLANTILLA_LIBRE, "languageCode": "es",
                               "text": TEXTO_PLANTILLA_LIBRE}
            try:
                canales = self._paginas(cli, "GET", "/space/channel", params={"limit": "50"})
                for canal in canales:
                    if "whatsapp" not in str(canal.get("source") or ""):
                        continue
                    for t in self._paginas(cli, "GET",
                                           f"/space/channel/{canal.get('id')}/template",
                                           params={"limit": "100"}):
                        if t.get("name") != PLANTILLA_LIBRE:
                            continue
                        cuerpo = next((c for c in t.get("components") or []
                                       if c.get("type") == "body"), {})
                        self._plantilla = {
                            "name": PLANTILLA_LIBRE,
                            "languageCode": str(t.get("languageCode") or "es"),
                            "text": str(cuerpo.get("text") or TEXTO_PLANTILLA_LIBRE)}
            except ChatConectorError:
                pass
        return self._plantilla

    def enviar_plantilla(self, cli: httpx.Client, conv: Conversacion, texto: str) -> Mensaje:
        """Con la ventana de 24 h cerrada: el texto va dentro de la plantilla."""
        parametro = parametro_plantilla(texto)
        p = self._plantilla_libre(cli)
        datos = self._pedir(cli, "POST", f"/contact/id:{conv.id_externo}/message", json={
            "message": {"type": "whatsapp_template", "template": {
                "name": p["name"], "languageCode": p["languageCode"],
                "components": [{"type": "body", "text": p["text"],
                                "parameters": [{"type": "text", "text": parametro}]}]}}})
        ahora = datetime.now(timezone.utc)
        return Mensaje(id_externo=str(datos.get("messageId") or f"local-{ahora.timestamp():.0f}"),
                       direccion=SALIENTE, texto=p["text"].replace("{{1}}", parametro),
                       fecha=ahora, autor="VOTools", original=datos)

    def exigir_ventana(self, cli: httpx.Client, conv: Conversacion) -> None:
        if ventana_cerrada(self._ultimo_entrante(cli, conv)):
            raise ChatConectorError(
                "Han pasado más de 24 h desde el último mensaje del cliente: WhatsApp solo "
                "deja enviar la plantilla (escribe el texto y pulsa «Enviar plantilla»). "
                "Los archivos, cuando el cliente vuelva a escribir.")

    # --- Gestión de la conversación (pedido por el usuario 07/11/2026) ---------
    def comentar(self, cli: httpx.Client, conv: Conversacion, texto: str) -> Mensaje:
        """Comentario interno (no lo ve el cliente): ``POST /contact/{id}/comment
        {text}`` (documentado; máx. 1000 caracteres; mencionar = ``{{@user.ID}}``
        dentro del texto). La respuesta no trae id: provisional hasta releer."""
        texto = (texto or "").strip()
        if not texto:
            raise ValueError("El comentario está vacío.")
        if len(texto) > MAX_COMENTARIO:
            raise ValueError(f"Un comentario admite como mucho {MAX_COMENTARIO} caracteres.")
        datos = self._pedir(cli, "POST", f"/contact/id:{conv.id_externo}/comment",
                            json={"text": texto})
        ahora = datetime.now(timezone.utc)
        return Mensaje(f"local-c{ahora.timestamp():.0f}", COMENTARIO,
                       str(datos.get("text") or texto),
                       fecha_epoch(datos.get("created_at")) or ahora, autor="VOTools")

    def agentes(self, cli: httpx.Client) -> list[tuple[str, str, str]]:
        """(id, nombre, equipo) de los agentes a los que se puede asignar, en el orden
        del menú «Asignar» de respond.io (visto 08/11/2026): primero los que no tienen
        equipo, luego por equipo (id del equipo) y dentro, por id del agente."""
        nombres = self._nombres_agentes(cli)
        filas = [(i, n or f"Agente {i}", self._equipos.get(i, "")) for i, n in nombres.items()
                 if i not in self._no_asignables]
        return sorted(filas, key=lambda x: (x[2] != "", self._id_equipo.get(x[2], 0),
                                            _entero(x[0]), x[1]))

    def asignar(self, cli: httpx.Client, conv: Conversacion, agente_id: str | None) -> None:
        """``POST /contact/{id}/conversation/assignee {assignee: userId | null}``
        (documentado; null = quitar el asignado)."""
        valor: int | str | None = None
        if agente_id:
            valor = int(agente_id) if str(agente_id).isdigit() else agente_id
        self._pedir(cli, "POST", f"/contact/id:{conv.id_externo}/conversation/assignee",
                    json={"assignee": valor})

    def cerrar(self, cli: httpx.Client, conv: Conversacion) -> None:
        """``POST /contact/{id}/conversation/status {status: "close"}`` (documentado)."""
        self._pedir(cli, "POST", f"/contact/id:{conv.id_externo}/conversation/status",
                    json={"status": "close"})

    # --- Escritura ------------------------------------------------------------
    def _drive(self):
        if self._alojamiento is None:
            from recomotor_conectors.chats.drive import DriveTemporal
            self._alojamiento = DriveTemporal()
        return self._alojamiento

    def _enviar_adjuntos(self, cli: httpx.Client, conv: Conversacion, texto: str,
                         rutas: list[Path]) -> Mensaje:
        """Archivos por enlace público temporal de Google Drive (la API de respond.io
        solo acepta URL; ver ``recomotor_conectors.chats.drive``). Primero se suben todos: si uno
        falla no se envía nada. Luego el texto (si hay) y un mensaje por archivo."""
        if len(rutas) > MAX_ADJUNTOS:
            raise ValueError(f"Como mucho {MAX_ADJUNTOS} archivos por mensaje.")
        for r in rutas:
            if r.suffix.lower() not in EXTENSIONES_ENVIO:
                raise ValueError(f"{r.name}: WhatsApp no admite este tipo de archivo.")
            if not r.is_file():
                raise ValueError(f"No se encuentra {r}.")
            if r.stat().st_size > MAX_BYTES_ADJUNTO:
                raise ValueError(f"{r.name} pasa de 16 MB (límite de WhatsApp).")
        drive = self._drive()
        subidos = []
        for r in rutas:
            mime = mimetypes.guess_type(r.name)[0] or "application/octet-stream"
            tipo = tipo_adjunto("", r.name, mime)
            subidos.append((drive.subir(cli, r, mime), r, tipo))
        ruta_msg = f"/contact/id:{conv.id_externo}/message"
        if texto:
            self._pedir(cli, "POST", ruta_msg, json={"message": {"type": "text", "text": texto}})
        for url, r, tipo in subidos:
            self._pedir(cli, "POST", ruta_msg, json={"message": {
                "type": "attachment", "attachment": {"type": _TIPO_RIO[tipo], "url": url}}})
        ahora = datetime.now(timezone.utc)
        return Mensaje(f"local-{ahora.timestamp():.0f}", SALIENTE, texto, ahora, autor="VOTools",
                       adjuntos=[Adjunto(t, u, r.name, local=str(r) if t == IMAGEN else "")
                                 for u, r, t in subidos])

    def enviar_imagenes_url(self, cli: httpx.Client, conv: Conversacion,
                            urls: list[str]) -> int:
        """Imágenes ya públicas (p. ej. las del ERP en S3): un mensaje por imagen."""
        self.exigir_ventana(cli, conv)
        for url in urls:
            self._pedir(cli, "POST", f"/contact/id:{conv.id_externo}/message", json={
                "message": {"type": "attachment", "attachment": {"type": "image", "url": url}}})
        return len(urls)

    def enviar_archivo_url(self, cli: httpx.Client, conv: Conversacion, url: str,
                           nombre: str) -> Mensaje:
        """Un archivo ya público (p. ej. la factura de VO en S3). respond.io le pone
        el nombre del final de la URL (no hace caso de ``fileName``; probado
        07/11/2026)."""
        self.exigir_ventana(cli, conv)
        self._pedir(cli, "POST", f"/contact/id:{conv.id_externo}/message", json={
            "message": {"type": "attachment", "attachment": {"type": "file", "url": url}}})
        ahora = datetime.now(timezone.utc)
        return Mensaje(f"local-{ahora.timestamp():.0f}", SALIENTE, "", ahora, autor="VOTools",
                       adjuntos=[Adjunto(ARCHIVO, url, nombre)])

    def responder(self, cli: httpx.Client, conv: Conversacion, texto: str,
                  adjuntos: list | None = None) -> Mensaje:
        if adjuntos:
            self.exigir_ventana(cli, conv)
            return self._enviar_adjuntos(cli, conv, (texto or "").strip(),
                                         [Path(a) for a in adjuntos])
        texto = (texto or "").strip()
        if not texto:
            raise ValueError("El mensaje está vacío.")
        if ventana_cerrada(self._ultimo_entrante(cli, conv)):
            return self.enviar_plantilla(cli, conv, texto)
        datos = self._pedir(cli, "POST", f"/contact/id:{conv.id_externo}/message",
                            json={"message": {"type": "text", "text": texto}})
        ahora = datetime.now(timezone.utc)
        return Mensaje(id_externo=str(datos.get("messageId") or f"local-{ahora.timestamp():.0f}"),
                       direccion=SALIENTE, texto=texto, fecha=ahora, autor="VOTools",
                       original=datos)


def _fechas(crudos: list[dict], ultimo_entrante: datetime | None,
            respaldo: datetime | None) -> list[datetime]:
    """Fecha de cada mensaje (en orden). Los nuestros la traen en ``status``; los
    entrantes no: los últimos entrantes (después del último fechado) toman
    ``lastIncomingMessageTime`` del canal, y el resto la del vecino más cercano
    (anterior y, si no hay, posterior)."""
    propias: list[datetime | None] = []
    for m in crudos:
        fs = [f for f in (fecha_epoch(s.get("timestamp")) for s in m.get("status") or []) if f]
        propias.append(min(fs) if fs else None)
    ultimo_fechado = max((i for i, f in enumerate(propias) if f), default=-1)
    salida: list[datetime | None] = list(propias)
    if ultimo_entrante:
        for i in range(ultimo_fechado + 1, len(crudos)):
            if crudos[i].get("traffic") == "incoming":   # comentarios: los vecinos
                salida[i] = ultimo_entrante
    previa = None
    for i, f in enumerate(salida):          # hacia delante
        if f is None:
            salida[i] = previa
        previa = salida[i]
    siguiente = None
    for i in range(len(salida) - 1, -1, -1):   # los primeros sin fecha: la del siguiente
        if salida[i] is None:
            salida[i] = siguiente
        siguiente = salida[i]
    ahora = datetime.now(timezone.utc)
    return [f or respaldo or ahora for f in salida]


def _adjuntos(m: dict) -> list[Adjunto]:
    """Visto de verdad 07/11/2026: ``{type: "attachment", attachment: {type image|audio|…,
    url, fileName, mimeType, size, ext}}``; las URL (cdn.chatapi.net o S3) se abren sin
    autenticación."""
    if m.get("type") != "attachment":
        return []
    a = m.get("attachment") or {}
    url = str(a.get("url") or "")
    if not url:
        return []
    nombre = str(a.get("fileName") or "")
    return [Adjunto(tipo=tipo_adjunto(str(a.get("type") or ""), nombre or url,
                                      str(a.get("mimeType") or a.get("mime") or "")),
                    url=url, nombre=nombre)]


def _texto(m: dict) -> str:
    tipo = m.get("type") or ""
    if tipo == "unsupported":
        return "[mensaje que respond.io no puede mostrar]"
    if tipo == "quick_reply":   # visto de verdad: {title, buttonText, replies[]}
        opciones = " · ".join(str(r) for r in m.get("replies") or [])
        return str(m.get("title") or "") + (f"\n[{opciones}]" if opciones else "")
    if tipo == "text":
        return str(m.get("text") or "")
    if tipo == "attachment":
        adj = _adjuntos(m)
        return f"[{adj[0].tipo if adj else 'adjunto'}]"
    if tipo == "whatsapp_template":
        return f"[plantilla {((m.get('template') or {}).get('name')) or ''}]"
    return f"[{tipo or 'mensaje'}]"


def _entero(valor) -> int:
    try:
        return int(valor)
    except (TypeError, ValueError):
        return 0


def _autor(sender: dict, agentes: dict[str, str]) -> str:
    origen = sender.get("source") or ""
    if origen == "user":
        return agentes.get(str(sender.get("userId")), "") or "Agente"
    return _ORIGEN.get(origen, "")
