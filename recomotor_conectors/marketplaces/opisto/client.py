"""Cliente Opisto (WCF/XML) para el flujo "subir facturas pendientes" —
standalone, SIN depender de recomotor_tools/devoluciones_vo (instrucción
explícita del usuario: no mezclar esto con RecomotorTools).

Reutiliza el MISMO fichero de credenciales que ya usa RecomotorTools
(``%APPDATA%\\RecomotorAHK\\cred_opisto.json`` — instálalo con el
``set_Credenciales_Opisto.bat`` que ya existe en RecomotorTools si no lo
tienes configurado; misma cuenta, mismo fichero en disco) — solo se LEE
ese fichero por su ruta, no se importa ningún código de RecomotorTools.

Protocolo confirmado con capturas F12 reales del usuario (14/09/2026),
para las operaciones de FACTURAS/PEDIDOS (distintas de las ya construidas
en recomotor_tools/opisto_devoluciones, que solo cubre Claims/
reclamaciones — pero mismo envoltorio genérico y mismo login):

    POST https://api-360.opisto.com/<CLIENT_VERSION>/api/Operation/{OperationName}
    Authorization: Bearer <accessToken>
    Content-Type: application/xml

    <MainServiceRequest ...>
      <Arguments z:Size="N">...</Arguments>
      <OperationName>{OperationName}</OperationName>
    </MainServiceRequest>

(el servidor etiqueta la respuesta ``content-type: application/octet-stream``
aunque el cuerpo real sea XML — confirmado, no es un error).

Login: JSON normal — ``POST https://api-auth.opisto.com/api/authenticate/login``
(mismo contrato ya confirmado en RecomotorTools, no se ha vuelto a
capturar aquí de cero, se reutiliza tal cual).

Operaciones nuevas cubiertas en este módulo (con la captura real del
14/09/2026 para el pedido de ejemplo 32050959/casse 6245):

- ``GetOrderIndicators()`` — sin argumentos (``Arguments z:Size="0"``,
  ``OperationName z:Id="3"``). Solo informativo.
- ``GetCommandesByIdVerrou(Int32 orderId, Int32 casseId, Boolean lock)``
  — trae el ``Commande`` completo. z:Id 3/4/5, ``OperationName`` z:Id=6.
  En la captura real ``lock=false``.
- ``AddCommandeInvoice(Byte[] pdfBytes, String filename, Int32 casseId,
  Int32 orderId, Boolean flag)`` — sube el PDF, devuelve
  ``CommandeDuplicataFacture.DuplicateInvoiceId``. z:Id 3/4/5/6/7,
  ``OperationName`` z:Id=8. En la captura real ``flag=true``.
- ``AlterCommande(Commande mutado)`` — confirma el pedido. Devuelve un
  ``int`` sin significado confirmado (6 en el ejemplo real).
- ``GetCommandesById(Int32 orderId, Int32 casseId)`` — YA CONFIRMADO Y EN
  USO en producción por RecomotorTools (``opisto_devoluciones/service.py``,
  función ``info_pedido``, ``operation_id=5``, ``argument_count=2``) —
  mismo contrato reutilizado aquí para la confirmación final.

## AlterCommande — la parte delicada, y cómo se construye con seguridad

Se manda el ``Commande`` COMPLETO devuelto por ``GetCommandesByIdVerrou``,
con 4 cambios confirmados comparando las dos capturas reales (ver
``NOTAS_FLUJO_OPISTO.md``):

1. Añade ``<DuplicateInvoiceId>`` = el valor que devolvió
   ``AddCommandeInvoice``.
2. Añade ``<FraisContreRemb>`` = ``Casse.FraisContreRemboursement`` (un
   valor de configuración que el cliente oficial se limita a copiar, no
   algo que decidamos nosotros).
3. Cambia ``<Statut>`` de ``"Commande"`` a ``"CommandeTraitee"`` — el
   cambio de estado real e IRREVERSIBLE de este flujo.
4. Añade una entrada a ``LstFichiers`` (``FileName="Factura.pdf"``
   genérico — no el nombre real del PDF subido —, ``FileType="Invoice"``)
   — el "hueco" que el servidor rellena luego con el fichero real.

Reconstrucción con ``xml.etree.ElementTree`` (NO con texto a pelo): se
parsea la respuesta real de ``GetCommandesByIdVerrou`` — ElementTree
resuelve el namespace de cada elemento correctamente con independencia
de en qué punto del XML original se declaró cada ``xmlns=`` — y se
reutilizan sus mismos sub-elementos, tal cual, bajo un envoltorio nuevo,
mutando solo los 4 puntos de arriba.

Sobre los ``z:Id``/``z:Ref`` (WCF ``DataContractSerializer``): son tokens
arbitrarios de deduplicación de objetos, únicos SOLO dentro de un mismo
documento — no hace falta que sean secuenciales ni que empiecen en 1
(comportamiento documentado de .NET). Como se reutiliza el subárbol tal
cual llega (con sus z:Id ya internamente consistentes entre sí), el
único riesgo real es que los envoltorios NUEVOS que yo añado
(``MainServiceRequest``/``Arguments``/``anyType``/el ``CommandeFichier``
insertado) usen un z:Id que YA esté en uso dentro de ese subárbol — por
eso aquí se usan números centinela muy altos (900000+), imposibles de
colisionar con el resto del documento real (que en el ejemplo visto
llega hasta ~353).

Sobre el ORDEN de los campos nuevos: ``DataContractSerializer`` ordena
los ``DataMember`` alfabéticamente por defecto quando el contrato no fija
un ``Order`` explícito (comportamiento conocido de .NET) — confirmado
comparando el orden real de las propiedades de ``Commande`` en ambas
capturas (es alfabético en las dos). Por eso ``DuplicateInvoiceId``/
``FraisContreRemb`` se insertan en su posición alfabética exacta entre
los hermanos ya existentes, nunca al final — insertarlos en cualquier
otro sitio podría hacer que Opisto los ignore silenciosamente si su
deserializador espera ese orden.

## Qué NO está confirmado todavía

``AlterCommande`` en sí NUNCA se ha ejecutado desde este módulo — está
construido con la máxima fidelidad posible a la captura real, pero sin
sandbox de Opisto la primera prueba real es forzosamente contra un
pedido de producción de verdad. ``subir_facturas.py`` tiene un modo
``--dry-run`` que imprime el XML sin mandarlo, para poder revisarlo antes
de la primera prueba real — y ``subir_una()`` comprueba el resultado
releyendo ``GetCommandesById`` después (mismo criterio "escribir y luego
releer para confirmar" ya usado en todo RecomotorTools con este tipo de
escrituras sin respuesta interpretable).
"""

from __future__ import annotations

import base64
import copy
import json
import os
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape as _xml_escape

import httpx

from recomotor_conectors.credencials import leer_cred, origen_cred

AUTH_BASE = "https://api-auth.opisto.com"
LOGIN_URL = f"{AUTH_BASE}/api/authenticate/login"
# Opisto puja la versió de l'API sense avís: la vella respon 503 (17/11/2026,
# 3.11.2.0 → 3.12.0.x). Canviar-la només aquí. 3.12.0.2 = la que fa servir
# Opisto Connect (captura mitmproxy 17/11/2026).
CLIENT_VERSION = "3.12.0.2"
BUSINESS_BASE = f"https://api-360.opisto.com/{CLIENT_VERSION}/api"
_TIMEOUT = 60.0

# API REST opisto.pro — diferente de la WCF/XML de arriba.
# Confirmado real (15/09/2026): auth devuelve un token (text/plain),
# status update acepta JSON con externalId/shippingStatus/carrierName/trackingNumber.
OPISTO_PRO_AUTH_URL = "https://auth-api.opisto.pro/api/v1.0/Auth"
OPISTO_PRO_BASE = "https://api.opisto.pro/api/v1.0"

