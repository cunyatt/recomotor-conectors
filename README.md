# recomotor-conectors

Connectors de xat dels marketplaces de Recomotor i els clients de sessió que necessiten.
Els fan servir **VOTools** (l'app d'escriptori) i la **safata de xats** (`recomotor-chat`), sense que cap
dels dos depengui de l'altre.

Extret de Recomotor_VOTools (branca `feature/whatsapp-24h`, commit `0266668`) amb `git filter-repo`,
conservant la història d'aquests fitxers.

## Contingut

| Mòdul | Abans a VOTools | Què fa |
|---|---|---|
| `recomotor_conectors.chats` | `src/chats` | Contracte `ConectorChat` (`modelo`) i un connector per plataforma: eBay, Respond.io, Ovoko, Ecooparts, RecambioFácil, Opisto, FranceCasse |
| `recomotor_conectors.marketplaces.{ebay,ecooparts,opisto,francecasse}.client` | `src/marketplaces/*/client.py` | Sessió amb cada portal (els xats la reutilitzen) |
| `recomotor_conectors.credencials` | `src/lib/credencials.py` | `appdata_dir()`, `leer_json()` i `leer_cred()` (entorn o fitxer) |
| `recomotor_conectors.correo.gmail` | `src/correo/gmail.py` | OAuth de Google i lectura de fils (el fan servir `chats.drive` i la safata) |
| `recomotor_conectors.anonimizar` | `src/ia/anonimizar.py` | Filtre de dades personals |

## Credencials

Cada connector llegeix les seves credencials amb `credencials.leer_cred("cred_<nom>.json")`:

1. **Variables d'entorn** `CRED_<NOM>__<CAMP>` (el que fa servir el servidor de la safata, des del seu `.env`).
   `<NOM>` és el nom del fitxer sense `cred_` ni `.json`, en majúscules; `__` separa el camp. Exemple:
   `cred_ebay.json` → `CRED_EBAY__APP_ID`, `CRED_EBAY__CERT_ID`, `CRED_EBAY__REFRESH_TOKEN`.
2. Si no n'hi ha cap, el **fitxer** `%APPDATA%\RecomotorAHK\cred_<nom>.json` (Linux: `~/.config/RecomotorAHK/`),
   com fins ara (VOTools no canvia res).

Les dues fonts no es barregen. Per convertir els fitxers d'un PC en línies de `.env`:

```bash
python -m recomotor_conectors.credencials ebay respondio ovoko_web gmail_cliente gmail_token > cred.env
```

`cred.env` porta secrets: copia'l només al `.env` del servidor i esborra'l. Les sessions dels portals
(`*_session.json`) continuen sent fitxers d'estat a la carpeta d'APPDATA.

## Instal·lar

```bash
pip install "recomotor-conectors @ git+https://github.com/cunyatt/recomotor-conectors.git@v0.2.0"
# per desenvolupar:
pip install -e ".[dev]" && python -m pytest
```

## Regles

- Els canvis als connectors es fan **aquí**, no a VOTools ni a la safata.
- Cada versió que es faci servir porta una etiqueta (`vX.Y.Z`); VOTools i la safata la fixen a les seves dependències.
- Mai credencials ni dades de clients al repositori.
