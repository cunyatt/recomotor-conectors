"""Copia local de la bandeja: ``%APPDATA%\\RecomotorAHK\\chats_cache.json``.

Solo es una caché de este PC (para abrir rápido y no pedir todo cada 5 min);
la verdad está en cada plataforma. Se puede borrar sin perder nada.

Datos personales (RGPD): se guarda lo mínimo para pintar la bandeja (nombre,
referencia, textos) y se descartan las conversaciones sin actividad en
``DIAS_RETENCION`` días. El JSON original de la API no se guarda.
"""

from __future__ import annotations

import json
import threading
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from recomotor_conectors.chats.modelo import (
    Adjunto,
    Conversacion,
    Mensaje,
    fecha_iso,
    fusionar_conversaciones,
    fusionar_mensajes,
)
from recomotor_conectors.credencials import appdata_dir

_CERROJO = threading.Lock()
FICHERO = "chats_cache.json"
# 2 (07/11/2026): eBay pasa a la Trading API y cambia el id de sus conversaciones;
# una caché de la versión 1 se descarta entera (se vuelve a pedir todo).
VERSION = 2
DIAS_RETENCION = 90


def _a_dict(obj) -> dict:
    datos = asdict(obj)
    datos.pop("original", None)  # nunca el JSON completo de la API
    for k, v in list(datos.items()):
        if isinstance(v, datetime):
            datos[k] = v.isoformat()
    return datos


def _conv(d: dict) -> Conversacion:
    d = dict(d)
    d["fecha_ultimo"] = fecha_iso(d.get("fecha_ultimo"))
    campos = Conversacion.__dataclass_fields__
    return Conversacion(**{k: v for k, v in d.items() if k in campos})


def _msg(d: dict) -> Mensaje | None:
    fecha = fecha_iso(d.get("fecha"))
    if fecha is None or not d.get("id_externo"):
        return None
    adjuntos = [Adjunto(tipo=str(a.get("tipo") or ""), url=str(a.get("url") or ""),
                        nombre=str(a.get("nombre") or ""), local=str(a.get("local") or ""))
                for a in d.get("adjuntos") or [] if isinstance(a, dict) and a.get("url")]
    return Mensaje(id_externo=str(d["id_externo"]), direccion=str(d.get("direccion") or ""),
                   texto=str(d.get("texto") or ""), fecha=fecha, autor=str(d.get("autor") or ""),
                   adjuntos=adjuntos, traduccion=str(d.get("traduccion") or ""),
                   idioma=str(d.get("idioma") or ""))


class CacheChats:
    def __init__(self, ruta: Path | None = None) -> None:
        self.ruta = ruta or appdata_dir() / FICHERO
        self.conversaciones: list[Conversacion] = []
        self.mensajes: dict[str, list[Mensaje]] = {}
        self.ultima_consulta: dict[str, datetime] = {}   # por plataforma
        self.cargar()

    # --- Disco ----------------------------------------------------------------
    def cargar(self) -> None:
        try:
            datos = json.loads(self.ruta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(datos, dict) or datos.get("version") != VERSION:
            return
        self.conversaciones = [_conv(c) for c in datos.get("conversaciones") or []
                               if isinstance(c, dict) and c.get("id_externo")]
        self.mensajes = {k: [m for m in (_msg(x) for x in v or []) if m]
                         for k, v in (datos.get("mensajes") or {}).items()}
        self.ultima_consulta = {}
        for k, v in (datos.get("ultima_consulta") or {}).items():
            fecha = fecha_iso(v)
            if fecha:
                self.ultima_consulta[k] = fecha

    def guardar(self, ahora: datetime | None = None) -> None:
        # La pantalla actualiza la lista y carga hilos en hilos de trabajo distintos.
        with _CERROJO:
            self._guardar(ahora)

    def _guardar(self, ahora: datetime | None) -> None:
        self.purgar(ahora)
        datos = {
            "version": VERSION,
            "conversaciones": [_a_dict(c) for c in self.conversaciones],
            "mensajes": {k: [_a_dict(m) for m in v] for k, v in self.mensajes.items()},
            "ultima_consulta": {k: v.isoformat() for k, v in self.ultima_consulta.items()},
        }
        tmp = self.ruta.with_suffix(".tmp")
        tmp.write_text(json.dumps(datos, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.ruta)

    def purgar(self, ahora: datetime | None = None) -> None:
        limite = (ahora or datetime.now(timezone.utc)) - timedelta(days=DIAS_RETENCION)
        vivas = [c for c in self.conversaciones if c.fecha_ultimo and c.fecha_ultimo >= limite]
        claves = {c.clave for c in vivas}
        self.conversaciones = vivas
        self.mensajes = {k: v for k, v in self.mensajes.items() if k in claves}

    # --- Datos ----------------------------------------------------------------
    def poner_conversaciones(self, nuevas: list[Conversacion]) -> None:
        self.conversaciones = fusionar_conversaciones(self.conversaciones, nuevas)

    def reemplazar_plataforma(self, plataforma: str, nuevas: list[Conversacion]) -> None:
        """Para las plataformas que dan SIEMPRE la lista completa de abiertas: las
        que ya no vienen se han cerrado y salen de la bandeja (con sus mensajes)."""
        claves = {c.clave for c in nuevas}
        fuera = {c.clave for c in self.conversaciones
                 if c.plataforma == plataforma and c.clave not in claves}
        self.conversaciones = [c for c in self.conversaciones if c.clave not in fuera]
        for clave in fuera:
            self.mensajes.pop(clave, None)
        self.poner_conversaciones(nuevas)

    def poner_mensajes(self, clave: str, nuevos: list[Mensaje]) -> list[Mensaje]:
        self.mensajes[clave] = fusionar_mensajes(self.mensajes.get(clave, []), nuevos)
        return self.mensajes[clave]

    def conversacion(self, clave: str) -> Conversacion | None:
        return next((c for c in self.conversaciones if c.clave == clave), None)
