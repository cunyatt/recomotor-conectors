"""Utilitats compartides: paths APPDATA i lectura robusta de JSON."""

import json
import os
from pathlib import Path


def appdata_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / ".config")
    d = Path(base) / "RecomotorAHK"
    d.mkdir(parents=True, exist_ok=True)
    return d


def leer_json(p: Path) -> dict:
    if not p.exists():
        return {}
    try:
        raw = p.read_bytes()
    except OSError:
        return {}
    for enc in ("utf-8-sig", "utf-16", "utf-8", "latin-1"):
        try:
            data = json.loads(raw.decode(enc))
            if isinstance(data, dict):
                return data
        except (UnicodeDecodeError, json.JSONDecodeError, LookupError):
            continue
    return {}