_NS_SERVICES = "http://schemas.datacontract.org/2004/07/Opisto.Shared.Models.Services"
_NS_XSI = "http://www.w3.org/2001/XMLSchema-instance"
_NS_Z = "http://schemas.microsoft.com/2003/10/Serialization/"
_NS_ARRAYS = "http://schemas.microsoft.com/2003/10/Serialization/Arrays"
_NS_SPECIFIC = "http://schemas.datacontract.org/2004/07/Opisto.Shared.Models.Specific"
_ASM_SHARED = "SharedLibrary, Version=1.0.0.0, Culture=neutral, PublicKeyToken=null"

# z:Id base para todo lo que YO añado (envoltorios + elementos nuevos) —
# ver docstring del módulo, "AlterCommande — la parte delicada".
_SENTINEL = 900000


# --- Errores -------------------------------------------------------------

class SinCredencialesOpistoError(RuntimeError):
    """Falta %APPDATA%\\RecomotorAHK\\cred_opisto.json — instálalo con el
    set_Credenciales_Opisto.bat de RecomotorTools (misma cuenta, mismo
    fichero en disco; no hace falta duplicar ese instalador aquí)."""


class SesionOpistoError(RuntimeError):
    """No se pudo iniciar sesión o la operación falló tras reintentar."""


class AlterCommandeInseguroError(RuntimeError):
    """Salvaguarda: si la mutación de Commande no puede confirmar que
    todos los puntos de enganche esperados existen (Statut, LstFichiers,
    Casse.FraisContreRemboursement...), se lanza esto ANTES de intentar
    mandar nada a Opisto — mejor fallar aquí que mandar un AlterCommande
    a medio construir sobre un pedido real."""


class PedidoYaTramitadoError(RuntimeError):
    """El pedido ya tiene Statut != "Commande" (probablemente ya se subió
    la factura antes) — salvaguarda para no reprocesar/duplicar."""


class PedidoYaEnviadoError(RuntimeError):
    """El pedido ya tiene StatutLivraison == "Send" — salvaguarda para no
    volver a notificar por email al cliente."""


# --- Credenciales / sesión -------------------------------------------------

def _appdata_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / ".config")
    d = Path(base) / "RecomotorAHK"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cred_path() -> Path:
    return _appdata_dir() / "cred_opisto.json"


def _session_path() -> Path:
    # Fichero PROPIO, separado del opisto_session.json de RecomotorTools
    # (mismo login, cachés independientes) — así no se pisan entre sí.
    return _appdata_dir() / "opisto_vo_facturas_session.json"


def _leer_json_robusto(p: Path) -> dict:
    if not p.exists():
        return {}
    try:
        raw = p.read_bytes()
    except OSError:
        return {}
    for enc in ("utf-8-sig", "utf-16", "utf-8", "latin-1"):
        try:
            texto = raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
        try:
            data = json.loads(texto)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            continue
    return {}


def _get_ci(data: dict, clave: str) -> str:
    for k, v in data.items():
        if str(k).strip().lower() == clave:
            return str(v).strip()
    return ""


def cargar_credenciales() -> tuple[str, str, str]:
    """(login, password, casse_id) — casse_id cae a "6245" (el confirmado
    real en las capturas) si el fichero no lo trae."""
    data = leer_cred("cred_opisto.json")
    login, password, casse_id = (
        _get_ci(data, "login"), _get_ci(data, "password"), _get_ci(data, "casse_id"))
    if not (login and password):
        raise SinCredencialesOpistoError(
            f"Faltan credenciales de Opisto en {origen_cred('cred_opisto.json')} — ejecuta "
            "set_Credenciales_Opisto.bat (el de RecomotorTools, misma cuenta).")
    return login, password, casse_id or "6245"


def _cargar_sesion() -> str:
    return _get_ci(_leer_json_robusto(_session_path()), "access_token")


def _guardar_sesion(token: str) -> None:
    try:
        _session_path().write_text(json.dumps({"access_token": token}), encoding="utf-8")
    except OSError:
        pass


def _dotnet_ticks_ahora() -> int:
    epoch = datetime(1, 1, 1, tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - epoch
    return int(delta.total_seconds() * 10_000_000)


def _terminal_id() -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, "opisto-vo-facturas"))


class SesionOpisto:
    """Envoltorio fino con caché de token + reintento de login en 401,
    mismo criterio que el resto de plataformas de RecomotorTools (pero
    sin importar su código)."""

    def __init__(self) -> None:
        self.login, self.password, self.casse_id = cargar_credenciales()

    def _login(self, cli: httpx.Client) -> str:
        body = {
            "Login": self.login, "Password": self.password,
            "Timestamp": _dotnet_ticks_ahora(), "TerminalId": _terminal_id(),
            "ClientVersion": CLIENT_VERSION, "IsOpistoConnect": True, "CasseId": None,
        }
        try:
            r = cli.post(LOGIN_URL, json=body)
        except httpx.HTTPError as e:
            raise SesionOpistoError(f"Opisto: error de red en el login: {e}") from e
        if r.status_code in (401, 403):
            raise SesionOpistoError("Opisto rechazó el login (¿usuario/contraseña?).")
        r.raise_for_status()
        try:
            data = r.json()
        except ValueError as e:
            raise SesionOpistoError(
                "Opisto no devolvió una respuesta reconocible en el login.") from e
        token = str((data or {}).get("accessToken") or "")
        if not token:
            raise SesionOpistoError("Opisto no devolvió accessToken en el login.")
        return token

    def _llamar_con_token(self, cli: httpx.Client, token: str, operacion: str,
                          cuerpo_xml: bytes) -> httpx.Response | None:
        if not token:
            return None
        headers = {"Authorization": f"Bearer {token}",
                  "Content-Type": "application/xml; charset=utf-8"}
        url = f"{BUSINESS_BASE}/Operation/{operacion}"
        try:
            r = cli.post(url, content=cuerpo_xml, headers=headers)
        except httpx.HTTPError as e:
            raise SesionOpistoError(f"Opisto: error de red ({operacion}): {e}") from e
        if r.status_code in (401, 403):
            return None
        r.raise_for_status()
        return r

    def llamar(self, cli: httpx.Client, operacion: str, cuerpo_xml: bytes) -> str:
        """Texto de la respuesta. Usa el token cacheado si lo hay; si no
        vale (o no había), inicia sesión una vez y reintenta."""
        token = _cargar_sesion()
        r = self._llamar_con_token(cli, token, operacion, cuerpo_xml) if token else None
        if r is None:
            token = self._login(cli)
            _guardar_sesion(token)
            r = self._llamar_con_token(cli, token, operacion, cuerpo_xml)
            if r is None:
                raise SesionOpistoError(
                    f"Opisto rechazó la petición ({operacion}) tras iniciar sesión.")
        return r.text


# --- XML: helpers de lectura (namespace por nombre local) -----------------

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _clark(nombre_local: str, ns: str = _NS_SPECIFIC) -> str:
    return f"{{{ns}}}{nombre_local}"


def _hijo(elem: ET.Element | None, nombre_local: str) -> ET.Element | None:
    if elem is None:
        return None
    for c in elem:
        if _local(c.tag) == nombre_local:
            return c
    return None


def _texto(elem: ET.Element | None) -> str:
    return (elem.text or "").strip() if elem is not None else ""


# --- XML: envoltorio genérico para operaciones "simples" -------------------

