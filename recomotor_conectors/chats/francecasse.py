"""Chats de FranceCasse: «Messages» del portal de vendedor (pro.francecasse.fr,
módulo jmarketplace). Sin API: páginas HTML con la misma sesión que
``recomotor_conectors/marketplaces/francecasse/client.py``.

Visto de verdad (08/11/2026):

- Lista: ``GET /module/jmarketplace/sellermessages[?page=N]`` (20 por página, del
  último mensaje más nuevo al más viejo). Columnas: Référence, Motif, «id_order -
  REF» del pedido (si hay), État de la commande, Client, fecha de alta, fecha del
  último mensaje («dd/mm/aaaa - hh:mm», hora de España) y ``Voir`` →
  ``?id_seller_incidence=N``. Las no leídas llevan ``tr.not_readed_row``: no se
  abren al listar (abrirlas las marcaría como leídas en la web).
- Hilo: ``GET ?id_seller_incidence=N`` → ``div.message.customer|seller#message-ID``
  con ``.author`` (nombre y fecha), ``.description`` (ya en castellano: FranceCasse
  traduce al idioma del vendedor), ``.original-message`` (lo que escribió el
  cliente / lo que le llegó a él) y ``.attachment a`` (archivos, enlace público).
  Tabla de datos: Motif, pedido (``orders?id_order=N``), Produit…
- Responder: formulario ``POST`` multipart a la misma URL con ``id_incidence``,
  ``id_customer``, ``description`` y ``attachment`` (UN archivo) + ``submitResponse``.
  Se escribe en castellano y FranceCasse lo traduce al cliente.
- Archivar: ``POST`` ``id_incidence`` + ``submitArchiveIncidence`` (el botón
  «Archiver» de la web, tras su confirmación).

Las «Demande d'information» traen el «N.º de referencia interno de la pieza» =
``id_referencia_plataforma`` del ERP (comprobado con 125365).
"""

from __future__ import annotations

import mimetypes
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from bs4 import BeautifulSoup, NavigableString, Tag

from recomotor_conectors.chats.errores import ChatConectorError, SinCredencialesChatError
from recomotor_conectors.chats.modelo import (
    ARCHIVO,
    ENTRANTE,
    IMAGEN,
    SALIENTE,
    VIA_API,
    Adjunto,
    Capacidades,
    Conversacion,
    Mensaje,
    tipo_adjunto,
)

BASE_PRO = "https://pro.francecasse.fr"
URL_MENSAJES = f"{BASE_PRO}/module/jmarketplace/sellermessages"
VENTANA_DIAS = 30          # respondidas: las de estos días (las no leídas, siempre)
MAX_PAGINAS = 10
MAX_TEXTO = 4000
MAX_ADJUNTOS = 1           # el formulario tiene un solo «Fichier joint»
EXTENSIONES_ENVIO = (".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp")
MAX_BYTES_ADJUNTO = 8 * 1024 * 1024
IDIOMA = "ES"              # FranceCasse ya da los mensajes en castellano

_RE_FECHA = re.compile(r"(\d{2})/(\d{2})/(\d{4})\D+(\d{1,2}):(\d{2})")
_RE_INCIDENCIA = re.compile(r"id_seller_incidence=(\d+)")
_RE_ID_ORDER = re.compile(r"id_order=(\d+)")
_RE_PEDIDO = re.compile(r"^\s*(\d+)\s*-\s*([A-Z0-9]+)")
_RE_MENSAJE = re.compile(r"message-(\d+)")
_RE_ID_PIEZA = re.compile(
    r"(?:referencia\s+interno\s+de\s+la\s+pieza|(?:r[ée]f[ée]rence|id)\s+interne\s+de\s+la\s+"
    r"pi[èe]ce)"
    r"\s*:?\s*(\d{3,})", re.IGNORECASE)
_BLOQUES = {"p", "div", "li", "ul", "ol", "tr", "h1", "h2", "h3", "h4"}
# Motivos del formulario de FranceCasse (filtro de la lista), en castellano.
MOTIVOS = {"Demande d'information": "Consulta", "Réclamation": "Reclamación",
           "Rétractation": "Desistimiento", "Demande de facture": "Pide factura",
           "Prise en charge par la garantie du vendeur": "Garantía",
           "Remarques sur la commande": "Comentario del pedido", "Autres": "Otros"}


