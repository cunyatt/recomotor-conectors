"""Chats de Opisto: las «demandes d'information» de Opisto Connect.

Capturado de verdad con mitmproxy (08/11/2026, Opisto Connect 3.11.6.2). Mismo
envoltorio WCF/XML y mismo login que ``recomotor_conectors/marketplaces/opisto/client.py``:

- Lista: ``GetInformationRequests(SearchFilter{CasseID, EndDate, RequestTypeArray
  [1, 2], StartDate}, DateTime 9999-12-31…)`` → ``PartInfoRequest{Id, Client{Prenom,
  Nom, Mail…}, ClientState, CasseState, CreationDate, FirstMessagePreview,
  GlobalRequestID, LastUpdateDate, Part{Id, Nom, Marque, ModeleAlim, GalaxyId…}}``.
  ``CasseState`` = «Acknowledged» cuando el desguace ya la cerró; abiertas = sin él.
- Hilo: ``GetMessages(casse, id, página 0, 1…, 25)`` → ``RequestMessage{Date,
  IsRead, Message, SentByClient}`` (la app pide páginas hasta que llega una vacía).
- Responder: ``PostMessage(casse, id, texto)`` → ``RequestMessage{Id, Date}``. Opisto
  Connect no deja adjuntar nada (usuario 08/11/2026): solo texto.
- Cerrar: ``UpdateRequest(casse, PartInfoRequest)`` con la consulta ENTERA tal como
  llega en la lista y ``CasseState`` = «Acknowledged» (único cambio real; el
  ``Emplacement`` traducido de la captura es ruido del cliente).

Estados (captura real del 12/11/2026, Opisto Connect 3.11.6.2):

- ``CasseState`` vacío = «Para leer»; «Acknowledged» = «Leído». Lo pone el
  ``UpdateRequest`` de «Guardar y cerrar» con «Marcar como leído al cerrar»: cerrar la
  consulta en Opisto Connect ES marcarla como leída. Abrirla (``GetMessages``) no cambia
  nada.
- La lista solo trae las leídas con ``IncludeReadRequest`` = true en el filtro («Incluir
  las solicitudes leídas»).
- ``ClientState`` lleva banderas separadas por espacios: «Acknowledged Closed» =
  «Cerrada por el internauta». No hay que contestarlas.

Las fechas llegan sin zona: son hora de España (la del PC).
"""

from __future__ import annotations

import copy
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import httpx

from recomotor_conectors.chats.errores import ChatConectorError, SinCredencialesChatError
from recomotor_conectors.chats.modelo import ENTRANTE, SALIENTE, VIA_API, Capacidades, Conversacion, Mensaje

NS_EXCHANGE = "http://schemas.datacontract.org/2004/07/Opisto.Shared.Models.Specific.Exchange"
NS_MODELS = "http://schemas.datacontract.org/2004/07/Opisto.Shared.Models"
NS_Z = "http://schemas.microsoft.com/2003/10/Serialization/"
NS_ARRAYS = "http://schemas.microsoft.com/2003/10/Serialization/Arrays"
NS_SERVICES = "http://schemas.datacontract.org/2004/07/Opisto.Shared.Models.Services"
NS_I = "http://www.w3.org/2001/XMLSchema-instance"
_ASM = "SharedLibrary, Version=1.0.0.0, Culture=neutral, PublicKeyToken=null"
_ZID, _ZREF = f"{{{NS_Z}}}Id", f"{{{NS_Z}}}Ref"

# Consultas de estos días: con 30, las abiertas son justo las que cuenta
# ``CountInformationRequest`` (14 = 14, visto de verdad 08/11/2026).
VENTANA_DIAS = 30
POR_PAGINA = 25
MAX_PAGINAS = 8
MAX_TEXTO = 4000
CERRADA = "Acknowledged"          # CasseState: «Leído» (cerrada por el desguace)
CERRADA_CLIENTE = "Closed"        # bandera de ClientState: «Cerrada por el internauta»