def _xml_envoltorio(operation: str, argumento_xml: str, *, operation_id: int = 4,
                    argument_count: int = 1) -> bytes:
    """Mismo patrón (y misma explicación de por qué `operation_id` puede
    subir) que recomotor_tools/opisto_devoluciones/service.py —
    replicado aquí sin importarlo."""
    xml_texto = (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<MainServiceRequest z:Id="1" '
        'z:Type="Opisto.Shared.Models.Services.MainServiceRequest" '
        f'z:Assembly="{_ASM_SHARED}" '
        f'xmlns="{_NS_SERVICES}" xmlns:i="{_NS_XSI}" xmlns:z="{_NS_Z}">'
        f'<Arguments z:Id="2" z:Size="{argument_count}" xmlns:a="{_NS_ARRAYS}">'
        f'{argumento_xml}'
        '</Arguments>'
        f'<OperationName z:Id="{operation_id}">{operation}</OperationName>'
        '</MainServiceRequest>'
    )
    return xml_texto.encode("utf-8")


def _arg_int32(valor: int, z_id: int = 3) -> str:
    return f'<a:anyType z:Id="{z_id}" z:Type="System.Int32" z:Assembly="0">{valor}</a:anyType>'


def _arg_bool(valor: bool, z_id: int) -> str:
    return (f'<a:anyType z:Id="{z_id}" z:Type="System.Boolean" z:Assembly="0">'
            f'{"true" if valor else "false"}</a:anyType>')


def _arg_string(valor: str, z_id: int) -> str:
    return (f'<a:anyType z:Id="{z_id}" z:Type="System.String" z:Assembly="0">'
            f'{_xml_escape(valor)}</a:anyType>')


def _arg_bytes(valor: bytes, z_id: int = 3) -> str:
    b64 = base64.b64encode(valor).decode("ascii")
    return f'<a:anyType z:Id="{z_id}" z:Type="System.Byte[]" z:Assembly="0">{b64}</a:anyType>'


# --- Operaciones -----------------------------------------------------------

@dataclass
class PedidoLigero:
    """Una fila de `GetCommandesForSpecificSearch` — lo justo para decidir
    si hace falta subirle factura (`statut == "Commande"`) sin tener que
    traer el pedido completo con GetCommandesByIdVerrou."""
    id: str
    cliente: str
    num_order: str
    total: str
    fecha: str
    statut: str
    statut_livraison: str = ""


@dataclass
class IndicadoresPedidos:
    n_orders: int
    n_disputa: int
    n_por_preparar: int
    n_por_enviar: int


def enviar_notificacion_envio(sesion: SesionOpisto, cli: httpx.Client, *, email_cliente: str,
                              nombre_cliente: str, order_id: int, fecha_pedido: str,
                              transportista: str, num_seguimiento: str,
                              fecha_envio: str, idioma_id: int = 3) -> None:
    """``SendMailJetEtatColis`` — manda el email de "su pedido acaba de
    enviarse" al cliente. Forma real confirmada (15/09/2026, pedido
    30984228): 12 argumentos ``String``/``Int32``/``Boolean``, en este
    orden exacto — email, nombre del cliente, order_id, fecha del pedido
    (``dd/mm/aaaa``), un fragmento de texto fijo (" acaba de enviarse."),
    transportista, nº de seguimiento, fecha de envío (``dd/mm/aaaa``),
    dos booleanos (``false``/``true`` en la captura real — significado
    exacto NO confirmado, se replican tal cual), un string vacío, y
    ``idioma_id`` (3 en la captura real — coincide con
    ``Casse.CasseParametres.LanguageId``, probablemente el idioma del
    email). Respuesta: nil, no hay nada que confirmar desde aquí — el
    verdadero cambio de estado lo hace el AlterCommande que la acompaña
    (``mutar_commande_para_envio``, si/cuando se confirme el origen del
    Id de CommandeExpedition, ver docstring del módulo)."""
    argumento = (
        _arg_string(email_cliente, 3) + _arg_string(nombre_cliente, 4)
        + _arg_int32(order_id, 5) + _arg_string(fecha_pedido, 6)
        + _arg_string(" acaba de enviarse.", 7) + _arg_string(transportista, 8)
        + _arg_string(num_seguimiento, 9) + _arg_string(fecha_envio, 10)
        + _arg_bool(False, 11) + _arg_bool(True, 12)
        + _arg_string("", 13) + _arg_int32(idioma_id, 14)
    )
    cuerpo = _xml_envoltorio("SendMailJetEtatColis", argumento, operation_id=15,
                             argument_count=12)
    sesion.llamar(cli, "SendMailJetEtatColis", cuerpo)


def reset_order_indicators_cache(sesion: SesionOpisto, cli: httpx.Client) -> None:
    """``ResetOrderIndicatorsCache`` — sin argumentos, fuerza a Opisto a
    RECALCULAR ``NbOrdersToPrepare``/``NbOrdersToSend`` en vez de servir
    un valor cacheado. Confirmado real (15/09/2026): sin llamar a esto,
    ``GetOrderIndicators`` seguía devolviendo un ``NbOrdersToPrepare``
    que no cuadraba con lo ya tramitado — la propia Opisto Connect llama
    a este reset justo antes de refrescar el contador en pantalla."""
    cuerpo = _xml_envoltorio("ResetOrderIndicatorsCache", "", operation_id=3, argument_count=0)
    sesion.llamar(cli, "ResetOrderIndicatorsCache", cuerpo)


def get_order_indicators(sesion: SesionOpisto, cli: httpx.Client) -> IndicadoresPedidos:
    cuerpo = _xml_envoltorio("GetOrderIndicators", "", operation_id=3, argument_count=0)
    xml_texto = sesion.llamar(cli, "GetOrderIndicators", cuerpo)
    raiz = ET.fromstring(xml_texto)

    def n(nombre: str) -> int:
        try:
            return int(_texto(_hijo(raiz, nombre)) or "0")
        except ValueError:
            return 0

    return IndicadoresPedidos(
        n_orders=n("NbOrders"), n_disputa=n("NbOrdersInDispute"),
        n_por_preparar=n("NbOrdersToPrepare"), n_por_enviar=n("NbOrdersToSend"))


