"""Imágenes de los chats descargadas en ``%APPDATA%\\RecomotorAHK\\chats_media\\``
para enseñarlas dentro del hilo (QTextBrowser solo pinta ficheros locales).

Vídeos y audios no se descargan: se abren con un clic (navegador / reproductor).
Solo HTTPS, solo ``image/*`` y como mucho ``MAX_BYTES`` por imagen. Los ficheros
de más de ``DIAS_RETENCION`` días se borran (datos personales, RGPD).
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path

import httpx

from recomotor_conectors.chats.modelo import IMAGEN, Mensaje
from recomotor_conectors.credencials import appdata_dir

CARPETA = "chats_media"
MAX_BYTES = 8 * 1024 * 1024
MAX_POR_HILO = 40
DIAS_RETENCION = 90
_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}


def carpeta(base: Path | None = None) -> Path:
    d = (base or appdata_dir()) / CARPETA
    d.mkdir(parents=True, exist_ok=True)
    return d


def _nombre(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()


def descargar_imagenes(cli: httpx.Client, mensajes: list[Mensaje],
                       base: Path | None = None) -> None:
    """Rellena ``adjunto.local`` de las imágenes (descarga solo las que faltan).
    Un fallo con una imagen no para nada: se queda como enlace."""
    destino = carpeta(base)
    pendientes = [a for m in mensajes for a in m.adjuntos if a.tipo == IMAGEN][-MAX_POR_HILO:]
    for a in pendientes:
        if a.local and Path(a.local).exists():
            continue
        existentes = list(destino.glob(_nombre(a.url) + ".*"))
        if existentes:
            a.local = str(existentes[0])
            continue
        if not a.url.lower().startswith("https://"):
            continue
        try:
            with cli.stream("GET", a.url, timeout=30.0, follow_redirects=True) as r:
                tipo = r.headers.get("content-type", "").split(";")[0].strip().lower()
                if r.status_code != 200 or not tipo.startswith("image/"):
                    continue
                datos = bytearray()
                for trozo in r.iter_bytes():
                    datos.extend(trozo)
                    if len(datos) > MAX_BYTES:
                        break
                if len(datos) > MAX_BYTES:
                    continue
        except httpx.HTTPError:
            continue
        ruta = destino / (_nombre(a.url) + _EXT.get(tipo, ".img"))
        ruta.write_bytes(bytes(datos))
        a.local = str(ruta)


def purgar(base: Path | None = None, ahora: float | None = None) -> None:
    limite = (ahora or time.time()) - DIAS_RETENCION * 86400
    for f in carpeta(base).iterdir():
        try:
            if f.is_file() and f.stat().st_mtime < limite:
                f.unlink()
        except OSError:
            pass