def _loc(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _hijo(nodo: ET.Element | None, nombre: str) -> ET.Element | None:
    if nodo is None:
        return None
    return next((c for c in nodo if _loc(c.tag) == nombre), None)


def _txt(nodo: ET.Element | None, nombre: str) -> str:
    h = _hijo(nodo, nombre)
    return (h.text or "").strip() if h is not None else ""


def _escapar(texto: str) -> str:
    return (texto.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def fecha(texto: str) -> datetime | None:
    """«2026-11-06T19:34:26.287» (hora de España, sin zona) o con zona → UTC."""
    if not texto:
        return None
    t = texto.strip()
    try:
        if "." in t:     # .NET da hasta 7 decimales; Python acepta 6
            base, resto = t.split(".", 1)
            # Solo los dígitos del principio: los de la zona («+01:00») no son decimales
            # (fallaba en GitHub Actions, en UTC: se perdía la zona y se tomaba la del PC).
            dec = resto[:len(resto) - len(resto.lstrip("0123456789"))]
            zona = resto[len(dec):]
            t = f"{base}.{dec[:6]}{zona}"
        d = datetime.fromisoformat(t)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.astimezone()       # hora local del PC (España)
    return d.astimezone(timezone.utc)


def _iso_local(d: datetime) -> str:
    return d.astimezone().isoformat(timespec="microseconds")


# --- Peticiones ----------------------------------------------------------------

def envoltorio(operacion: str, argumentos: list[str], id_operacion: int) -> bytes:
    return (f'<MainServiceRequest z:Id="1" '
            f'z:Type="Opisto.Shared.Models.Services.MainServiceRequest" z:Assembly="{_ASM}" '
            f'xmlns="{NS_SERVICES}" xmlns:i="{NS_I}" xmlns:z="{NS_Z}">'
            f'<Arguments z:Id="2" z:Size="{len(argumentos)}" xmlns:a="{NS_ARRAYS}">'
            f'{"".join(argumentos)}</Arguments>'
            f'<OperationName z:Id="{id_operacion}">{operacion}</OperationName>'
            f"</MainServiceRequest>").encode("utf-8")


def _int(valor: int, zid: int) -> str:
    return f'<a:anyType z:Id="{zid}" z:Type="System.Int32" z:Assembly="0">{int(valor)}</a:anyType>'


def _str(valor: str, zid: int) -> str:
    return (f'<a:anyType z:Id="{zid}" z:Type="System.String" z:Assembly="0">'
            f"{_escapar(valor)}</a:anyType>")


def cuerpo_lista(casse: int, desde: datetime, hasta: datetime, incluir_leidas: bool = False) -> bytes:
    ns = f'xmlns="{NS_EXCHANGE}"'
    # «Incluir las solicitudes leídas» de Opisto Connect: el campo va entre EndDate y
    # RequestTypeArray (orden alfabético del DataContract, como en la captura).
    leidas = f"<IncludeReadRequest {ns}>true</IncludeReadRequest>" if incluir_leidas else ""
    filtro = (f'<a:anyType z:Id="3" z:Type="Opisto.Shared.Models.Specific.Exchange.SearchFilter" '
              f'z:Assembly="{_ASM}"><CasseID {ns}>{casse}</CasseID>'
              f"<EndDate {ns}>{_iso_local(hasta)}</EndDate>{leidas}"
              f'<RequestTypeArray z:Id="4" z:Size="2" {ns}><a:int>1</a:int><a:int>2</a:int>'
              f"</RequestTypeArray><StartDate {ns}>{_iso_local(desde)}</StartDate></a:anyType>")
    maximo = ('<a:anyType z:Id="5" z:Type="System.DateTime" z:Assembly="0">'
              "9999-12-31T23:59:59.9999999</a:anyType>")
    return envoltorio("GetInformationRequests", [filtro, maximo], 6)


def cuerpo_mensajes(casse: int, consulta: str, pagina: int) -> bytes:
    return envoltorio("GetMessages", [_int(casse, 3), _int(int(consulta), 4), _int(pagina, 5),
                                      _int(POR_PAGINA, 6)], 7)


def cuerpo_responder(casse: int, consulta: str, texto: str) -> bytes:
    return envoltorio("PostMessage", [_int(casse, 3), _int(int(consulta), 4), _str(texto, 5)], 6)


_INCOMPLETA = "Opisto: la consulta no ha llegado completa; ciérrala en Opisto Connect."


def autocontenida(lista: ET.Element, consulta: ET.Element) -> ET.Element:
    """Copia de ``consulta`` sin ``z:Ref`` a objetos de fuera.

    En la lista, cada objeto repetido se escribe una vez (``z:Id``) y luego se
    referencia (``z:Ref``); las consultas a partir de la segunda apuntan a objetos
    de las anteriores (visto de verdad 08/11/2026). Como haría el serializador de
    .NET con la consulta sola: la primera referencia a algo de fuera pasa a ser el
    objeto entero (con la etiqueta de quien lo referencia) y las siguientes se
    quedan como referencia. Lanza si falta algún objeto."""
    definiciones = {e.get(_ZID): e for e in lista.iter() if e.get(_ZID)}
    copia = copy.deepcopy(consulta)
    definidos: set[str] = set()

    def recorrer(nodo: ET.Element) -> None:
        for i, hijo in enumerate(list(nodo)):
            ref = hijo.get(_ZREF)
            if ref and ref not in definidos:
                original = definiciones.get(ref)
                if original is None:
                    raise ChatConectorError(_INCOMPLETA)
                nuevo = copy.deepcopy(original)
                nuevo.tag, nuevo.tail = hijo.tag, hijo.tail
                nodo[i] = hijo = nuevo
            if hijo.get(_ZID):
                definidos.add(hijo.get(_ZID))
            recorrer(hijo)

    if copia.get(_ZID):
        definidos.add(copia.get(_ZID))
    recorrer(copia)
    return copia


def cuerpo_cerrar(casse: int, consulta: ET.Element, lista: ET.Element | None = None) -> bytes:
    """``UpdateRequest`` con la consulta tal cual + ``CasseState`` = Acknowledged.

    Los ``z:Id`` se numeran seguidos desde 4 (1-3 son del envoltorio), como en la
    captura (allí salen los de la lista +2)."""
    arg = autocontenida(lista if lista is not None else consulta, consulta)
    if not arg.get(_ZID):
        raise ChatConectorError("Opisto: consulta sin identificadores; ciérrala en Opisto "
                                "Connect.")
    nuevos: dict[str, str] = {}
    for e in arg.iter():
        if e.get(_ZID):
            nuevos[e.get(_ZID)] = str(len(nuevos) + 4)
            e.set(_ZID, nuevos[e.get(_ZID)])
    for e in arg.iter():
        if e.get(_ZREF):
            if e.get(_ZREF) not in nuevos:
                raise ChatConectorError(_INCOMPLETA)
            e.set(_ZREF, nuevos[e.get(_ZREF)])
    estado = _hijo(arg, "CasseState")
    if estado is None:
        estado = ET.Element(f"{{{NS_EXCHANGE}}}CasseState")
        posicion = next((i for i, c in enumerate(arg) if _loc(c.tag) > "CasseState"
                         and _loc(c.tag) != "Id"), len(arg))
        arg.insert(posicion, estado)
    estado.text = CERRADA
    arg.tag = f"{{{NS_ARRAYS}}}anyType"
    ultimo = max(int(e.get(_ZID)) for e in arg.iter() if e.get(_ZID))
    ET.register_namespace("z", NS_Z)
    ET.register_namespace("i", NS_I)
    ET.register_namespace("a", NS_ARRAYS)
    # Los retornos de carro del texto llegan como «&#xD;» y ElementTree los escribiría
    # tal cual (el servidor los convertiría en salto de línea): se devuelven como en
    # la captura.
    xml_arg = ET.tostring(arg, encoding="unicode").replace(chr(13), "&#xD;")
    return envoltorio("UpdateRequest", [_int(casse, 3), xml_arg], ultimo + 1)


# --- Respuestas ------------------------------------------------------------------

def _xml(texto: str) -> ET.Element:
    try:
        return ET.fromstring(texto)
    except ET.ParseError:
        raise ChatConectorError("Opisto: respuesta no válida.") from None


def mensajes_de(raiz: ET.Element) -> list[tuple[datetime, bool, bool, str]]:
    """(fecha, del cliente, leído, texto) de un ``ArrayOfRequestMessage``."""
    salida = []
    for m in raiz:
        d = fecha(_txt(m, "Date"))
        if d is None:
            continue
        salida.append((d, _txt(m, "SentByClient") == "true", _txt(m, "IsRead") == "true",
                       _txt(m, "Message")))
    return salida


class ConectorOpisto:
    clave = "opisto"
    nombre = "Opisto"
    capacidades = Capacidades(leer=True, responder=True, via=VIA_API, adjuntos=())
    instantanea = True   # cada consulta devuelve la bandeja entera (ventana de días)
    # También las leídas («Leído»), con no_leidos = 0. VOTools solo quiere las abiertas; la
    # safata (recomotor-chat) las pide para el análisis, no para contestar.
    incluir_leidas = False

    def __init__(self, sesion=None) -> None:
        from recomotor_conectors.marketplaces.opisto import client as oc
        self._oc = oc
        if sesion is None:
            try:
                sesion = oc.SesionOpisto()
            except oc.SinCredencialesOpistoError as e:
                raise SinCredencialesChatError(str(e)) from None
        self._sesion = sesion
        self._casse = int(sesion.casse_id)

    def _llamar(self, cli: httpx.Client, operacion: str, cuerpo: bytes) -> ET.Element:
        try:
            return _xml(self._sesion.llamar(cli, operacion, cuerpo))
        except (self._oc.SesionOpistoError, httpx.HTTPError) as e:
            raise ChatConectorError(f"Opisto: {e}") from None

    def _lista(self, cli: httpx.Client, desde: datetime, hasta: datetime,
               incluir_leidas: bool = False) -> ET.Element:
        return self._llamar(cli, "GetInformationRequests",
                            cuerpo_lista(self._casse, desde, hasta, incluir_leidas))

    def _consultas(self, cli: httpx.Client, desde: datetime, hasta: datetime) -> list[ET.Element]:
        return list(self._lista(cli, desde, hasta, self.incluir_leidas))

    def _hilo(self, cli: httpx.Client, consulta: str) -> list[tuple[datetime, bool, bool, str]]:
        salida = []
        for pagina in range(MAX_PAGINAS):
            lote = mensajes_de(self._llamar(cli, "GetMessages",
                                            cuerpo_mensajes(self._casse, consulta, pagina)))
            if not lote:
                break
            salida += lote
            if len(lote) < POR_PAGINA:
                break
        return sorted(salida, key=lambda m: m[0])

    # --- Lectura --------------------------------------------------------------
    def conversaciones(self, cli: httpx.Client, desde: datetime | None) -> list[Conversacion]:
        ahora = datetime.now(timezone.utc)
        salida = []
        for c in self._consultas(cli, ahora - timedelta(days=VENTANA_DIAS), ahora):
            if not _txt(c, "Id"):
                continue
            if _txt(c, "CasseState") == CERRADA and not self.incluir_leidas:
                continue
            hilo = self._hilo(cli, _txt(c, "Id"))
            salida.append(self._conv(c, hilo))
        return salida

    def _conv(self, c: ET.Element, hilo) -> Conversacion:
        cliente, pieza = _hijo(c, "Client"), _hijo(c, "Part")
        nombre = " ".join(x for x in (_txt(cliente, "Prenom"), _txt(cliente, "Nom")) if x)
        vehiculo = " ".join(x for x in (_txt(pieza, "Marque"), _txt(pieza, "ModeleAlim")) if x)
        galaxy = _txt(pieza, "GalaxyId")       # = id_referencia_plataforma del ERP
        referencia = " · ".join(x for x in (f"ID {galaxy}" if galaxy else "",
                                            _txt(pieza, "Nom"), vehiculo) if x)
        ultimo = hilo[-1] if hilo else None
        pendiente = bool(ultimo and ultimo[1])
        leida = _txt(c, "CasseState") == CERRADA
        cerrada_cliente = CERRADA_CLIENTE in _txt(c, "ClientState").split()
        # «Para leer» en Opisto Connect = CasseState vacío, lean o no los mensajes (IsRead
        # llega a true sin que nadie la haya marcado como leída). Leídas y cerradas por el
        # cliente: nada que contestar.
        sin_leer = sum(1 for m in hilo if m[1] and not m[2])
        no_leidos = 0 if leida or cerrada_cliente else max(1, sin_leer)
        if cerrada_cliente:
            estado = "Cerrada por el cliente"
        elif leida:
            estado = "Leída"
        else:
            estado = "Sin responder" if pendiente else "Respondida"
        return Conversacion(
            plataforma=self.clave, id_externo=_txt(c, "Id"), cliente=nombre or "Cliente",
            referencia=referencia,
            fecha_ultimo=ultimo[0] if ultimo else fecha(_txt(c, "LastUpdateDate")),
            ultimo_texto=ultimo[3] if ultimo else _txt(c, "FirstMessagePreview"),
            ultima_direccion=ENTRANTE if pendiente else SALIENTE,
            no_leidos=no_leidos,
            estado_plataforma=estado,
            extra={"creacion": _txt(c, "CreationDate"), "id_global": _txt(c, "GlobalRequestID"),
                   "leida": leida, "cerrada_cliente": cerrada_cliente,
                   "id_pieza_opisto": _txt(pieza, "Id"), "galaxy_id": galaxy,
                   "correo": _txt(cliente, "Mail")})

    def mensajes(self, cli: httpx.Client, conv: Conversacion) -> list[Mensaje]:
        return [Mensaje(id_externo=f"{conv.id_externo}-{i}",
                        direccion=ENTRANTE if del_cliente else SALIENTE, texto=texto, fecha=d,
                        autor=conv.cliente if del_cliente else "")
                for i, (d, del_cliente, _leido, texto) in enumerate(self._hilo(cli,
                                                                              conv.id_externo))]

    # --- Escritura ------------------------------------------------------------
    def responder(self, cli: httpx.Client, conv: Conversacion, texto: str,
                  adjuntos=None) -> Mensaje:
        if adjuntos:
            raise ValueError("Opisto no admite adjuntos: solo texto.")
        texto = (texto or "").strip()
        if not texto:
            raise ValueError("El mensaje está vacío.")
        if len(texto) > MAX_TEXTO:
            raise ValueError(f"Opisto: como mucho {MAX_TEXTO} caracteres "
                             f"(este tiene {len(texto)}).")
        raiz = self._llamar(cli, "PostMessage",
                            cuerpo_responder(self._casse, conv.id_externo, texto))
        if not _txt(raiz, "Id"):
            raise ChatConectorError("Opisto no ha confirmado el mensaje.")
        return Mensaje(id_externo=f"opisto-{_txt(raiz, 'Id')}", direccion=SALIENTE,
                       texto=texto, fecha=fecha(_txt(raiz, "Date")) or datetime.now(timezone.utc),
                       autor="VOTools")

    def cerrar(self, cli: httpx.Client, conv: Conversacion) -> None:
        """Como «cerrar» en Opisto Connect. La consulta se vuelve a leer al momento: la
        lista de su día (el filtro de Opisto va por días enteros, visto de verdad)."""
        creada = fecha(str(conv.extra.get("creacion") or ""))
        if creada is None:
            raise ChatConectorError("Opisto: falta la fecha de la consulta; pulsa «Actualizar».")
        lista = self._lista(cli, creada - timedelta(seconds=1), creada + timedelta(seconds=1))
        consulta = next((c for c in lista if _txt(c, "Id") == conv.id_externo), None)
        if consulta is None:
            raise ChatConectorError("Opisto: no se ha encontrado la consulta; pulsa "
                                    "«Actualizar».")
        if _txt(consulta, "CasseState") == CERRADA:
            return                                   # ya estaba cerrada
        raiz = self._llamar(cli, "UpdateRequest",
                            cuerpo_cerrar(self._casse, consulta, lista))
        if _txt(raiz, "CasseState") != CERRADA:
            raise ChatConectorError("Opisto no ha confirmado el cierre.")