def _xml_argumento_busqueda_pedidos(*, casse_id: int, max_result: int = 500,
                                    dias_atras_factura: int = 100,
                                    dias_atras_creacion: int = 184,
                                    etat_preparacion: int = 2,
                                    statut_filtro: int | None = None) -> str:
    """``CommandesSpecificSearchArguments`` — forma real confirmada
    (15/09/2026, captura F12 de la propia pantalla "pedidos pendientes"
    de Opisto Connect, 212 resultados). Los rangos de fecha por defecto
    observados en esa captura, medidos desde "hoy": las fechas
    ``DateDu``/``DateComptDu``/``DateFactDu`` van exactamente 100 días
    atrás, ``DateDuCommandeInit`` 184 días (6 meses) atrás, y
    ``DateDuConsigne``/``DateDuExpe``/``DateDuReglement`` son HOY a las
    00:00 — se recalculan aquí sobre la fecha actual en vez de fijarlas,
    para que la búsqueda siga siendo válida más adelante.

    ``EtatPreparation`` NO filtra por si la factura está subida o no — la
    respuesta real mezcla pedidos con ``Statut`` "Commande"/
    "CommandeTraitee"/"Remboursement" — por eso ``listar_pedidos_pendientes``
    filtra en cliente por ``Statut``. Confirmado real (29/09/2026,
    capturas F12 de las pestañas "Preparado" y "Enviado" de Opisto
    Connect): son búsquedas DISTINTAS en el servidor, cada una con su
    propio ``EtatPreparation`` —
      - "Preparado": ``EtatPreparation=2``, sin elemento ``<Statut>`` en
        absoluto (comportamiento por defecto de esta función).
      - "Enviado": ``EtatPreparation=3`` Y además un elemento ``<Statut>``
        NUEVO (entero, insertado en su posición alfabética entre
        ``NumExpe`` y ``TVA`` — confirmado por la captura real) con
        valor ``3``.
    Un pedido ya Enviado nunca aparece en la búsqueda de Preparado — por
    eso ``listar_pedidos_pendientes`` combina las dos."""
    ahora = datetime.now()
    hoy_ini = ahora.strftime("%Y-%m-%dT00:00:00Z")
    hoy_fin = ahora.strftime("%Y-%m-%dT23:59:59Z")
    desde_factura = (ahora - timedelta(days=dias_atras_factura)).strftime("%Y-%m-%dT00:00:00Z")
    desde_creacion = (ahora - timedelta(days=dias_atras_creacion)).strftime("%Y-%m-%dT00:00:00Z")
    campos = (
        f'<AdresseLivraison z:Id="4" xmlns="{_NS_SPECIFIC}"/>'
        f'<ClientsIds z:Id="5" xmlns="{_NS_SPECIFIC}">'
        f'<a:_items z:Id="6" z:Size="0"/><a:_size>0</a:_size><a:_version>0</a:_version>'
        f'</ClientsIds>'
        f'<CodeCommande z:Ref="4" i:nil="true" xmlns="{_NS_SPECIFIC}"/>'
        f'<CodePostalLivraison z:Ref="4" i:nil="true" xmlns="{_NS_SPECIFIC}"/>'
        f'<DateAu xmlns="{_NS_SPECIFIC}">{hoy_fin}</DateAu>'
        f'<DateAuCommandeInit xmlns="{_NS_SPECIFIC}">{hoy_fin}</DateAuCommandeInit>'
        f'<DateAuConsigne xmlns="{_NS_SPECIFIC}">{hoy_fin}</DateAuConsigne>'
        f'<DateAuExpe xmlns="{_NS_SPECIFIC}">{hoy_fin}</DateAuExpe>'
        f'<DateAuReglement xmlns="{_NS_SPECIFIC}">{hoy_fin}</DateAuReglement>'
        f'<DateComptAu xmlns="{_NS_SPECIFIC}">{hoy_fin}</DateComptAu>'
        f'<DateComptDu xmlns="{_NS_SPECIFIC}">{desde_factura}</DateComptDu>'
        f'<DateDu xmlns="{_NS_SPECIFIC}">{desde_factura}</DateDu>'
        f'<DateDuCommandeInit xmlns="{_NS_SPECIFIC}">{desde_creacion}</DateDuCommandeInit>'
        f'<DateDuConsigne xmlns="{_NS_SPECIFIC}">{hoy_ini}</DateDuConsigne>'
        f'<DateDuExpe xmlns="{_NS_SPECIFIC}">{hoy_ini}</DateDuExpe>'
        f'<DateDuReglement xmlns="{_NS_SPECIFIC}">{hoy_ini}</DateDuReglement>'
        f'<DateFactAu xmlns="{_NS_SPECIFIC}">{hoy_fin}</DateFactAu>'
        f'<DateFactDu xmlns="{_NS_SPECIFIC}">{desde_factura}</DateFactDu>'
        f'<EtatPreparation xmlns="{_NS_SPECIFIC}">{etat_preparacion}</EtatPreparation>'
        f'<FiltreDate xmlns="{_NS_SPECIFIC}">true</FiltreDate>'
        f'<GroupCasseFilters z:Id="7" z:Size="0" xmlns="{_NS_SPECIFIC}"/>'
        f'<IdCasse xmlns="{_NS_SPECIFIC}">{casse_id}</IdCasse>'
        f'<ImmatClient z:Ref="4" i:nil="true" xmlns="{_NS_SPECIFIC}"/>'
        f'<NomClientLivraison z:Ref="4" i:nil="true" xmlns="{_NS_SPECIFIC}"/>'
        f'<NomPiece z:Ref="4" i:nil="true" xmlns="{_NS_SPECIFIC}"/>'
        f'<NumExpe z:Ref="4" i:nil="true" xmlns="{_NS_SPECIFIC}"/>'
        + (f'<Statut xmlns="{_NS_SPECIFIC}">{statut_filtro}</Statut>'
           if statut_filtro is not None else '')
        + f'<TVA xmlns="{_NS_SPECIFIC}">99</TVA>'
        f'<Transporteur z:Ref="4" i:nil="true" xmlns="{_NS_SPECIFIC}"/>'
        f'<TypeVenteVoInt z:Id="8" z:Size="0" xmlns="{_NS_SPECIFIC}"/>'
        f'<VilleLivraison z:Ref="4" i:nil="true" xmlns="{_NS_SPECIFIC}"/>'
    )
    filtro = (f'<a:anyType z:Id="3" '
              f'z:Type="Opisto.Shared.Models.Specific.CommandesSpecificSearchArguments" '
              f'z:Assembly="{_ASM_SHARED}">{campos}</a:anyType>')
    pagina = '<a:anyType z:Id="9" z:Type="System.Int32" z:Assembly="0">0</a:anyType>'
    tamano = (f'<a:anyType z:Id="10" z:Type="System.Int32" z:Assembly="0">'
              f'{max_result}</a:anyType>')
    orden = (f'<a:anyType z:Id="11" '
             f'z:Type="Opisto.Shared.Models.Services.SortDescription[]" '
             f'z:Assembly="{_ASM_SHARED}" z:Size="0"/>')
    return filtro + pagina + tamano + orden


def _parse_pedidos_ligeros(xml_texto: str) -> list[PedidoLigero]:
    raiz = ET.fromstring(xml_texto)
    items_el = _hijo(raiz, "Items")
    out: list[PedidoLigero] = []
    if items_el is None:
        return out
    for hijo in items_el:
        if _local(hijo.tag) != "CommandeLight":
            continue
        try:
            out.append(PedidoLigero(
                id=_texto(_hijo(hijo, "Id")),
                cliente=_texto(_hijo(hijo, "ClientDenomination")),
                num_order=_texto(_hijo(hijo, "NumOrder")),
                total=_texto(_hijo(hijo, "Total")),
                fecha=_texto(_hijo(hijo, "DateCreation")),
                statut=_texto(_hijo(hijo, "Statut")),
                statut_livraison=_texto(_hijo(hijo, "StatutLivraison")),
            ))
        except Exception:  # noqa: BLE001 — una fila rara no debe tumbar el listado
            continue
    return out


def listar_pedidos(sesion: SesionOpisto, cli: httpx.Client, casse_id: int,
                   max_result: int = 500, *, etat_preparacion: int = 2,
                   statut_filtro: int | None = None) -> list[PedidoLigero]:
    """``GetCommandesForSpecificSearch`` — pedidos del rango de fechas por
    defecto (ver ``_xml_argumento_busqueda_pedidos``) para UNA pestaña de
    Opisto Connect (``etat_preparacion``/``statut_filtro`` — por defecto
    "Preparado"), sin filtrar más por estado. 212 resultados reales
    vistos en la captura del 15/09/2026 — si algún día se supera
    ``max_result`` haría falta paginar (parámetro ``page``, aquí fijo a
    0), no implementado todavía por no tener evidencia real de que haga
    falta."""
    argumento = _xml_argumento_busqueda_pedidos(
        casse_id=casse_id, max_result=max_result,
        etat_preparacion=etat_preparacion, statut_filtro=statut_filtro)
    cuerpo = _xml_envoltorio("GetCommandesForSpecificSearch", argumento, operation_id=12,
                             argument_count=4)
    xml_texto = sesion.llamar(cli, "GetCommandesForSpecificSearch", cuerpo)
    return _parse_pedidos_ligeros(xml_texto)


