"""Utilitats compartides: paths APPDATA, lectura robusta de JSON i credencials.

Credencials (``leer_cred``): primer les variables d'entorn, després el fitxer.

- Fitxer: ``%APPDATA%\\RecomotorAHK\\cred_<nom>.json`` (Linux: ``~/.config/RecomotorAHK/``). És el que fa
  servir VOTools al PC.
- Entorn: ``CRED_<NOM>__<CAMP>=valor``, amb ``<NOM>`` el nom del fitxer sense ``cred_`` ni ``.json``, en
  majúscules, i ``__`` per separar el camp (i els nivells, si el JSON en té). Per exemple,
  ``cred_ebay.json`` → ``CRED_EBAY__APP_ID``, ``CRED_EBAY__CERT_ID``, ``CRED_EBAY__REFRESH_TOKEN``. És el que fa
  servir el servidor (el ``.env`` de la safata). Els camps es llegeixen en minúscules.

Si hi ha alguna variable ``CRED_<NOM>__*`` amb valor, el fitxer no es llegeix: no es barregen les dues fonts.

Per passar els fitxers d'un PC a línies de ``.env``::

    python -m recomotor_conectors.credencials ebay respondio > cred.env

(escriu secrets: copia'ls només al ``.env`` del servidor i esborra ``cred.env``).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PREFIX_ENTORN = "CRED_"
SEPARADOR = "__"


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


def _nom(fichero: str) -> str:
    """``cred_ovoko_web.json`` → ``OVOKO_WEB``."""
    nom = Path(fichero).name
    if nom.endswith(".json"):
        nom = nom[: -len(".json")]
    if nom.startswith("cred_"):
        nom = nom[len("cred_"):]
    return nom.upper()


def prefijo_entorno(fichero: str) -> str:
    """Prefix de les variables d'entorn d'un fitxer de credencials (``CRED_EBAY__``)."""
    return f"{PREFIX_ENTORN}{_nom(fichero)}{SEPARADOR}"


def cred_de_entorno(fichero: str) -> dict:
    """Credencials de l'entorn (``CRED_<NOM>__<CAMP>``); ``{}`` si no n'hi ha cap."""
    prefijo = prefijo_entorno(fichero)
    datos: dict = {}
    for clave, valor in os.environ.items():
        clave_mayus = clave.upper()  # a Windows os.environ ja és en majúscules
        if not clave_mayus.startswith(prefijo) or not valor.strip():
            continue
        ruta = [p.lower() for p in clave_mayus[len(prefijo):].split(SEPARADOR) if p]
        if not ruta:
            continue
        nodo = datos
        for parte in ruta[:-1]:
            siguiente = nodo.get(parte)
            if not isinstance(siguiente, dict):
                siguiente = nodo[parte] = {}
            nodo = siguiente
        nodo[ruta[-1]] = valor.strip()
    return datos


def leer_cred(fichero: str) -> dict:
    """Credencials d'un fitxer ``cred_*.json``: de l'entorn si n'hi ha, si no del fitxer d'APPDATA."""
    return cred_de_entorno(fichero) or leer_json(appdata_dir() / fichero)


def origen_cred(fichero: str) -> str:
    """Per als missatges d'error: d'on s'esperaven les credencials (sense valors)."""
    return f"{appdata_dir() / fichero} o les variables {prefijo_entorno(fichero)}*"


def lineas_entorno(fichero: str, datos: dict) -> list[str]:
    """Línies ``.env`` equivalents a un JSON de credencials (valors no buits; sense llistes)."""
    salida: list[str] = []

    def recorrer(nodo: dict, prefijo: str) -> None:
        for clave, valor in nodo.items():
            nombre = f"{prefijo}{str(clave).upper()}"
            if isinstance(valor, dict):
                recorrer(valor, nombre + SEPARADOR)
            elif isinstance(valor, (list, tuple)) or valor is None:
                continue
            else:
                texto = str(valor).strip()
                if texto and "\n" not in texto:
                    salida.append(f"{nombre}={texto}")

    recorrer(datos, prefijo_entorno(fichero))
    return salida


def main(argv: list[str] | None = None) -> int:
    noms = sys.argv[1:] if argv is None else argv
    if not noms:
        print("Ús: python -m recomotor_conectors.credencials ebay respondio ovoko_web ...", file=sys.stderr)
        return 2
    for nom in noms:
        fichero = nom if nom.endswith(".json") else f"cred_{nom.removeprefix('cred_')}.json"
        datos = leer_json(appdata_dir() / fichero)
        if not datos:
            print(f"# {fichero}: no existeix o és buit", file=sys.stderr)
            continue
        print(f"# {fichero}")
        print("\n".join(lineas_entorno(fichero, datos)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
