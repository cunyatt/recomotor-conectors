"""Traducciones de los chats con DeepL (decisión del usuario 07/11/2026).

- Lo que escribe el cliente se traduce al castellano (si no está ya en castellano).
- Lo que respondemos (en castellano) se traduce al idioma del cliente antes de
  enviarlo; quien envía ve las dos versiones al confirmar. Con clientes que
  escriben en castellano no se traduce nada.

API oficial de DeepL (v2): ``POST /v2/translate`` con
``Authorization: DeepL-Auth-Key <clave>`` y JSON ``{text: [...], target_lang,
source_lang?}`` → ``{translations: [{detected_source_language, text}]}``. Las
claves del plan gratuito acaban en ``:fx`` y van a ``api-free.deepl.com``.
**Sin probar contra la API real** hasta tener la clave.

Credencial (cuenta de empresa): ``%APPDATA%\\RecomotorAHK\\cred_deepl.json``
``{"api_key"}``. Nunca sale en un error.
"""

from __future__ import annotations

import httpx

from recomotor_conectors.chats.errores import ChatConectorError, SinCredencialesChatError
from recomotor_conectors.credencials import appdata_dir, leer_json

FICHERO = "cred_deepl.json"
URL_PRO = "https://api.deepl.com/v2/translate"
URL_GRATIS = "https://api-free.deepl.com/v2/translate"
CASTELLANO = "ES"
_TIMEOUT = 30.0
_MAX_TEXTOS = 50                 # textos por petición

NOMBRES = {"ES": "castellano", "EN": "inglés", "FR": "francés", "DE": "alemán",
           "IT": "italiano", "PT": "portugués", "NL": "neerlandés", "PL": "polaco",
           "RO": "rumano", "CS": "checo", "SV": "sueco", "DA": "danés", "FI": "finés",
           "EL": "griego", "HU": "húngaro", "SK": "eslovaco", "SL": "esloveno",
           "BG": "búlgaro", "LT": "lituano", "LV": "letón", "ET": "estonio",
           "UK": "ucraniano", "RU": "ruso", "TR": "turco", "AR": "árabe", "ZH": "chino",
           "JA": "japonés", "KO": "coreano", "NB": "noruego", "ID": "indonesio"}
# DeepL pide variante en algunos idiomas de DESTINO.
_DESTINO = {"EN": "EN-GB", "PT": "PT-PT"}


def base(idioma: str) -> str:
    return (idioma or "").upper().split("-")[0]


def nombre(idioma: str) -> str:
    b = base(idioma)
    return NOMBRES.get(b, b or "desconocido")


def cargar_clave() -> str:
    clave = str(leer_json(appdata_dir() / FICHERO).get("api_key") or "").strip()
    if not clave:
        raise SinCredencialesChatError("Falta la clave de DeepL (Contraseñas… → DeepL).")
    return clave


def disponible() -> bool:
    try:
        cargar_clave()
    except SinCredencialesChatError:
        return False
    return True


class Traductor:
    def __init__(self, clave: str | None = None) -> None:
        self._clave = clave or cargar_clave()
        self._url = URL_GRATIS if self._clave.endswith(":fx") else URL_PRO

    def _secretos(self, texto: str) -> str:
        return texto.replace(self._clave, "<oculto>")

    def traducir(self, cli: httpx.Client, textos: list[str], destino: str,
                 origen: str = "") -> list[tuple[str, str]]:
        """[(traducción, idioma detectado del original)] en el mismo orden."""
        salida: list[tuple[str, str]] = []
        objetivo = _DESTINO.get(base(destino), base(destino))
        for i in range(0, len(textos), _MAX_TEXTOS):
            cuerpo: dict = {"text": textos[i:i + _MAX_TEXTOS], "target_lang": objetivo}
            if origen:
                cuerpo["source_lang"] = base(origen)
            try:
                r = cli.post(self._url, json=cuerpo, timeout=_TIMEOUT,
                             headers={"Authorization": f"DeepL-Auth-Key {self._clave}"})
            except httpx.HTTPError as e:
                raise ChatConectorError(self._secretos(f"DeepL: error de red: {e}")) from None
            if r.status_code == 403:
                raise ChatConectorError("DeepL: clave no válida (Contraseñas… → DeepL).")
            if r.status_code == 456:
                raise ChatConectorError("DeepL: se ha acabado el cupo de caracteres del mes.")
            if r.status_code >= 400:
                raise ChatConectorError(self._secretos(
                    f"DeepL: HTTP {r.status_code}: {r.text[:200]}"))
            for t in (r.json().get("translations") or []):
                salida.append((str(t.get("text") or ""),
                               base(str(t.get("detected_source_language") or ""))))
        return salida