def listar_pedidos_pendientes(sesion: SesionOpisto, cli: httpx.Client, casse_id: int,
                              max_result: int = 500) -> list[PedidoLigero]:
    """Solo los pedidos con ``Statut == "Commande"`` (factura TODAVÍA no
    subida) — filtrado en cliente, ver docstring de
    ``_xml_argumento_busqueda_pedidos``: la propia búsqueda no filtra por
    esto, mezcla Commande/CommandeTraitee/Remboursement.

    Combina las DOS búsquedas reales de Opisto Connect — "Preparado"
    (``EtatPreparation=2``) y "Enviado" (``EtatPreparation=3``,
    ``Statut=3``) — porque son búsquedas distintas en el servidor: un
    pedido ya Enviado nunca aparecía en la de Preparado, así que nunca se
    le subía la factura aunque siguiera con ``Statut=="Commande"``.
    Deduplica por ``id`` (un pedido no debería salir en las dos)."""
    preparados = listar_pedidos(sesion, cli, casse_id, max_result=max_result,
                                etat_preparacion=2)
    enviados = listar_pedidos(sesion, cli, casse_id, max_result=max_result,
                              etat_preparacion=3, statut_filtro=3)
    por_id: dict[str, PedidoLigero] = {}
    for p in preparados + enviados:
        por_id[p.id] = p
    return [p for p in por_id.values() if p.statut == "Commande"]


def get_commande_verrou(sesion: SesionOpisto, cli: httpx.Client, order_id: int,
                        casse_id: int, *, lock: bool = False) -> ET.Element:
    """``GetCommandesByIdVerrou`` — trae el pedido completo. `lock=False`
    en la captura real (no se ha probado `True`, no hace falta para este
    flujo)."""
    argumento = (_arg_int32(order_id, 3) + _arg_int32(casse_id, 4) + _arg_bool(lock, 5))
    cuerpo = _xml_envoltorio("GetCommandesByIdVerrou", argumento, operation_id=6,
                             argument_count=3)
    xml_texto = sesion.llamar(cli, "GetCommandesByIdVerrou", cuerpo)
    return ET.fromstring(xml_texto)


def get_commande(sesion: SesionOpisto, cli: httpx.Client, order_id: int,
                 casse_id: int) -> ET.Element:
    """``GetCommandesById`` — mismo contrato YA CONFIRMADO y en
    producción en recomotor_tools/opisto_devoluciones/service.py
    (`info_pedido`, `operation_id=5`, `argument_count=2`)."""
    argumento = _arg_int32(order_id, 3) + _arg_int32(casse_id, 4)
    cuerpo = _xml_envoltorio("GetCommandesById", argumento, operation_id=5, argument_count=2)
    xml_texto = sesion.llamar(cli, "GetCommandesById", cuerpo)
    return ET.fromstring(xml_texto)


def release_commande(sesion: SesionOpisto, cli: httpx.Client, order_id: int) -> bool:
    """``ReleaseCommande`` — libera el candado que deja un pedido leído
    vía ``GetCommandesById``/``GetCommandesByIdVerrou``, sin tocar NINGÚN
    dato del pedido (a diferencia de ``AlterCommande``, que reenvía el
    ``Commande`` completo). Confirmado real (23/09/2026, captura F12 del
    botón "Guardar y salir" de Opisto Connect): un único argumento
    ``Int32`` (z:Id="3") y ``operation_id``/``argument_count`` por
    defecto (4/1) — coinciden exactamente con los defaults de
    ``_xml_envoltorio``/``_arg_int32``. Respuesta real: ``<boolean
    z:Type="System.Boolean" ...>true</boolean>``. Idempotente — llamarla
    de más no rompe nada."""
    argumento = _arg_int32(order_id, 3)
    cuerpo = _xml_envoltorio("ReleaseCommande", argumento)
    xml_texto = sesion.llamar(cli, "ReleaseCommande", cuerpo)
    try:
        raiz = ET.fromstring(xml_texto)
        return (raiz.text or "").strip().lower() == "true"
    except ET.ParseError:
        return False


def liberar_commande_silencioso(sesion: SesionOpisto, cli: httpx.Client, order_id: int) -> None:
    """Envoltorio "nunca falla" de ``release_commande`` — solo limpieza
    (libera el candado del pedido en Opisto Connect), nunca debe
    interrumpir al operario ni el flujo si Opisto no responde. Llamar
    justo después de terminar de usar/leer un pedido concreto."""
    try:
        release_commande(sesion, cli, order_id)
    except Exception:  # noqa: BLE001 — limpieza best-effort, nunca debe propagar
        pass


def add_invoice(sesion: SesionOpisto, cli: httpx.Client, pdf_bytes: bytes, filename: str,
                casse_id: int, order_id: int) -> str:
    """``AddCommandeInvoice`` — sube el PDF, devuelve el
    ``DuplicateInvoiceId`` a usar luego en ``mutar_commande_para_factura``."""
    argumento = (_arg_bytes(pdf_bytes, 3) + _arg_string(filename, 4)
                + _arg_int32(casse_id, 5) + _arg_int32(order_id, 6) + _arg_bool(True, 7))
    cuerpo = _xml_envoltorio("AddCommandeInvoice", argumento, operation_id=8, argument_count=5)
    xml_texto = sesion.llamar(cli, "AddCommandeInvoice", cuerpo)
    raiz = ET.fromstring(xml_texto)
    duplicate_id = _texto(_hijo(raiz, "DuplicateInvoiceId"))
    if not duplicate_id:
        raise SesionOpistoError(
            "AddCommandeInvoice no devolvió DuplicateInvoiceId — "
            f"respuesta cruda: {xml_texto[:500]!r}")
    return duplicate_id


def _insertar_en_orden_alfabetico(padre: ET.Element, nuevo: ET.Element) -> None:
    """DataContractSerializer ordena los DataMember alfabéticamente por
    defecto (ver docstring del módulo) — inserta `nuevo` en la posición
    que le corresponde entre los hijos ya existentes de `padre`, por
    nombre local del tag, para no romper ese orden.

    Caso especial confirmado con la captura real: ``Id`` (heredado de
    ``Opisto.Shared.Models.Base``, namespace distinto al resto de
    propiedades) va SIEMPRE primero, fuera del orden alfabético del
    resto — se salta al comparar para no insertar nada por delante de
    él (confirmado por el propio test_mutacion.py: sin este caso
    especial, "DuplicateInvoiceId" se colaba antes que "Id")."""
    nombre_nuevo = _local(nuevo.tag)
    for i, hijo in enumerate(padre):
        nombre_hijo = _local(hijo.tag)
        if nombre_hijo == "Id":
            continue
        if nombre_hijo > nombre_nuevo:
            padre.insert(i, nuevo)
            return
    padre.append(nuevo)


def get_frais_contre_remboursement(sesion: SesionOpisto, cli: httpx.Client) -> str:
    """``Casse.FraisContreRemboursement`` de la configuración de la sucursal.

    Desde la API 3.12 (17/11/2026) el ``Casse`` de cada pieza del Commande es
    el mínimo (9 campos) y ya no lo trae. Opisto Connect lo sigue mandando en
    ``FraisContreRemb`` (17) en Preparado/Cancelado/factura/enviado: sale de
    ``GetCasseForLoggedUser`` (sin argumentos, captura mitmproxy real)."""
    cuerpo = _xml_envoltorio("GetCasseForLoggedUser", "", operation_id=3, argument_count=0)
    raiz = ET.fromstring(sesion.llamar(cli, "GetCasseForLoggedUser", cuerpo))
    return _texto(_hijo(raiz, "FraisContreRemboursement"))


