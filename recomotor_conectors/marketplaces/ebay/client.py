"""eBay (cuenta recomotor-es): API oficial Sell Fulfillment con OAuth.

Probado de verdad el 04/11/2026 (repo ``ebay-refresh-token`` y pedido
01-15405-30243):

- Token: ``POST https://api.ebay.com/identity/v1/oauth2/token`` con Basic
  base64(app_id:cert_id) y ``grant_type=refresh_token`` → ``access_token``
  que dura 7200 s. Se pide uno nuevo cuando caduca (no hay que tocar nada).
- Pedidos sin enviar: ``GET /sell/fulfillment/v1/order`` con
  ``filter=orderfulfillmentstatus:{NOT_STARTED|IN_PROGRESS}``.
- Subir el seguimiento: ``POST /order/{orderId}/shipping_fulfillment``
  ``{lineItems[{lineItemId, quantity}], shippedDate, shippingCarrierCode,
  trackingNumber}`` → 201; el pedido pasa a FULFILLED y eBay avisa al
  comprador. ``shippingCarrierCode`` acepta el nombre que sale en la web de
  eBay («DHL Express Spain», «DB Schenker»…), como en los 302 envíos
  anteriores.

Credenciales compartidas en ``%APPDATA%\\RecomotorAHK\\cred_ebay.json``
``{"app_id", "cert_id", "refresh_token"}``. Nunca salen en un error.
"""

from __future__ import annotations

import base64
import time
from datetime import datetime, timezone

import httpx

from recomotor_conectors.credencials import appdata_dir, leer_json

FICHERO = "cred_ebay.json"
TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
API = "https://api.ebay.com/sell/fulfillment/v1"
_TIMEOUT = 40.0
FILTRO_SIN_ENVIAR = "orderfulfillmentstatus:{NOT_STARTED|IN_PROGRESS}"


class EbayError(RuntimeError):
    pass


class SinCredencialesEbayError(EbayError):
    pass


def cargar_credenciales() -> tuple[str, str, str]:
    datos = leer_json(appdata_dir() / FICHERO)
    valores = tuple(str(datos.get(k) or "").strip() for k in ("app_id", "cert_id", "refresh_token"))
    if not all(valores):
        raise SinCredencialesEbayError("Faltan las credenciales de eBay (App ID, Cert ID y "
                                       "refresh token).")
    return valores  # type: ignore[return-value]


class SesionEbay:
    def __init__(self, credenciales: tuple[str, str, str] | None = None) -> None:
        self._app, self._cert, self._refresh = credenciales or cargar_credenciales()
        self._token = ""
        self._caduca = 0.0

    def _secretos(self, texto: str) -> str:
        for s in (self._cert, self._refresh, self._token):
            if s:
                texto = texto.replace(s, "<oculto>")
        return texto

    def token(self, cli: httpx.Client) -> str:
        if self._token and time.monotonic() < self._caduca:
            return self._token
        basic = base64.b64encode(f"{self._app}:{self._cert}".encode()).decode()
        try:
            r = cli.post(TOKEN_URL, headers={"Authorization": f"Basic {basic}"},
                         data={"grant_type": "refresh_token", "refresh_token": self._refresh},
                         timeout=_TIMEOUT)
        except httpx.HTTPError as e:
            raise EbayError(self._secretos(f"eBay: error de red pidiendo el token: {e}")) from None
        datos = r.json() if r.content else {}
        if r.status_code != 200 or not datos.get("access_token"):
            desc = datos.get("error_description") or datos.get("error") or r.status_code
            raise EbayError(self._secretos(f"eBay: no se ha podido renovar el token ({desc})."))
        self._token = datos["access_token"]
        self._caduca = time.monotonic() + float(datos.get("expires_in") or 7200) - 120
        return self._token

    def _pedir(self, cli: httpx.Client, metodo: str, ruta: str, **kwargs) -> httpx.Response:
        for intento in range(2):
            try:
                r = cli.request(metodo, f"{API}{ruta}", timeout=_TIMEOUT,
                                headers={"Authorization": f"Bearer {self.token(cli)}",
                                         "Content-Type": "application/json"}, **kwargs)
            except httpx.HTTPError as e:
                raise EbayError(self._secretos(f"eBay: error de red en {ruta}: {e}")) from None
            if r.status_code == 401 and intento == 0:
                self._token = ""
                continue
            if r.status_code >= 400:
                raise EbayError(self._secretos(f"eBay: HTTP {r.status_code} en {ruta}: "
                                               f"{r.text[:300]}"))
            return r
        raise EbayError("eBay: token rechazado.")

    # --- Lectura ------------------------------------------------------------
    def pedidos_sin_enviar(self, cli: httpx.Client, maximo: int = 200) -> list[dict]:
        salida: list[dict] = []
        offset = 0
        while len(salida) < maximo:
            datos = self._pedir(cli, "GET", "/order", params={
                "filter": FILTRO_SIN_ENVIAR, "limit": "50", "offset": str(offset)}).json()
            pedidos = datos.get("orders") or []
            salida.extend(pedidos)
            offset += len(pedidos)
            if not pedidos or offset >= int(datos.get("total") or 0):
                break
        return salida

    def pedido(self, cli: httpx.Client, order_id: str) -> dict:
        return self._pedir(cli, "GET", f"/order/{order_id}").json()

    # --- Escritura ----------------------------------------------------------
    def subir_seguimiento(self, cli: httpx.Client, pedido: dict, transportista: str,
                          seguimiento: str, fecha: datetime | None = None) -> str:
        """Marca el pedido como enviado con su seguimiento. Devuelve el id del
        fulfillment (cabecera Location)."""
        if not transportista or not seguimiento:
            raise ValueError("Faltan el transportista o el seguimiento.")
        fecha = fecha or datetime.now(timezone.utc)
        cuerpo = {
            "lineItems": [{"lineItemId": li["lineItemId"], "quantity": li.get("quantity", 1)}
                          for li in pedido.get("lineItems") or []],
            "shippedDate": fecha.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "shippingCarrierCode": transportista,
            "trackingNumber": seguimiento,
        }
        r = self._pedir(cli, "POST", f"/order/{pedido['orderId']}/shipping_fulfillment",
                        json=cuerpo)
        return r.headers.get("location", "").rsplit("/", 1)[-1]


# --- Datos del pedido -----------------------------------------------------------

def pais_comprador(pedido: dict) -> str:
    try:
        envio = pedido["fulfillmentStartInstructions"][0]["shippingStep"]["shipTo"]
        return str(envio["contactAddress"]["countryCode"]).upper()
    except (KeyError, IndexError, TypeError):
        return ""


def cancelacion_pedida(pedido: dict) -> bool:
    return (pedido.get("cancelStatus") or {}).get("cancelState", "NONE_REQUESTED") != \
        "NONE_REQUESTED"