def fecha(texto: str) -> datetime | None:
    """«- 05/11/2026 - 11:18» (hora de España, la del PC) → UTC."""
    m = _RE_FECHA.search(texto or "")
    if not m:
        return None
    d, mes, a, h, mi = (int(x) for x in m.groups())
    try:
        return datetime(a, mes, d, h, mi).astimezone().astimezone(timezone.utc)
    except ValueError:
        return None


def texto_html(nodo: Tag | None) -> str:
    """Texto de un bloque HTML con los saltos de línea de la web (``<br>``, párrafos,
    listas), sin líneas vacías repetidas."""
    if nodo is None:
        return ""
    partes: list[str] = []

    def recorrer(n) -> None:
        for h in n.children:
            if isinstance(h, NavigableString):
                trozo = str(h)
                if trozo.strip():
                    inicio = " " if trozo[0].isspace() else ""
                    fin = " " if trozo[-1].isspace() else ""
                    partes.append(inicio + " ".join(trozo.split()) + fin)
            elif isinstance(h, Tag):
                if h.name == "br":
                    partes.append("\n")
                elif h.name in _BLOQUES:
                    partes.append("\n• " if h.name == "li" else "\n")
                    recorrer(h)
                    partes.append("\n")
                else:
                    recorrer(h)

    recorrer(nodo)
    # Sin líneas vacías: la web mete <p><br>…<br></p><br> en cada dato de las consultas.
    lineas = (" ".join(x.split()) for x in "".join(partes).split("\n"))
    return "\n".join(x for x in lineas if x and x != "•")


def id_pieza_en(texto: str) -> str:
    m = _RE_ID_PIEZA.search(texto or "")
    return m.group(1) if m else ""


def es_login(html: str) -> bool:
    return "login-form" in html and "sellermessages" not in html


def parsear_lista(html: str) -> tuple[list[dict], int]:
    """(filas, páginas). Cada fila: id, referencia, motivo, id_order, pedido,
    estado_pedido, cliente, creada, ultima (UTC), no_leida."""
    s = BeautifulSoup(html, "html.parser")
    filas = []
    for tr in s.select("table.table tbody tr"):
        tds = tr.find_all("td", recursive=False)
        enlace = tr.find("a", href=_RE_INCIDENCIA)
        if len(tds) < 7 or enlace is None:
            continue
        pedido = _RE_PEDIDO.match(tds[2].get_text(" ", strip=True))
        filas.append({
            "id": _RE_INCIDENCIA.search(enlace["href"]).group(1),
            "referencia": tds[0].get_text(" ", strip=True),
            "motivo": tds[1].get_text(" ", strip=True),
            "id_order": pedido.group(1) if pedido else "",
            "pedido": pedido.group(2) if pedido else "",
            "estado_pedido": tds[3].get_text(" ", strip=True),
            "cliente": " ".join(tds[4].get_text(" ", strip=True).split()),
            "creada": fecha(tds[5].get_text(" ", strip=True)),
            "ultima": fecha(tds[6].get_text(" ", strip=True)),
            "no_leida": "not_readed_row" in (tr.get("class") or []),
        })
    paginas = 1
    campo = s.select_one("input.input-pagination")
    if campo is not None:
        try:
            paginas = max(1, int(campo.get("max") or 1))
        except ValueError:
            pass
    return filas, paginas


def parsear_incidencia(html: str) -> dict:
    """datos (etiqueta → texto), id_order, id_customer y mensajes [{id, cliente,
    autor, fecha, texto, original, adjuntos [(url, nombre)]}]."""
    s = BeautifulSoup(html, "html.parser")
    datos: dict[str, str] = {}
    id_order = ""
    tabla = s.select_one(".incidence_messages table")
    if tabla is not None:
        for tr in tabla.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) == 2:
                datos[tds[0].get_text(" ", strip=True)] = " ".join(
                    tds[1].get_text(" ", strip=True).split())
                a = tds[1].find("a", href=_RE_ID_ORDER)
                if a is not None:
                    id_order = _RE_ID_ORDER.search(a["href"]).group(1)
    cliente_input = s.select_one("input[name=id_customer]")
    mensajes = []
    for div in s.select("#messages-container div.message"):
        m = _RE_MENSAJE.search(div.get("id") or "")
        autor_div = div.select_one(".author")
        autor_txt = " ".join(autor_div.get_text(" ", strip=True).split()) if autor_div else ""
        autor = re.sub(r"^(Client|Vendeur)\s+", "", autor_txt.split(" - ")[0]).strip()
        adjuntos = []
        for a in div.select(".attachment a[href]"):
            url = a["href"].replace("http://", "https://", 1)
            adjuntos.append((url, a.get_text(" ", strip=True) or url.rsplit("/", 1)[-1]))
        mensajes.append({
            "id": m.group(1) if m else "",
            "cliente": "customer" in (div.get("class") or []),
            "autor": autor,
            "fecha": fecha(autor_txt),
            "texto": texto_html(div.select_one(".description")),
            "original": texto_html(div.select_one(".original-message")),
            "adjuntos": adjuntos,
        })
    return {"datos": datos, "id_order": id_order,
            "id_customer": cliente_input.get("value", "") if cliente_input else "",
            "mensajes": mensajes}