def _valor_frais_contre_remb(root: ET.Element, por_defecto: str = "") -> str:
    """``FraisContreRemb`` del ``AlterCommande`` se copia de
    ``Casse.FraisContreRemboursement`` — pero el ``Casse`` de nivel
    SUPERIOR de ``Commande`` (``_hijo(root, "Casse")``) NUNCA lo trae:
    confirmado real en 4 pedidos distintos (32050959/30984228/31861211/
    32052985, 15/09/2026) — todos con el MISMO ``Casse`` mínimo de 9
    campos (``Adresses``/``BaseImmat``/``CasseParametres``/``ClientId``/
    ``MaterialSheetLockTimeout``/``MessageMailCommandeExpediee``/
    ``MessageRefacturationFrais``/``TypeBaseVehicule``/``_id``), sin
    ``FraisContreRemboursement``. Ese valor real solo está en el
    ``Casse`` de la PRIMERA pieza (``LstPiece.items._items[0].Casse``),
    que SÍ es el objeto completo con toda la configuración de la
    sucursal — se usa ese."""
    lst_piece = _hijo(root, "LstPiece")
    items_wrap = _hijo(lst_piece, "items") if lst_piece is not None else None
    items_el = _hijo(items_wrap, "_items") if items_wrap is not None else None
    if items_el is None:
        return por_defecto
    for pieza in items_el:
        if _local(pieza.tag) != "Piece":
            continue
        if pieza.get(f"{{{_NS_XSI}}}nil") == "true":
            continue
        valor = _texto(_hijo(_hijo(pieza, "Casse"), "FraisContreRemboursement"))
        if valor:
            return valor
    # API 3.12: ya no viene en la pieza → el de get_frais_contre_remboursement.
    return por_defecto


def mutar_commande_para_factura(commande_root: ET.Element, *, duplicate_invoice_id: str,
                                nombre_archivo_generico: str = "Factura.pdf",
                                frais_contre_remb: str = "") -> ET.Element:
    """Aplica los 4 cambios confirmados (ver docstring del módulo) sobre
    una COPIA del Commande recibido — nunca muta el original, por si el
    llamador lo quiere conservar para comparar/depurar.

    Lanza ``AlterCommandeInseguroError`` si no encuentra alguno de los
    puntos de enganche esperados — mejor fallar aquí que mandar un
    Commande a medio construir sobre un pedido real."""
    root = copy.deepcopy(commande_root)

    valor_frais_cr = _valor_frais_contre_remb(root, frais_contre_remb)
    if not valor_frais_cr:
        raise AlterCommandeInseguroError(
            "No se encontró Casse.FraisContreRemboursement en ninguna pieza del "
            "pedido — no se puede construir FraisContreRemb con seguridad.")

    if _hijo(root, "DuplicateInvoiceId") is None:
        el = ET.Element(_clark("DuplicateInvoiceId"))
        el.text = str(duplicate_invoice_id)
        _insertar_en_orden_alfabetico(root, el)

    if _hijo(root, "FraisContreRemb") is None:
        el = ET.Element(_clark("FraisContreRemb"))
        el.text = valor_frais_cr
        _insertar_en_orden_alfabetico(root, el)

    statut_el = _hijo(root, "Statut")
    if statut_el is None:
        raise AlterCommandeInseguroError("No se encontró <Statut> en el pedido.")
    if statut_el.text and statut_el.text.strip() != "Commande":
        raise PedidoYaTramitadoError(
            f"El pedido ya tiene Statut={statut_el.text.strip()!r} — probablemente ya "
            "se subió la factura antes. No se reprocesa para evitar duplicar.")
    statut_el.text = "CommandeTraitee"

    lst_fich = _hijo(root, "LstFichiers")
    if lst_fich is None:
        raise AlterCommandeInseguroError("No se encontró <LstFichiers> en el pedido.")
    items_wrap = _hijo(lst_fich, "items")
    items_el = _hijo(items_wrap, "_items") if items_wrap is not None else None
    if items_el is None:
        raise AlterCommandeInseguroError("No se encontró LstFichiers.items._items en el pedido.")

    nuevo_fichero = ET.Element(_clark("CommandeFichier"))
    nuevo_fichero.set(f"{{{_NS_Z}}}Id", str(_SENTINEL + 1))
    file_name = ET.SubElement(nuevo_fichero, _clark("FileName"))
    file_name.set(f"{{{_NS_Z}}}Id", str(_SENTINEL + 2))
    file_name.text = nombre_archivo_generico
    file_type = ET.SubElement(nuevo_fichero, _clark("FileType"))
    file_type.text = "Invoice"

    # Patrón real confirmado: 4 huecos fijos, el nuevo fichero primero,
    # el resto i:nil="true" (mismo padding que el resto de colecciones
    # con 1-4 elementos de este documento).
    items_el.clear()
    items_el.set(f"{{{_NS_Z}}}Size", "4")
    items_el.append(nuevo_fichero)
    for _ in range(3):
        vacio = ET.SubElement(items_el, _clark("CommandeFichier"))
        vacio.set(f"{{{_NS_XSI}}}nil", "true")

    size_el = _hijo(items_wrap, "_size")
    version_el = _hijo(items_wrap, "_version")
    if size_el is not None:
        size_el.text = "1"
    if version_el is not None:
        try:
            version_el.text = str(int((version_el.text or "0").strip()) + 1)
        except ValueError:
            version_el.text = "1"

    return root


def extraer_datos_envio(commande_root: ET.Element) -> dict:
    """Lee el transportista/nº de seguimiento/fecha de envío YA
    presentes en ``Expeditions`` (el primer ``CommandeExpedition`` no
    vacío) — confirmado real (15/09/2026, pedido 30984228, confirmado
    por el propio usuario: "ya estaba subido el seguimiento", esta
    función NUNCA inventa/completa datos de envío que falten, solo lee
    lo que ya hay). Devuelve ``{}`` si el pedido no tiene ninguna
    expedición cargada todavía."""
    expediciones = _hijo(commande_root, "Expeditions")
    items_wrap = _hijo(expediciones, "items") if expediciones is not None else None
    items_el = _hijo(items_wrap, "_items") if items_wrap is not None else None
    if items_el is None:
        return {}
    for hijo in items_el:
        if _local(hijo.tag) != "CommandeExpedition":
            continue
        if hijo.get(f"{{{_NS_XSI}}}nil") == "true":
            continue
        transportista = _texto(_hijo(hijo, "NomTransporteur"))
        num_seguimiento = _texto(_hijo(hijo, "NumTransporteur"))
        # Registro parcial o con datos inválidos — se salta:
        # - sin transportista o sin nº de seguimiento
        # - NomTransporteur puramente numérico (ID de BD, no nombre real
        #   como "DHL" o "DB Schenker") — confirmado en producción
        # - NumTransporteur = "-" o "0" (placeholder vacío)
        if not (transportista and num_seguimiento):
            continue
        if transportista.isdigit() or num_seguimiento in ("-", "0"):
            continue
        fecha_txt = _texto(_hijo(hijo, "DateExpedition"))
        fecha_fmt = fecha_txt
        if fecha_txt:
            try:
                fecha_fmt = datetime.fromisoformat(fecha_txt.split(".")[0]).strftime("%d/%m/%Y")
            except ValueError:
                pass
        return {
            "transportista": transportista,
            "num_seguimiento": num_seguimiento,
            "fecha_envio": fecha_fmt,
        }
    return {}


