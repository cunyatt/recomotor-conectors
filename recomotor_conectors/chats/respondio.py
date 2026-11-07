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

La API NO tiene «listar conversaciones» ni orden por último mensaje. Se toman
como conversaciones abiertas los contactos con asignado (los workflows del
espacio desasignan al cerrar) y, de cada uno, sus canales dicen si el último
mensaje es del cliente. **No confirmado contra la API real** (falta el token):
el filtro ``assigneeUserId exists``, el orden de ``message/list``, la fecha de
cada mensaje (solo hay ``status[].timestamp``; segundos o milisegundos) y el
enlace a la bandeja web.

Credenciales de ESTE PC (decisión del usuario 07/11/2026: cada PC a mano, NO
van en el paquete del instalador porque dan acceso a todos los WhatsApp):
``%APPDATA%\\RecomotorAHK\\cred_respondio.json`` ``{"token", "space_id"}``.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import httpx

from src.chats.errores import ChatConectorError, SinCredencialesChatError
from src.chats.modelo import (
    ENTRANTE,
    SALIENTE,
    VIA_API,
    Capacidades,
    Conversacion,
    Mensaje,
    fecha_epoch,
)
from src.lib.credencials import appdata_dir, leer_json

FICHERO = "cred_respondio.json"
API = "https://api.respond.io/v2"
ESPACIO_VO = "224963"          # «Recomotor B2C Nou» (el 76809 es el de Drop)
URL_BANDEJA = "https://app.respond.io/space/{espacio}/inbox/{contacto}"  # no confirmado
_LIMITE_CONTACTOS = 100
_LIMITE_MENSAJES = 50
_MAX_PAGINAS = 10
_TIMEOUT = 40.0
_ESPERA_MAX = 10.0             # segundos como mucho por un 429
FILTRO_ABIERTAS = {"$and": [{"category": "contactField", "field": "assigneeUserId",
                             "operator": "exists"}]}

_ORIGEN = {"ai_agent": "Agente IA", "workflow": "Automatización", "broadcast": "Difusión",
           "api": "API", "echo": "WhatsApp (móvil / otra app)"}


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
    capacidades = Capacidades(leer=True, responder=True, via=VIA_API)
    instantanea = True   # cada consulta devuelve TODAS las abiertas: las que faltan se cerraron

    def __init__(self, credenciales: tuple[str, str] | None = None,
                 dormir=time.sleep) -> None:
        self._token, self.espacio = credenciales or cargar_credenciales()
        self._dormir = dormir
        self._usuarios: dict[str, str] | None = None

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

    def _paginas(self, cli: httpx.Client, metodo: str, url: str, **kwargs) -> list[dict]:
        items: list[dict] = []
        for _ in range(_MAX_PAGINAS):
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
        return self._usuarios

    # --- Lectura --------------------------------------------------------------
    def conversaciones(self, cli: httpx.Client, desde: datetime | None) -> list[Conversacion]:
        # ``desde`` no sirve aquí: la API no filtra por último mensaje. Se piden
        # todas las abiertas y la caché se queda solo con esas (``instantanea``).
        contactos = self._paginas(cli, "POST", "/contact/list",
                                  params={"limit": str(_LIMITE_CONTACTOS)},
                                  json={"search": "", "timezone": "Europe/Madrid",
                                        "filter": FILTRO_ABIERTAS})
        salida = []
        for c in contactos:
            if c.get("id") is None:
                continue
            canales = self._pedir(cli, "GET", f"/contact/id:{c['id']}/channels").get(
                "items") or []
            salida.append(self._conv(c, canales))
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
            extra={"asignado": quien} if quien else {},
        )

    def mensajes(self, cli: httpx.Client, conv: Conversacion) -> list[Mensaje]:
        items = self._paginas(cli, "GET", f"/contact/id:{conv.id_externo}/message/list",
                              params={"limit": str(_LIMITE_MENSAJES)})
        agentes = self._nombres_agentes(cli)

        def orden(m: dict) -> int:
            try:
                return int(m.get("messageId"))
            except (TypeError, ValueError):
                return 0

        salida: list[Mensaje] = []
        previa: datetime | None = None
        for m in sorted((x for x in items if x.get("messageId") is not None), key=orden):
            fechas = [f for f in (fecha_epoch(s.get("timestamp")) for s in m.get("status") or [])
                      if f]
            # Sin fecha propia (p. ej. entrantes sin «status»): la del anterior.
            fecha = min(fechas) if fechas else (previa or conv.fecha_ultimo
                                                or datetime.now(timezone.utc))
            previa = fecha
            salida.append(Mensaje(
                id_externo=str(m["messageId"]),
                direccion=ENTRANTE if m.get("traffic") == "incoming" else SALIENTE,
                texto=_texto(m.get("message") or {}),
                fecha=fecha, autor=_autor(m.get("sender") or {}, agentes), original=m))
        return salida

    # --- Escritura ------------------------------------------------------------
    def responder(self, cli: httpx.Client, conv: Conversacion, texto: str) -> Mensaje:
        texto = (texto or "").strip()
        if not texto:
            raise ValueError("El mensaje está vacío.")
        datos = self._pedir(cli, "POST", f"/contact/id:{conv.id_externo}/message",
                            json={"message": {"type": "text", "text": texto}})
        ahora = datetime.now(timezone.utc)
        return Mensaje(id_externo=str(datos.get("messageId") or f"local-{ahora.timestamp():.0f}"),
                       direccion=SALIENTE, texto=texto, fecha=ahora, autor="VOTools",
                       original=datos)


def _texto(m: dict) -> str:
    tipo = m.get("type") or ""
    if tipo == "text":
        return str(m.get("text") or "")
    if tipo == "attachment":
        adj = m.get("attachment") or {}
        return f"[{adj.get('type') or 'adjunto'}] {adj.get('fileName') or adj.get('url') or ''}"
    if tipo == "whatsapp_template":
        return f"[plantilla {((m.get('template') or {}).get('name')) or ''}]"
    return f"[{tipo or 'mensaje'}]"


def _autor(sender: dict, agentes: dict[str, str]) -> str:
    origen = sender.get("source") or ""
    if origen == "user":
        return agentes.get(str(sender.get("userId")), "") or "Agente"
    return _ORIGEN.get(origen, "")
