"""Quita los datos personales de un texto ANTES de guardarlo como ejemplo.

Lo que se tapa: correos, teléfonos, DNI/NIE/NIF/CIF, IBAN, direcciones (tipo de vía
+ nombre + número, en castellano, catalán, francés, italiano, portugués, inglés y
alemán), códigos postales que van con «CP» o detrás de una dirección, enlaces y los
nombres que se conocen (cliente y agentes). Las referencias de pieza, pedidos y
precios se quedan: son lo que da sentido a la respuesta y no identifican a nadie.

Las direcciones son lo más difícil de detectar solo con reglas: lo que no siga el
patrón «vía + nombre + número» puede escaparse. Por eso conviene revisar una muestra
de vez en cuando.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable

CLIENTE, AGENTE = "[CLIENTE]", "[AGENTE]"

_CORREO = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL = re.compile(r"\b(?:https?://|www\.)\S+", re.IGNORECASE)
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){3,7}(?:[ ]?[A-Z0-9]{1,4})?\b")
# DNI/NIF (8 cifras + letra), NIE (X/Y/Z + 7 cifras + letra), CIF (letra + 7 cifras + control).
_DOCUMENTO = re.compile(r"\b(?:\d{8}[-\s]?[A-Za-z]|[XYZxyz][-\s]?\d{7}[-\s]?[A-Za-z]"
                        r"|[ABCDEFGHJNPQRSUVWabcdefghjnpqrsuvw][-\s]?\d{7}[-\s]?[0-9A-Ja-j])\b")
# Teléfonos: con prefijo internacional, o 9 cifras que empiezan por 6/7/8/9 (juntas o
# en grupos). Las referencias de pieza (letras + cifras) y los precios no entran.
_TELEFONO = re.compile(r"(?<![\w€$.,])(?:\+|00)\d{1,3}[\s.-]?(?:\d[\s.-]?){6,12}\d(?!\w)"
                       r"|(?<![\w€$.,])[6789]\d{2}(?:[\s.-]?\d{2,3}){2,3}(?![\w€%])")
_VIAS = (r"c/|calle|carrer|avda\.?|avenida|av\.|avinguda|plaza|plaça|pza\.?|paseo|passeig|"
         r"ctra\.?|carretera|camino|camí|ronda|travesía|pol[ií]gono|urb\.?|"
         r"rue|avenue|boulevard|chemin|allée|impasse|route|"
         r"via|viale|piazza|corso|largo|rua|travessa|street|road|"
         r"stra(?:ss|ß)e|weg|platz")
_DIRECCION = re.compile(
    rf"(?:\b\d{{1,4}}[,\s]+)?(?<!\w)(?:{_VIAS})\s+[^\n,;.]{{1,40}}?,?\s*(?:n[ºo°.]?\s*)?\d+[a-zA-Z]?\b"
    r"(?:[,\s]+(?:\d{1,2}\s*[ºª°]\s*\d*\s*[ºª°]?|bajo|piso\s*\d+|puerta\s*\w+|esc\.?\s*\w+))*",
    re.IGNORECASE)
_CP = re.compile(r"\b(?:c\.\s?p\.|cp|código postal|code postal)\s*:?\s*\d{4,5}\b"
                 r"|\[DIRECCION\][,\s]+\d{5}\b", re.IGNORECASE)


def _sin_acentos(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto)
                   if unicodedata.category(c) != "Mn")


def _tapar_nombres(texto: str, nombres: Iterable[str], marca: str) -> str:
    """Nombre completo y cada palabra de 3+ letras, sin mayúsculas ni acentos."""
    piezas: set[str] = set()
    for nombre in nombres:
        nombre = (nombre or "").strip()
        if not nombre or nombre.startswith(("+", "[")) or nombre.lower() == "cliente":
            continue
        piezas.add(nombre)
        piezas.update(p for p in re.split(r"[\s._-]+", nombre) if len(p) >= 3 and p.isalpha())
    for pieza in sorted(piezas, key=len, reverse=True):
        base = _sin_acentos(texto)
        if len(base) != len(texto):
            # Algún carácter que al quitar el acento cambia de largo: sin normalizar.
            texto = re.sub(rf"(?<!\w){re.escape(pieza)}(?!\w)", marca, texto,
                           flags=re.IGNORECASE)
            continue
        patron = re.compile(rf"(?<!\w){re.escape(_sin_acentos(pieza))}(?!\w)", re.IGNORECASE)
        trozos, ultimo = [], 0
        for m in patron.finditer(base):
            trozos += [texto[ultimo:m.start()], marca]
            ultimo = m.end()
        texto = "".join(trozos) + texto[ultimo:]
    return texto


def anonimizar(texto: str, clientes: Iterable[str] = (), agentes: Iterable[str] = ()) -> str:
    if not texto:
        return ""
    texto = _CORREO.sub("[CORREO]", texto)
    texto = _URL.sub("[ENLACE]", texto)
    texto = _IBAN.sub("[IBAN]", texto)
    texto = _DOCUMENTO.sub("[DOCUMENTO]", texto)
    texto = _DIRECCION.sub("[DIRECCION]", texto)
    texto = _CP.sub(lambda m: "[DIRECCION]" if m.group(0).startswith("[DIRECCION]")
                    else "[CP]", texto)
    texto = _TELEFONO.sub("[TELEFONO]", texto)
    texto = _tapar_nombres(texto, agentes, AGENTE)
    texto = _tapar_nombres(texto, clientes, CLIENTE)
    return texto