def mutar_commande_para_envio(commande_root: ET.Element, *,
                              datos_envio_externo: dict | None = None) -> ET.Element:
    """Cambia ``StatutLivraison`` a ``"Send"`` y marca ``MailExpedie``/
    ``MailPret`` a ``true`` — confirmado real (15/09/2026, pedido
    30984228). A diferencia de ``mutar_commande_para_factura``, esto
    NUNCA toca ``Expeditions``: el seguimiento (transportista/nº) tiene
    que estar YA cargado de antemano en Opisto (o llegar en
    ``datos_envio_externo`` desde VentaOnline cuando Opisto no lo tiene
    todavía) — esta función solo refleja el cambio de estado, jamás
    inventa ni completa datos de envío que falten.

    ``datos_envio_externo``: si se pasa (dict con al menos
    ``transportista`` y ``num_seguimiento``, obtenido de VO), se omite
    la comprobación de Expeditions de Opisto — el llamador ya verificó
    que el seguimiento existe en VO. Si es None, se exige que exista en
    Opisto (comportamiento original).

    Lanza ``AlterCommandeInseguroError`` si no hay datos de envío en
    ninguno de los dos sitios, o ``PedidoYaEnviadoError`` si ya está
    en "Send" (para no re-notificar al cliente por email)."""
    root = copy.deepcopy(commande_root)

    if datos_envio_externo is None and not extraer_datos_envio(root):
        raise AlterCommandeInseguroError(
            "El pedido no tiene ningún transportista/nº de seguimiento cargado en "
            "Opisto (Expeditions vacío) — no se puede marcar como enviado sin eso.")

    statut_liv_el = _hijo(root, "StatutLivraison")
    if statut_liv_el is None:
        raise AlterCommandeInseguroError("No se encontró <StatutLivraison> en el pedido.")
    if statut_liv_el.text and statut_liv_el.text.strip() == "Send":
        raise PedidoYaEnviadoError(
            "El pedido ya tiene StatutLivraison=Send — no se reprocesa para evitar "
            "volver a notificar al cliente.")
    statut_liv_el.text = "Send"

    for nombre in ("MailExpedie", "MailPret"):
        el = _hijo(root, nombre)
        if el is None:
            nuevo = ET.Element(_clark(nombre))
            nuevo.text = "true"
            _insertar_en_orden_alfabetico(root, nuevo)
        else:
            el.text = "true"

    return root


# --- «Para preparar» → Preparado / Cancelado ---------------------------------
#
# Captura real 04/11/2026 (mitmproxy sobre Opisto Connect; pedidos 32676889
# → Preparado y 32678723 → Cancelado, ambos en la pestaña «Para preparar»,
# EtatPreparation=1, StatutLivraison=ToPrepare). Opisto Connect NO usa la
# API REST: reenvía el Commande completo con AlterCommande. Diferencias con
# el GetCommandesByIdVerrou, campo a campo:
#   Cancelado: StatutLivraison ToPrepare→Canceled, + FraisContreRemb.
#   Preparado: StatutLivraison ToPrepare→Prepared, + FraisContreRemb,
#              + MailPret=true, + Expeditions con UNA CommandeExpedition vacía
#              (4 huecos, el resto i:nil; _size 1). Antes manda el email
#              SendMailJetEtatColis «est maintenant prête…».
# El resto de diferencias (milisegundos de DateCreation, Emplacement
# traducido, Remboursable omitido) son de cómo serializa el cliente.

ETAT_PARA_PREPARAR = 1
STATUT_LIVRAISON_PARA_PREPARAR = "ToPrepare"
ESTADO_PREPARADO = "Prepared"
ESTADO_CANCELADO = "Canceled"
# Idioma del texto del email capturado (francés): Client.LanguageId = 1.
IDIOMA_EMAIL_PREPARADO = 1
TEXTO_EMAIL_PREPARADO = " est maintenant prête, elle sera envoyée prochainement.\n"


class PedidoNoParaPrepararError(RuntimeError):
    """El pedido ya no está en «Para preparar» (StatutLivraison != ToPrepare)."""


def listar_para_preparar(sesion: SesionOpisto, cli: httpx.Client,
                         casse_id: int) -> list[PedidoLigero]:
    """Pestaña «Para preparar» (EtatPreparation=1; búsqueda de solo lectura)."""
    return [p for p in listar_pedidos(sesion, cli, casse_id, etat_preparacion=ETAT_PARA_PREPARAR)
            if p.statut_livraison == STATUT_LIVRAISON_PARA_PREPARAR]


def statut_livraison(root: ET.Element) -> str:
    return _texto(_hijo(root, "StatutLivraison"))


def _poner(root: ET.Element, nombre: str, valor: str) -> None:
    el = _hijo(root, nombre)
    if el is None:
        el = ET.Element(_clark(nombre))
        _insertar_en_orden_alfabetico(root, el)
    el.text = valor


def _anadir_expedicion_vacia(root: ET.Element) -> None:
    expediciones = _hijo(root, "Expeditions")
    items_wrap = _hijo(expediciones, "items") if expediciones is not None else None
    items_el = _hijo(items_wrap, "_items") if items_wrap is not None else None
    if items_el is None:
        raise AlterCommandeInseguroError("No se encontró Expeditions.items._items en el pedido.")
    reales = [h for h in items_el if h.get(f"{{{_NS_XSI}}}nil") != "true"]
    if reales:
        return  # ya tiene expedición: no se añade otra
    items_el.clear()
    items_el.set(f"{{{_NS_Z}}}Size", "4")
    vacia = ET.SubElement(items_el, _clark("CommandeExpedition"))
    vacia.set(f"{{{_NS_Z}}}Id", str(_SENTINEL + 10))
    for _ in range(3):
        ET.SubElement(items_el, _clark("CommandeExpedition")).set(f"{{{_NS_XSI}}}nil", "true")
    size_el, version_el = _hijo(items_wrap, "_size"), _hijo(items_wrap, "_version")
    if size_el is not None:
        size_el.text = "1"
    if version_el is not None:
        try:
            version_el.text = str(int((version_el.text or "0").strip()) + 1)
        except ValueError:
            version_el.text = "1"


def mutar_commande_estado_preparacion(commande_root: ET.Element, nuevo: str, *,
                                      frais_contre_remb: str = "") -> ET.Element:
    """Copia del Commande con el cambio de la captura real (ver arriba).
    Solo desde ToPrepare: si el pedido ya cambió, PedidoNoParaPrepararError."""
    if nuevo not in (ESTADO_PREPARADO, ESTADO_CANCELADO):
        raise ValueError(nuevo)
    root = copy.deepcopy(commande_root)
    actual = statut_livraison(root)
    if actual != STATUT_LIVRAISON_PARA_PREPARAR:
        raise PedidoNoParaPrepararError(
            f"El pedido tiene StatutLivraison={actual!r}, no «Para preparar»: no se toca.")
    if _hijo(root, "FraisContreRemb") is None:
        valor = _valor_frais_contre_remb(root, frais_contre_remb)
        if not valor:
            raise AlterCommandeInseguroError(
                "No se encontró Casse.FraisContreRemboursement en ninguna pieza del pedido.")
        _poner(root, "FraisContreRemb", valor)
    _poner(root, "StatutLivraison", nuevo)
    if nuevo == ESTADO_PREPARADO:
        _poner(root, "MailPret", "true")
        _anadir_expedicion_vacia(root)
    return root


def datos_email_preparado(root: ET.Element) -> dict:
    """Email, nombre («Titre Nom Prenom» del Client), fecha del pedido
    (dd/mm/aaaa) e idioma del cliente, como en la captura real."""
    client = _hijo(root, "Client")
    nombre = " ".join(x for x in (_texto(_hijo(client, "Titre")), _texto(_hijo(client, "Nom")),
                                  _texto(_hijo(client, "Prenom"))) if x)
    fecha = _texto(_hijo(root, "DateCreation"))
    try:
        fecha = datetime.fromisoformat(fecha.split(".")[0]).strftime("%d/%m/%Y")
    except ValueError:
        pass
    try:
        idioma = int(_texto(_hijo(client, "LanguageId")) or 0)
    except ValueError:
        idioma = 0
    return {"email": _texto(_hijo(client, "Mail")), "nombre": nombre, "fecha": fecha,
            "idioma": idioma}


def _xml_argumentos_email_preparado(email: str, nombre: str, order_id: int, fecha: str,
                                    idioma: int) -> str:
    """Los 12 argumentos tal cual la captura (los nulos con z:Ref a la cadena vacía)."""
    nulo = '<a:anyType z:Ref="8" i:nil="true"/>'
    return (_arg_string(email, 3) + _arg_string(nombre, 4) + _arg_int32(order_id, 5)
            + _arg_string(fecha, 6) + _arg_string(TEXTO_EMAIL_PREPARADO, 7)
            + '<a:anyType z:Id="8" z:Type="System.String" z:Assembly="0"/>'
            + nulo + nulo + _arg_bool(False, 9) + _arg_bool(True, 10) + nulo
            + _arg_int32(idioma, 11))