def _es_curl_cffi(cli) -> bool:
    return type(cli).__module__.startswith("curl_cffi")


def _post_multipart(cli, url: str, campos: dict[str, str], boton: str,
                    archivo: tuple[str, bytes, str] | None, headers: dict[str, str]):
    """Como el navegador: los campos, el «Fichier joint» (vacío si no hay archivo) y
    el botón. curl-cffi no acepta ``files=`` (pide un CurlMime); httpx sí (tests)."""
    nombre, contenido, tipo = archivo or ("", b"", "application/octet-stream")
    if _es_curl_cffi(cli):
        from curl_cffi import CurlMime
        mime = CurlMime()
        try:
            for k, v in campos.items():
                mime.addpart(name=k, data=v.encode("utf-8"))
            mime.addpart(name="attachment", filename=nombre, content_type=tipo, data=contenido)
            mime.addpart(name=boton, data=b"")
            return cli.post(url, multipart=mime, headers=headers)
        finally:
            mime.close()
    return cli.post(url, data={**campos, boton: ""},
                    files={"attachment": (nombre, contenido, tipo)}, headers=headers)


class ConectorFranceCasse:
    clave = "francecasse"
    nombre = "FranceCasse"
    capacidades = Capacidades(leer=True, responder=True, via=VIA_API,
                              adjuntos=(IMAGEN, ARCHIVO))
    instantanea = True   # cada consulta devuelve la bandeja entera (ventana de días)

    def __init__(self, sesion=None, crear_cliente=None) -> None:
        from recomotor_conectors.marketplaces.francecasse import client as fc
        self._fc = fc
        if sesion is None:
            try:
                sesion = fc.SesionFranceCasse()
            except fc.SinCredencialesFranceCasseError as e:
                raise SinCredencialesChatError(str(e)) from None
        self._sesion = sesion
        self._crear_cliente = crear_cliente or fc.make_client   # imita a Chrome (Cloudflare)
        self._cli = None
        # id → (fecha del último mensaje, hilo leído): una respondida que no cambia no
        # se vuelve a abrir en cada actualización.
        self._hilos: dict[str, tuple[datetime | None, dict]] = {}

    # --- Sesión --------------------------------------------------------------
    def _cliente(self):
        if self._cli is None:
            self._cli = self._crear_cliente()
        return self._cli

    def _preparar(self) -> None:
        try:
            self._sesion.preparar(self._cliente())
        except self._fc.FranceCasseLoginError as e:
            raise ChatConectorError(str(e)) from None
        except self._fc._HTTP_ERRORS as e:
            raise ChatConectorError(f"FranceCasse: error de red: {e}") from None

    def _leer(self, params: dict | None = None) -> str:
        """Página de «Messages»; si la sesión ha caducado (sale el login), entra otra vez."""
        for intento in range(2):
            self._preparar()
            try:
                r = self._cliente().get(URL_MENSAJES, params=params or {})
            except self._fc._HTTP_ERRORS as e:
                raise ChatConectorError(f"FranceCasse: error de red: {e}") from None
            if r.status_code >= 400:
                raise ChatConectorError(f"FranceCasse: la web ha respondido HTTP {r.status_code}.")
            if not es_login(r.text):
                return r.text
            self._sesion._validated = False
        raise ChatConectorError("FranceCasse: la sesión no es válida.")

    def _escribir(self, enviar) -> str:
        """Un envío (formulario de la web). No se repite nunca: si la sesión había
        caducado, se dice y no se vuelve a mandar (podría duplicarse)."""
        self._preparar()
        try:
            r = enviar(self._cliente())
        except self._fc._HTTP_ERRORS as e:
            raise ChatConectorError(f"FranceCasse: error de red: {e}") from None
        if r.status_code >= 400:
            raise ChatConectorError(f"FranceCasse: la web ha respondido HTTP {r.status_code}.")
        if es_login(r.text):
            self._sesion._validated = False
            raise ChatConectorError("FranceCasse: la sesión había caducado; vuelve a intentarlo.")
        return r.text

    def _incidencia(self, id_: str) -> dict:
        return parsear_incidencia(self._leer({"id_seller_incidence": id_}))

    # --- Lectura --------------------------------------------------------------
    def _filas(self, limite: datetime) -> list[dict]:
        salida, paginas, pagina = [], 1, 1
        while pagina <= min(paginas, MAX_PAGINAS):
            filas, paginas = parsear_lista(self._leer({"page": str(pagina)} if pagina > 1
                                                      else None))
            salida += filas
            if not filas or all((f["ultima"] or limite) < limite for f in filas):
                break
            pagina += 1
        return salida

    def conversaciones(self, cli: httpx.Client, desde: datetime | None) -> list[Conversacion]:
        limite = datetime.now(timezone.utc) - timedelta(days=VENTANA_DIAS)
        salida = []
        for f in self._filas(limite):
            if f["no_leida"]:
                # Mensaje nuevo del cliente: pendiente sin abrirla (se marcaría leída).
                salida.append(self._conv(f, None))
            elif f["ultima"] and f["ultima"] >= limite:
                previo = self._hilos.get(f["id"])
                if previo is None or previo[0] != f["ultima"]:
                    previo = (f["ultima"], self._incidencia(f["id"]))
                    self._hilos[f["id"]] = previo
                salida.append(self._conv(f, previo[1]))
        return salida

    def _conv(self, f: dict, hilo: dict | None) -> Conversacion:
        mensajes = (hilo or {}).get("mensajes") or []
        ultimo = mensajes[-1] if mensajes else None
        pendiente = f["no_leida"] or bool(ultimo and ultimo["cliente"])
        datos = (hilo or {}).get("datos") or {}
        id_pieza = next((p for m in mensajes if m["cliente"]
                         for p in (id_pieza_en(m["texto"]) or id_pieza_en(m["original"]),)
                         if p), "")
        producto = datos.get("Produit", "")
        referencia = " · ".join(x for x in (
            f"ID {id_pieza}" if id_pieza else "", MOTIVOS.get(f["motivo"], f["motivo"]),
            f"Pedido {f['id_order']} - {f['pedido']}" if f["pedido"] else "", producto) if x)
        if ultimo:
            texto = ultimo["texto"] or ("📎 " + ultimo["adjuntos"][0][1] if ultimo["adjuntos"]
                                        else "")
        else:
            motivo = MOTIVOS.get(f["motivo"], f["motivo"])
            texto = (f"Mensaje nuevo del cliente ({motivo})" if motivo
                     else "Mensaje nuevo del cliente")
        return Conversacion(
            plataforma=self.clave, id_externo=f["id"], cliente=f["cliente"] or "Cliente",
            referencia=referencia, fecha_ultimo=(ultimo or {}).get("fecha") or f["ultima"],
            ultimo_texto=" ".join(texto.split())[:300],
            ultima_direccion=ENTRANTE if pendiente else SALIENTE,
            no_leidos=1 if f["no_leida"] else 0,
            estado_plataforma=("Sin leer" if f["no_leida"] else
                               "Sin responder" if pendiente else "Respondida"),
            extra={k: v for k, v in (
                ("motivo", f["motivo"]), ("id_order", f["id_order"] or (hilo or {}).get(
                    "id_order", "")), ("pedido", f["pedido"]),
                ("estado_pedido", f["estado_pedido"]), ("referencia_fc", f["referencia"]),
                ("id_pieza", id_pieza), ("producto", producto),
                ("idioma", IDIOMA)) if v})

    def mensajes(self, cli: httpx.Client, conv: Conversacion) -> list[Mensaje]:
        hilo = self._incidencia(conv.id_externo)
        if hilo["mensajes"]:
            self._hilos[conv.id_externo] = (conv.fecha_ultimo, hilo)
        # Lo que solo se ve dentro (las no leídas no se abren al listar).
        nuevo = self._conv({"id": conv.id_externo, "cliente": conv.cliente,
                            "motivo": conv.extra.get("motivo", ""),
                            "id_order": conv.extra.get("id_order", ""),
                            "pedido": conv.extra.get("pedido", ""),
                            "estado_pedido": conv.extra.get("estado_pedido", ""),
                            "referencia": conv.extra.get("referencia_fc", ""),
                            "ultima": conv.fecha_ultimo, "no_leida": False}, hilo)
        conv.referencia = nuevo.referencia or conv.referencia
        for k in ("id_pieza", "producto", "id_order"):
            if nuevo.extra.get(k):
                conv.extra[k] = nuevo.extra[k]
        conv.extra["idioma"] = IDIOMA
        conv.no_leidos = 0
        salida = []
        for i, m in enumerate(hilo["mensajes"]):
            if m["fecha"] is None:
                continue
            salida.append(Mensaje(
                id_externo=f"fc-{m['id'] or i}", direccion=ENTRANTE if m["cliente"] else SALIENTE,
                texto=m["texto"], fecha=m["fecha"], autor=m["autor"] if m["cliente"] else "",
                original={"original": m["original"]} if m["original"] else {},
                adjuntos=[Adjunto(tipo_adjunto("", nombre or url), url, nombre)
                          for url, nombre in m["adjuntos"]],
                idioma=IDIOMA))
        return salida

    # --- Escritura ------------------------------------------------------------
    @staticmethod
    def _validar_adjuntos(rutas: list[Path]) -> None:
        if len(rutas) > MAX_ADJUNTOS:
            raise ValueError("FranceCasse: un solo archivo por mensaje.")
        for r in rutas:
            if r.suffix.lower() not in EXTENSIONES_ENVIO:
                raise ValueError(f"{r.name}: en FranceCasse solo imágenes y PDF.")
            if not r.is_file():
                raise ValueError(f"No se encuentra {r}.")
            if r.stat().st_size > MAX_BYTES_ADJUNTO:
                raise ValueError(f"{r.name} pasa de 8 MB.")

    @staticmethod
    def _url(conv: Conversacion) -> str:
        return f"{URL_MENSAJES}?id_seller_incidence={conv.id_externo}"

    def responder(self, cli: httpx.Client, conv: Conversacion, texto: str,
                  adjuntos=None) -> Mensaje:
        rutas = [Path(a) for a in adjuntos or []]
        self._validar_adjuntos(rutas)
        texto = (texto or "").strip()
        if not texto and not rutas:
            raise ValueError("El mensaje está vacío.")
        if len(texto) > MAX_TEXTO:
            raise ValueError(f"FranceCasse: como mucho {MAX_TEXTO} caracteres "
                             f"(este tiene {len(texto)}).")
        antes = self._incidencia(conv.id_externo)      # id_customer y lo que ya había
        if not antes["id_customer"]:
            raise ChatConectorError("FranceCasse: no se encuentra el formulario de respuesta.")
        vistos = {m["id"] for m in antes["mensajes"]}
        archivo = None
        if rutas:
            r = rutas[0]
            archivo = (r.name, r.read_bytes(),
                       mimetypes.guess_type(r.name)[0] or "application/octet-stream")
        campos = {"id_incidence": conv.id_externo, "id_customer": antes["id_customer"],
                  "description": texto}
        url = self._url(conv)
        cabeceras = {"Referer": url, "Origin": BASE_PRO}
        html = self._escribir(lambda c: _post_multipart(c, url, campos, "submitResponse",
                                                        archivo, cabeceras))
        despues = (parsear_incidencia(html) if "messages-container" in html
                   else self._incidencia(conv.id_externo))
        nuevo = next((m for m in reversed(despues["mensajes"])
                      if not m["cliente"] and m["id"] not in vistos), None)
        if nuevo is None:
            raise ChatConectorError("FranceCasse no ha guardado el mensaje: revísalo en la web "
                                    "antes de volver a enviarlo.")
        return Mensaje(id_externo=f"fc-{nuevo['id']}", direccion=SALIENTE,
                       texto=nuevo["texto"] or texto,
                       fecha=nuevo["fecha"] or datetime.now(timezone.utc), autor="VOTools",
                       original={"original": nuevo["original"]} if nuevo["original"] else {},
                       adjuntos=[Adjunto(tipo_adjunto("", n or u), u, n)
                                 for u, n in nuevo["adjuntos"]], idioma=IDIOMA)

    def cerrar(self, cli: httpx.Client, conv: Conversacion) -> None:
        """«Archiver» de la web."""
        url = self._url(conv)
        datos = {"id_incidence": conv.id_externo, "submitArchiveIncidence": ""}
        self._escribir(lambda c: c.post(url, data=datos,
                                        headers={"Referer": url, "Origin": BASE_PRO}))
        self._hilos.pop(conv.id_externo, None)
