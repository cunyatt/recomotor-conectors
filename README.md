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
| `recomotor_conectors.credencials` | `src/lib/credencials.py` | `appdata_dir()` i `leer_json()` |
| `recomotor_conectors.correo.gmail` | `src/correo/gmail.py` | OAuth de Google (el fa servir `chats.drive`) |
| `recomotor_conectors.anonimizar` | `src/ia/anonimizar.py` | Filtre de dades personals |

Les credencials continuen a `%APPDATA%\RecomotorAHK\` (Linux: `~/.config/RecomotorAHK/`), com fins ara.

## Instal·lar

```bash
pip install "recomotor-conectors @ git+https://github.com/cunyatt/recomotor-conectors.git@v0.1.0"
# per desenvolupar:
pip install -e ".[dev]" && python -m pytest
```

## Regles

- Els canvis als connectors es fan **aquí**, no a VOTools ni a la safata.
- Cada versió que es faci servir porta una etiqueta (`vX.Y.Z`); VOTools i la safata la fixen a les seves dependències.
- Mai credencials ni dades de clients al repositori.