def enviar_email_preparado(sesion: SesionOpisto, cli: httpx.Client, root: ET.Element,
                           order_id: int) -> None:
    """``SendMailJetEtatColis`` «su pedido está preparado». Solo hay captura del
    texto en francés (LanguageId 1): con otro idioma no se manda nada."""
    d = datos_email_preparado(root)
    if d["idioma"] != IDIOMA_EMAIL_PREPARADO or not d["email"]:
        raise ValueError(f"Sin email capturado para el idioma {d['idioma']}")
    argumento = _xml_argumentos_email_preparado(d["email"], d["nombre"], order_id,
                                                d["fecha"], d["idioma"])
    cuerpo = _xml_envoltorio("SendMailJetEtatColis", argumento, operation_id=12,
                             argument_count=12)
    sesion.llamar(cli, "SendMailJetEtatColis", cuerpo)



def construir_peticion_alter_commande(commande_mutado: ET.Element) -> bytes:
    """Envuelve el Commande ya mutado en el sobre MainServiceRequest/
    Arguments/OperationName=AlterCommande — ver docstring del módulo
    para el porqué de los z:Id centinela."""
    ET.register_namespace("z", _NS_Z)
    ET.register_namespace("i", _NS_XSI)
    ET.register_namespace("a", _NS_ARRAYS)

    main = ET.Element(f"{{{_NS_SERVICES}}}MainServiceRequest")
    main.set(f"{{{_NS_Z}}}Id", str(_SENTINEL + 100))
    main.set(f"{{{_NS_Z}}}Type", "Opisto.Shared.Models.Services.MainServiceRequest")
    main.set(f"{{{_NS_Z}}}Assembly", _ASM_SHARED)

    args = ET.SubElement(main, f"{{{_NS_SERVICES}}}Arguments")
    args.set(f"{{{_NS_Z}}}Id", str(_SENTINEL + 101))
    args.set(f"{{{_NS_Z}}}Size", "1")

    any_type = ET.SubElement(args, f"{{{_NS_ARRAYS}}}anyType")
    any_type.set(f"{{{_NS_Z}}}Id", str(_SENTINEL + 102))
    any_type.set(f"{{{_NS_Z}}}Type", "Opisto.Shared.Models.Specific.Commande")
    any_type.set(f"{{{_NS_Z}}}Assembly", _ASM_SHARED)
    for hijo in list(commande_mutado):
        any_type.append(hijo)

    op = ET.SubElement(main, f"{{{_NS_SERVICES}}}OperationName")
    op.set(f"{{{_NS_Z}}}Id", str(_SENTINEL + 103))
    op.text = "AlterCommande"

    cuerpo = ET.tostring(main, encoding="utf-8", xml_declaration=False)
    return b'<?xml version="1.0" encoding="utf-8"?>' + cuerpo


def alter_commande(sesion: SesionOpisto, cli: httpx.Client,
                   commande_mutado: ET.Element) -> int:
    """Manda el AlterCommande de verdad — escritura real e IRREVERSIBLE.
    Devuelve el int de respuesta (sin significado confirmado)."""
    cuerpo = construir_peticion_alter_commande(commande_mutado)
    xml_texto = sesion.llamar(cli, "AlterCommande", cuerpo)
    try:
        return int((xml_texto or "0").strip())
    except ValueError:
        return -1


# --- Lectura de campos útiles para mostrar al operario ---------------------

def commande_resumen(root: ET.Element) -> dict:
    client_el = _hijo(root, "Client")
    nombre = _texto(_hijo(client_el, "Nom")) if client_el is not None else ""
    return {
        "id": _texto(_hijo(root, "Id")) or _texto(_hijo(root, "CodeCommande")),
        "statut": _texto(_hijo(root, "Statut")),
        "cliente": nombre,
        "num_order": _texto(_hijo(root, "NumOrder")),
    }


# --- API REST opisto.pro (marcar enviado) ------------------------------------

def cargar_credenciales_rest() -> tuple[str, str, str]:
    """(rest_secret_id, rest_username, rest_password) para la API REST
    de opisto.pro — leídos de cred_opisto.json (mismo fichero que las
    credenciales WCF), claves: rest_secret_id, rest_username, rest_password.
    Configúralos con set_Credenciales_Opisto.bat."""
    data = leer_cred("cred_opisto.json")
    secret_id = _get_ci(data, "rest_secret_id")
    username = _get_ci(data, "rest_username")
    password = _get_ci(data, "rest_password")
    if not (secret_id and username and password):
        raise SinCredencialesOpistoError(
            f"Faltan credenciales REST de Opisto en {origen_cred('cred_opisto.json')} "
            "(claves: rest_secret_id, rest_username, rest_password) -- "
            "ejecuta set_Credenciales_Opisto.bat para configurarlas.")
    return secret_id, username, password


def auth_opisto_pro(cli: httpx.Client) -> str:
    """Token de la API REST opisto.pro (POST /api/v1.0/Auth).
    Carga las credenciales desde cred_opisto.json (rest_secret_id /
    rest_username / rest_password) y devuelve el accessToken."""
    secret_id, username, password = cargar_credenciales_rest()
    try:
        r = cli.post(
            OPISTO_PRO_AUTH_URL,
            json={"secretId": secret_id, "userName": username, "password": password},
            headers={"accept": "text/plain", "Content-Type": "application/json"})
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise SesionOpistoError(
            f"opisto.pro: error de autenticacion: {e}") from e
    # Respuesta real confirmada: JSON {"data": {"accessToken": "...", ...}}
    try:
        token = r.json()["data"]["accessToken"]
    except (ValueError, KeyError, TypeError):
        token = r.text.strip().strip('"')
    if not token:
        raise SesionOpistoError(
            "opisto.pro no devolvio token en la autenticacion.")
    return token


def actualizar_estado_enviado_pro(cli: httpx.Client, token: str, order_id: int,
                                   external_id: str, carrier_name: str,
                                   tracking_number: str,
                                   shipping_status: int = 3) -> str:
    """POST /api/v1.0/orders/{order_id}/status — actualiza el estado del pedido.

    Confirmado real (15/09/2026):
    - externalId: id_referencia_plataforma de la pieza en VO
    - shippingStatus: 3 (enviado) | 5 (cancelado)
    - carrierName / trackingNumber: requeridos para status=3, vacíos para status=5
    Cabecera de autorizacion: 'token' (no 'Authorization: Bearer')."""
    try:
        r = cli.post(
            f"{OPISTO_PRO_BASE}/orders/{order_id}/status",
            json={
                "externalId": str(external_id),
                "shippingStatus": shipping_status,
                "carrierName": carrier_name,
                "trackingNumber": tracking_number,
            },
            headers={
                "Content-Type": "application/json",
                "Accept": "text/plain",
                "token": token,
            })
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise SesionOpistoError(
            f"opisto.pro: error al actualizar estado del pedido {order_id}: {e}") from e
    return r.text


def marcar_rotura_stock_opisto(sesion: SesionOpisto, cli: httpx.Client,
                                order_id: int, external_id: str,
                                *, dry_run: bool = False) -> None:
    """Rotura de stock a Opisto: shippingStatus=5 (cancel·lat)."""
    if dry_run:
        print(f"[--dry-run] POST /api/v1.0/orders/{order_id}/status (shippingStatus=5)")
        return
    token = auth_opisto_pro(cli)
    actualizar_estado_enviado_pro(cli, token, order_id,
                                   external_id=external_id,
                                   carrier_name="",
                                   tracking_number="",
                                   shipping_status=5)


def marcar_sin_transporte_opisto(*_args, **_kwargs) -> None:
    """No-op — en Opisto la cancel·lació ja es fa via marcar_rotura_stock_opisto."""
