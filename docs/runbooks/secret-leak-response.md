# Driftmanual: Hemlighet har läckt

**Syfte:** Stoppa spridning av en token, API-nyckel eller OAuth-kod, rotera berörd credential och lämna ett spår utan att kopiera hemligheten igen.  
**Målgrupp:** Oscar (`full_admin`). Jonatan (`viewer`) underrättas om kunddata berörts.  
**Läs först:** [`model-oauth.md`](model-oauth.md) och [`CURRENT_STATE.md`](../CURRENT_STATE.md).

## Ordlista

| Term | Betydelse |
|------|-----------|
| **Läcka** | En hemlighet har synts i chat, logg, git, telemetry, UI eller en export. |
| **Felklass** | `auth`, `config`, `rate limit` eller `unavailable`. Använd alltid felklassen, aldrig råtexten. |
| **`AZOM_DATA_DIR`** | Datakatalog där `model_oauth/` och `ssh-keys/` sparas: `/var/lib/azom` (systemd) eller `/app/.azom-data` (Docker Compose). |

## Gör / Gör inte

**Gör:**
- Stoppa spridningen omedelbart och rotera hemligheten hos respektive ägare innan något annat.
- Sök efter `route_id`, felklass och filnamn i stället för att klistra in hemligheten i kommandon.

**Gör inte:**
- Klistra aldrig in den läckta nyckeln i nya meddelanden, ärenden, runbooks, git-commits eller terminalhistorik.
- Läs, kopiera eller rotera aldrig Grok Builds `auth.json`.
- Återanvänd aldrig Gmail-, Google Marketing-, GSC- eller Codex-klienter för modellroutern.

## 1. Stoppa spridning

1. Sluta skriva hemligheten i nya meddelanden, issues och dokument.
2. Om den ligger i ett git-spår som inte är pushat: ta bort raden innan commit. Pusha inte för att "städa".
3. Om den redan är pushad: Oscar roterar hemligheten först. Historikstädning är ett separat beslut.

## 2. Spärra och rotera

| Ägare | Åtgärd |
|-------|--------|
| **ChatGPT OAuth** | Oscar använder **Koppla från** / **Återanslut** på `/oscar` (rensar `AZOM_DATA_DIR/model_oauth/openai_default.json`). Azom roterar inte Grok Builds fil. |
| **Grok Build** | Den som äger Grok Build-sessionen loggar in igen där (`grok login --device-auth`). Läs inte `auth.json`. |
| **xAI API-nyckel** | Oscar byter `XAI_API_KEY` i `/opt/azom-agent/.env` (eller Docker-env) och startar om berörda tjänster. |
| **OpenRouter** | Oscar byter `OPENROUTER_API_KEY` i `.env` och startar om `azom-dashboard`, `azom-bot` och timers. |
| **Gateway-token eller provider-nyckel i OpenClaw-config** | Oscar roterar hos leverantören och uppdaterar config via `openclaw secrets`, inte genom att klistra in nyckeln i en chatt. |
| **Gmail, Google Marketing eller GSC** | Egen OAuth-klient (`/oauth/gmail/start`, `/oauth/google/start`, `/oauth/gsc/start`). Återanvänd den inte för modellroutern. |
| **WordPress Bridge / SFTP / Woo** | Oscar roterar `WP_BRIDGE_SECRET_<SITE>` (med `AZOM_BRIDGE_SECRET_PREVIOUS` för noll-avbrott), `WP_SECRET_<SITE>`, `WOO_SECRET_<SITE>`, `WOO_WEBHOOK_SECRET` eller per-site SSH-nyckel i `/wp/<site_id>/ssh`. |

## 3. Sök utan att sprida

Sök efter `route_id`, felklass, nyckelnamn och filnamn — aldrig efter den läckta strängen i ett kommando som kan hamna i loggar eller shell-historik:

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
sudo -u azom grep -n -E 'model_route_error|auth|Authorization' /var/lib/azom/telemetry.jsonl /var/lib/azom/audit.jsonl | tail -n 20 || true
# expect: endast event-typer och felklasser (inga tokens eller headers får synas)
```

Kontrollera därefter att träffarna bara pekar ut platsen, utan att kopiera ett nytt exemplar av hemligheten in i incidentrapporten.

## 4. Meddela

Säg till Oscar vad som läckt (typ av hemlighet, inte värdet), var det syntes och om det är roterat. Jonatan får veta om kunddata ingick, utan att få själva hemligheten.

## 5. Dokumentera och verifiera

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops ops status
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops systemcheck --mode auto
# expect: friska tjänster och roterade credentials utan läckta nycklar i statusutskrift
```

Skriv datum, typ av hemlighet, yta, ägare och att värdet inte sparades i rapporten. Länka hit. Markera inte live-soak eller FU9 som klart.

## 6. Hindra upprepning

- Inga tokens i Markdown, tester eller exempel.
- Telemetry ska ha `route_id`, modell och usage, inte `Authorization`-headers.
- `openclaw doctor` varnar när `openclaw.json` har hemligheter i klartext. Migrera dem till `SecretRefs` när Oscar har ett underhållsfönster. Gör det inte mitt i en incident om gateway redan är nere.
