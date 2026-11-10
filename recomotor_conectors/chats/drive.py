"""Enlace público temporal en Google Drive para los archivos que se envían por
respond.io (sin coste: Drive de la cuenta de Workspace; decisión 07/11/2026).

Por qué: la Developer API de respond.io solo acepta adjuntos como URL pública
propia. Probado de verdad 07/11/2026: una imagen de Drive compartida «cualquier
persona con el enlace», enviada con la URL de descarga directa
``https://drive.usercontent.google.com/download?id=<id>&export=download``
(devuelve ``image/jpeg`` sin página intermedia), llegó al WhatsApp («delivered»
en ~20 s).

Drive API v3 (oficial), con el mismo OAuth que Gmail (``recomotor_conectors.correo.gmail``, ámbito
``drive.file`` = solo lo que crea VOTools):

- Subir: ``POST https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart``
  (multipart/related: metadatos JSON + el fichero) → ``{id}``.
- Compartir: ``POST /drive/v3/files/{id}/permissions {role: reader, type: anyone}``.
- Borrar: ``DELETE /drive/v3/files/{id}`` a las ``HORAS_VIDA`` horas (respond.io y
  WhatsApp lo descargan en segundos). Como respond.io guarda nuestra URL, después
  su web ya no lo enseña; VOTools sí, con la copia de ``chats_media``.

Probado de punta a punta 07/11/2026: imagen subida desde VOTools a Drive,
compartida y enviada por respond.io → «delivered» en el WhatsApp de prueba.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from recomotor_conectors.chats.errores import ChatConectorError, SinCredencialesChatError
from recomotor_conectors.correo import gmail
from recomotor_conectors.credencials import appdata_dir

API = "https://www.googleapis.com/drive/v3"
SUBIDA = "https://www.googleapis.com/upload/drive/v3/files"
DESCARGA = "https://drive.usercontent.google.com/download?id={id}&export=download"
# Imágenes: el servidor de imágenes de Google. Visto de verdad 07/11/2026: la URL de
# DESCARGA lleva «Cross-Origin-Resource-Policy: same-site» y la web de respond.io
# (que no copia el archivo, guarda nuestra URL) la pintaba rota; esta da la misma
# imagen «inline» y sin esa cabecera. No es una API documentada.
IMAGEN = "https://lh3.googleusercontent.com/d/{id}"
REGISTRO = "chats_drive.json"
HORAS_VIDA = 2               # decisión del usuario 07/11/2026: como mucho 2 horas
_TIMEOUT = 120.0


def disponible() -> bool:
    """Cliente OAuth + autorización de este PC con permiso de Drive."""
    try:
        gmail.cargar_cliente()
    except gmail.SinClienteGmailError:
        return False
    return gmail.autorizado() and gmail.tiene_permiso_drive()


class DriveTemporal:
    def __init__(self, sesion: gmail.SesionGmail | None = None,
                 registro: Path | None = None) -> None:
        if sesion is None:
            if not gmail.tiene_permiso_drive():
                raise SinCredencialesChatError(
                    "Falta el permiso de Google Drive: en «Correos», pulsa «Conectar Gmail» "
                    "otra vez y acepta Drive.")
            try:
                sesion = gmail.SesionGmail()
            except gmail.GmailError as e:
                raise SinCredencialesChatError(str(e)) from None
        self._sesion = sesion
        self._registro = registro or appdata_dir() / REGISTRO

    def _cabecera(self, cli: httpx.Client) -> dict:
        try:
            return {"Authorization": f"Bearer {self._sesion.token(cli)}"}
        except gmail.GmailError as e:
            raise ChatConectorError(f"Google Drive: {e}") from None

    # --- Registro de lo subido (para borrarlo después) ------------------------
    def _leer(self) -> list[dict]:
        try:
            datos = json.loads(self._registro.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [x for x in datos.get("pendientes") or [] if isinstance(x, dict) and x.get("id")]

    def _escribir(self, pendientes: list[dict]) -> None:
        self._registro.write_text(json.dumps({"pendientes": pendientes}), encoding="utf-8")

    # --- Subir y compartir ----------------------------------------------------
    def subir(self, cli: httpx.Client, ruta: Path, tipo_mime: str) -> str:
        """Sube el fichero, lo comparte con enlace y devuelve la URL de descarga."""
        limite = "votools" + uuid.uuid4().hex
        metadatos = json.dumps({"name": f"votools-{uuid.uuid4().hex[:8]}-{ruta.name}"})
        tipo = tipo_mime or "application/octet-stream"
        cuerpo = (f"--{limite}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                  f"{metadatos}\r\n--{limite}\r\nContent-Type: {tipo}\r\n\r\n").encode() \
            + ruta.read_bytes() + f"\r\n--{limite}--\r\n".encode()
        try:
            r = cli.post(SUBIDA, params={"uploadType": "multipart", "fields": "id"},
                         timeout=_TIMEOUT, content=cuerpo,
                         headers={**self._cabecera(cli),
                                  "Content-Type": f"multipart/related; boundary={limite}"})
            fid = (r.json() or {}).get("id") if r.status_code in (200, 201) else None
            if not fid:
                raise ChatConectorError(f"Google Drive: no se ha podido subir {ruta.name} "
                                        f"(HTTP {r.status_code}).")
            p = cli.post(f"{API}/files/{fid}/permissions", timeout=_TIMEOUT,
                         json={"role": "reader", "type": "anyone"}, headers=self._cabecera(cli))
        except httpx.HTTPError as e:
            raise ChatConectorError(f"Google Drive: error de red con {ruta.name}: {e}") from None
        self._escribir(self._leer() + [{"id": fid,
                                         "subido": datetime.now(timezone.utc).isoformat()}])
        if p.status_code not in (200, 201):
            raise ChatConectorError("Google Drive: no deja compartir el archivo con enlace "
                                    f"(HTTP {p.status_code}); puede que la empresa lo tenga "
                                    "bloqueado en Workspace.")
        es_imagen = tipo.startswith("image/")
        return (IMAGEN if es_imagen else DESCARGA).format(id=fid)

    def limpiar(self, cli: httpx.Client, ahora: datetime | None = None) -> int:
        """Borra de Drive lo subido hace más de ``HORAS_VIDA`` horas. Devuelve cuántos."""
        ahora = ahora or datetime.now(timezone.utc)
        quedan, borrados = [], 0
        for x in self._leer():
            try:
                subido = datetime.fromisoformat(str(x.get("subido")))
            except ValueError:
                subido = ahora
            if ahora - subido < timedelta(hours=HORAS_VIDA):
                quedan.append(x)
                continue
            try:
                r = cli.delete(f"{API}/files/{x['id']}", timeout=_TIMEOUT,
                               headers=self._cabecera(cli))
            except httpx.HTTPError:
                quedan.append(x)
                continue
            if r.status_code in (200, 204, 404):   # 404: ya no estaba
                borrados += 1
            else:
                quedan.append(x)
        self._escribir(quedan)
        return borrados
