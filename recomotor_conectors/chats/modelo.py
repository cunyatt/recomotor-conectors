"""Datos comunes de la bandeja de chats y contrato de cada conector.

Sin servidor (decisión del usuario 07/11/2026: todo dentro de VOTools, lo usan
varias personas): el estado «pendiente / respondida» se saca del último
mensaje que da la propia plataforma, no de una base de datos compartida. Así
dos compañeros ven lo mismo aunque cada uno tenga su copia local.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx

ENTRANTE = "entrante"   # lo escribe el cliente
SALIENTE = "saliente"   # lo escribimos nosotros (persona, bot o la plataforma en nuestro nombre)
COMENTARIO = "comentario"   # nota interna del equipo (respond.io); el cliente no la ve

# Por dónde se lee / responde una plataforma.
VIA_API = "api"
VIA_WEBHOOK = "webhook"
VIA_EMAIL = "email"
VIA_PORTAL = "portal_link"   # solo se puede abrir en su web

PREFIJO_LOCAL = "local-"     # id provisional de un enviado hasta leer el real


@dataclass(frozen=True)
class Capacidades:
    leer: bool
    responder: bool
    via: str
    adjuntos: tuple[str, ...] = ()   # tipos que se pueden ENVIAR (IMAGEN, VIDEO…)


IMAGEN, VIDEO, AUDIO, ARCHIVO = "imagen", "video", "audio", "archivo"
_EXTENSIONES = {IMAGEN: (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"),
                VIDEO: (".mp4", ".mov", ".webm", ".avi", ".3gp", ".mkv"),
                AUDIO: (".mp3", ".ogg", ".opus", ".m4a", ".aac", ".wav", ".amr")}


@dataclass
class Adjunto:
    tipo: str                 # IMAGEN | VIDEO | AUDIO | ARCHIVO
    url: str
    nombre: str = ""
    local: str = ""           # ruta del fichero descargado (miniatura de imágenes)


def tipo_adjunto(declarado: str = "", nombre_o_url: str = "", mime: str = "") -> str:
    """Tipo común a partir de lo que dé la plataforma (``image``/``video``/``audio``,
    el MIME o la extensión)."""
    for valor in (declarado.lower(), mime.lower().split("/")[0]):
        if valor in ("image", "imagen"):
            return IMAGEN
        if valor in ("video", "vídeo"):
            return VIDEO
        if valor == "audio":
            return AUDIO
    ruta = nombre_o_url.lower().split("?")[0]
    for tipo, exts in _EXTENSIONES.items():
        if ruta.endswith(exts):
            return tipo
    return ARCHIVO


@dataclass
class Mensaje:
    id_externo: str
    direccion: str            # ENTRANTE | SALIENTE
    texto: str
    fecha: datetime           # siempre con zona horaria (UTC)
    autor: str = ""           # nombre de quien lo escribió, si la plataforma lo da
    original: dict[str, Any] = field(default_factory=dict, repr=False)
    adjuntos: list[Adjunto] = field(default_factory=list)
    # Entrante: traducción al castellano. Saliente: lo que escribimos en castellano
    # (el texto es la versión enviada al cliente).
    traduccion: str = ""
    idioma: str = ""          # idioma del texto (DeepL), p. ej. «EN»


@dataclass
class Conversacion:
    plataforma: str           # clave del conector («respondio», «ebay»…)
    id_externo: str           # id de la conversación (o del contacto) en la plataforma
    cliente: str              # nombre visible del cliente
    referencia: str = ""      # pedido, anuncio, teléfono… lo que ayude a identificarla
    fecha_ultimo: datetime | None = None
    ultimo_texto: str = ""
    ultima_direccion: str = ""
    no_leidos: int = 0
    estado_plataforma: str = ""   # tal como lo da la plataforma (open/closed, UNREAD…)
    url_portal: str = ""
    extra: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def clave(self) -> str:
        return f"{self.plataforma}:{self.id_externo}"

    @property
    def pendiente(self) -> bool:
        """Pendiente de responder = el último mensaje es del cliente."""
        return self.ultima_direccion == ENTRANTE


@runtime_checkable
class ConectorChat(Protocol):
    clave: str           # «respondio», «ebay»…
    nombre: str          # lo que se ve en pantalla
    capacidades: Capacidades

    def conversaciones(self, cli: httpx.Client, desde: datetime | None) -> list[Conversacion]:
        """Conversaciones con actividad desde ``desde`` (None = las recientes)."""
        ...

    def mensajes(self, cli: httpx.Client, conv: Conversacion) -> list[Mensaje]:
        """Todos los mensajes del hilo, del más antiguo al más nuevo."""
        ...

    def responder(self, cli: httpx.Client, conv: Conversacion, texto: str,
                  adjuntos: list[Path] | None = None) -> Mensaje:
        """Envía ``texto`` (y los ficheros de ``adjuntos``, si la plataforma los admite)
        al cliente. Solo se llama tras pulsar «Enviar» y confirmar."""
        ...


# --- Utilidades -------------------------------------------------------------------

def utc(fecha: datetime) -> datetime:
    return fecha.replace(tzinfo=timezone.utc) if fecha.tzinfo is None else fecha.astimezone(
        timezone.utc)


def fecha_iso(texto: str | None) -> datetime | None:
    """«2026-11-07T10:20:30.000Z» / «…+01:00» → datetime UTC. Vacío o raro → None."""
    if not texto:
        return None
    try:
        return utc(datetime.fromisoformat(str(texto).replace("Z", "+00:00")))
    except ValueError:
        return None


def fecha_epoch(valor: Any) -> datetime | None:
    """Segundos o milisegundos desde 1970 → datetime UTC."""
    try:
        n = float(valor)
    except (TypeError, ValueError):
        return None
    if n > 1e11:  # milisegundos
        n /= 1000
    return datetime.fromtimestamp(n, tz=timezone.utc)


def fusionar_mensajes(existentes: list[Mensaje], nuevos: list[Mensaje]) -> list[Mensaje]:
    """Une dos listas sin duplicar (mismo ``id_externo`` = mismo mensaje; gana el
    nuevo) y las ordena por fecha. Un webhook repetido o una segunda consulta
    no crean el mensaje dos veces."""
    por_id: dict[str, Mensaje] = {m.id_externo: m for m in existentes}
    for m in nuevos:
        previo = por_id.get(m.id_externo)
        # La traducción (y las miniaturas) se guardan: la plataforma no las da.
        if previo is not None:
            if not m.traduccion and previo.texto == m.texto:
                m.traduccion, m.idioma = previo.traduccion, m.idioma or previo.idioma
            locales = {a.url: a.local for a in previo.adjuntos if a.local}
            for a in m.adjuntos:
                a.local = a.local or locales.get(a.url, "")
        por_id[m.id_externo] = m
    # Un enviado con id provisional («local-…») sobra cuando ya ha llegado el real
    # (mismo texto, nuestro, de después o casi a la vez).
    reales = [m for m in por_id.values() if not m.id_externo.startswith(PREFIJO_LOCAL)]
    for k, m in list(por_id.items()):
        if not k.startswith(PREFIJO_LOCAL):
            continue
        real = next((r for r in reales if r.direccion == m.direccion
                     and r.texto.strip() == m.texto.strip()
                     and r.fecha >= m.fecha - timedelta(minutes=10)), None)
        if real is not None:
            if not real.traduccion:   # lo escrito en castellano no lo da la plataforma
                real.traduccion, real.idioma = m.traduccion, real.idioma or m.idioma
            del por_id[k]
    # A igual fecha (respond.io estima la de los entrantes) desempata el id:
    # numérico y creciente en respond.io («9» < «10» por longitud y luego texto).
    return sorted(por_id.values(), key=lambda m: (m.fecha, len(m.id_externo), m.id_externo))


def fusionar_conversaciones(existentes: list[Conversacion],
                            nuevas: list[Conversacion]) -> list[Conversacion]:
    """Igual que ``fusionar_mensajes`` pero por ``clave`` (plataforma + id)."""
    por_clave: dict[str, Conversacion] = {c.clave: c for c in existentes}
    for c in nuevas:
        por_clave[c.clave] = c
    return ordenar(list(por_clave.values()))


_MINIMO = datetime.min.replace(tzinfo=timezone.utc)


def ordenar(convs: list[Conversacion]) -> list[Conversacion]:
    """Primero las pendientes; dentro de cada grupo, la más reciente arriba."""
    return sorted(convs, key=lambda c: (not c.pendiente, -(c.fecha_ultimo or _MINIMO).timestamp()))
