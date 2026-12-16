# Pilot-drift — AzomOps

**Purpose:** Daglig drift, dashboard-användning, live soak-checklista och eskalering för Azom-piloten.  
**Audience:** Oscar (host/secrets) och Jonatan (approve). Coding agents får läsa men **får inte** markera soak som klar.  
**Read this first:** [`CURRENT_STATE.md`](CURRENT_STATE.md), [`CASES.md`](CASES.md), [`MESSENGER_OPENCLAW.md`](MESSENGER_OPENCLAW.md).

**I korthet:** Piloten är en butik, en kö och två chattar. Jonatan godkänner kundsvar. Oscar äger värd, hemligheter och modeller. Funktionskartan som förklarar hela produkten är [`FUNKTIONER.md`](FUNKTIONER.md). Den här filen är hur ni kör den, inklusive live-soak som ännu inte är gjord.

## Ordlista

| Term | Betydelse |
|------|-----------|
| **Daily driver** | Meta Messenger — primär chat för Jonatan. |
| **Backup chat** | Telegram — samma bot-hjärna. |
| **Full power** | Dashboard — draft-redigering, orderpanel, poll, bulk close, settings. |
| **Live soak (A1)** | Mänsklig verifiering på riktig host innan auto-send ens diskuteras. |
| **★ / suggest-approve** | Systemet föreslår approve; människa måste fortfarande bekräfta. |
| **Null-send** | Profil som vägrar kundmail och skriver FU9-skuggspår (`AZOM_NULL_SEND`). Default **av**. |
| **Shadow Live Ledger** | Skuggobservationer under null-send; badge i `/cases`; Oscar läser `cases shadow-report`. |

## Roller i drift

| Vem | Gör |
|-----|-----|
| **Oscar** | Host, secrets, probes, systemd, backup, eskaleringar, experiment-flaggor, shadow-report, marketing mutate |
| **Jonatan** | Triage, ★-urval, godkänn & skicka, stäng utan svar, marketing suggest (negatives) |
| **Agent (automation)** | Poll, draft, readiness — **skickar inte** kundmail utan human path |

## Ytor (var gör du vad)

| Yta | Roll | Doc |
|-----|------|-----|
| Messenger | Daglig triage / approve | [`MESSENGER_OPENCLAW.md`](MESSENGER_OPENCLAW.md) |
| Telegram | Backup | [`TELEGRAM_OPENCLAW.md`](TELEGRAM_OPENCLAW.md) |
| Dashboard `/cases` | Full power | denna fil + [`CASES.md`](CASES.md) |
| Dashboard `/marketing` | Ads+GA4 ledger / HITL | [`MARKETING_GOOGLE.md`](MARKETING_GOOGLE.md) |
| Dashboard `/seo` | SEO Studio (audit, parity, länkpaket, Change Vault) | [`SEO_STUDIO.md`](SEO_STUDIO.md) |
| Dashboard `/shop-intel` | Webshop Intelligence (butiksinlärning, säkerhet, drift) | [`SHOP_INTEL.md`](SHOP_INTEL.md) |
| Dashboard `/research` | Webbsök och asynkron Deep Research (`res-*`) | [`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md) |
| Dashboard `/wp` | Webbplatser, granskning, lokal staging & 4-stegs-promovering | [`WORDPRESS_OPS.md`](WORDPRESS_OPS.md) |
| Dashboard `/onboarding` | Checklist, Gmail connect | — |
| Dashboard `/settings` | Jonatan non-secret | — |
| Dashboard `/oscar` · `/ops/runtime` | Admin: secrets, probes, modeller, GC & runtime-hälsa | — |
| CLI | Poll, status, kpis, shadow-report, `ops gc` | [`CLI_REFERENCE.md`](CLI_REFERENCE.md) |

### Dashboard — snabbkarta

| Path | Syfte |
|------|--------|
| `/` | Översikt, nav-badges, probe-status |
| `/onboarding` | Wizard: secrets checklist, health, Gmail |
| `/settings` | Non-secret config (Jonatan) |
| `/cases` | Kö, filter `suggest=1`, draft, approve, close, skugg-badges |
| `/cases/<id>` | Orderpanel, spara draft, regenerate, approve-confirm |
| `/marketing` | Ads+GA4 digest + suggest HITL |
| `/seo` | SEO Studio (`/seo`, `/seo/vendors`, `/seo/parity`, `/seo/digest`) |
| `/shop-intel` | Webshop Intelligence (`/shop-intel`, schema Oscar-only) |
| `/research` | Snabbsök, asynkrona research-jobb (`res-*`), status, styrning och export |
| `/wp` | Webbplatser, granskning, plugins, staging-mirror & 4-stegs-promovering |
| `/interact` | Utkast-sandlåda. Skickar inte |
| `/data/telemetry`, `/data/audit` | Förbrukning och spår |
| `/oscar` | Admin: secrets, probes, modeller, resolve escalations |
| `/oscar/google` | Google Marketing (GA4) & Search Console (GSC) config/probes (Oscar) |
| `/oscar/behavior` | Versionerade promptar |
| `/ops/runtime` | Runtime-hälsa & `POST /ops/runtime/gc` diskstädning (Oscar; även `/oscar/runtime`) |
| `/oauth/gmail/start` | Gmail browser OAuth |
| `/oauth/google/start` | Marketing Google OAuth (Oscar) |
| `/oauth/openai/start` | ChatGPT-session (Oscar) |
| `/health` | Liveness + poll-readiness (publik) |

Basic Auth: `jonatan` / `DASHBOARD_PASSWORD` · `oscar` / `DASHBOARD_OSCAR_PASSWORD`.  
Mock-lösen `jonatan`/`oscar` gäller **bara** när `AZOM_USE_MOCK=1`.

**Gör:** Bulk close med RBAC/CSRF när det är avsiktligt.  
**Gör inte:** Förvänta dig bulk approve/send — det finns inte med flit.

## Prod-tjänster (systemd — 12 unitfiler: 7 `.service`, 5 `.timer`)

| Unit | Syfte |
|------|--------|
| `azom-dashboard.service` | Flask/Waitress 127.0.0.1:8080 (Messenger- + Woo-webhook + OAuth) |
| `azom-bot.service` | Telegram long-poll (ingen Messenger-unit) |
| `azom-cases-poll.timer` | Cases poll var 5:e minut |
| `azom-daily-brief.timer` | Daglig brief |
| `azom-backup.timer` | Online-backup av data |
| `azom-retention-purge.timer` | GDPR retention |
| `azom-shop-intel.timer` | Daglig Webshop Intelligence (`bin/shop-intel.sh` → `shop-intel schedule-run`) |

Sökvägar i systemd: kod `/opt/azom-agent`, data `/var/lib/azom` (`AZOM_DATA_DIR`), loggar `/var/log/azom`, env `/opt/azom-agent/.env`. (Docker Compose använder i stället imagen `azom-agent:3.0` med `/app/.azom-data` — se [`DOCKER_CONFIG_OVERLAY.md`](DOCKER_CONFIG_OVERLAY.md).)  
Basic Auth-användarnamn kommer från `config/profile.yaml` (Azom-default `jonatan` / `oscar`; lösen via env) — se [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md). `/metrics` kräver `METRICS_SCRAPE_TOKEN` (Caddy/Nginx blockerar `/metrics` externt med 403).

## Daglig hälsokoll

```bash
# cwd: /opt/azom-agent (prod) — AZOM_USE_MOCK=0
source .venv/bin/activate
python -m ecom_ops status
python -m ecom_ops ops status
python -m ecom_ops --actor oscar ops gc --dry-run
curl -sS http://127.0.0.1:8080/health | head
python -m ecom_ops cases list --status open,escalated
python -m ecom_ops kpis --days 7
bash bin/daily-brief-azom.sh
# expect: status/ops status utan kritiska fel; partial poll → eskalering / last_case_poll.errors
```

Messenger: `/help` `/cases` `/brief` `/marketing` `/seo` `/shop-intel` `/wp` `/search` `/research`  
Telegram backup: samma kommandon (+ Oscar-only `/ops`). Live-egress för webbsökning kräver `AZOM_USE_MOCK=0` och `AZOM_WEB_SEARCH_ENABLED=1` / `AZOM_RESEARCH_ENABLED=1` i processmiljön (avstängt som standard; se [`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md)).

Dashboard visar en **null-send**-banner/badge när `AZOM_NULL_SEND=1` (kundmail skickas inte).

## Backup

`/health` (publik) inkluderar additivt: `null_send`, `budget_ratio`, `budget_pacing_warn`, `last_poll_errors` (utöver readiness).

Känd backup-väg ska finnas för:

- `$AZOM_DATA_DIR/cases.db`
- `$AZOM_DATA_DIR/secrets.env`
- `$AZOM_DATA_DIR/oauth/gmail.json` (om Gmail OAuth används)

Vid korrupt DB: [`runbooks/cases-db-corrupt.md`](runbooks/cases-db-corrupt.md).

## Live soak-checklista (A1 / FU6)

**Ägare:** Oscar (ops) + Jonatan (approve-sample).  
**Status:** **Inte körd på prod.** Agents får inte markera detta som klart.  
**Syfte:** Verifiera suggest-approve, approve&nästa, poll och KPI på riktig (eller staging) host innan auto-send-diskussion.

### Pre-flight

Read-only automation (never writes this outcome log):

```bash
# cwd: /opt/azom-agent (prod) or repo root (mock)
python -m ecom_ops soak-preflight
# expect: JSON with ok true/false and soak_complete: false
```

```text
[ ] AZOM_USE_MOCK=0 på prod-host
[ ] TELEGRAM_ALLOWED_CHAT_IDS satt (tom i live = fail-closed)
[ ] TELEGRAM_ACTOR_MAP satt (tom i live = fail-closed; unmapped nekas)
[ ] MESSENGER_ALLOWED_PSIDS satt (Jonatan PSID i prod; tom = fail-closed)
[ ] MESSENGER_ACTOR_MAP satt (tom i live = fail-closed)
[ ] MESSENGER_PAGE_ACCESS_TOKEN + APP_SECRET + VERIFY_TOKEN satt
[ ] AZOM_DASHBOARD_PUBLIC_URL satt (HTTPS, utan trailing slash)
[ ] curl /health → messenger.send_enabled: true
[ ] Meta webhook: messages + messaging_postbacks → /webhooks/messenger
[ ] AZOM_AUTO_SEND_KILL=1 valfritt bälte; cases_ai auto_send_enabled: false
[ ] Mailbox / Gmail OAuth OK
[ ] systemd: azom-dashboard (+ bot om Telegram), cases-poll/daily-brief/backup/retention/shop-intel timers active
[ ] Backupväg känd för cases.db + secrets.env (+ oauth/gmail.json)
```

### Soak-script (en session)

```bash
cd /opt/azom-agent
source .venv/bin/activate
export AZOM_USE_MOCK=0

python -m ecom_ops status
curl -sS http://127.0.0.1:8080/health | head

python -m ecom_ops cases poll
# expect: created/skipped/errors; partial errors → escalation + last_case_poll.errors

python -m ecom_ops cases list --status open,escalated
python -m ecom_ops kpis --days 7
bash bin/daily-brief-azom.sh
```

### Jonatan — Messenger (primär)

```text
[ ] /cases — kö med ★-antal
[ ] Visa ett ★-ärende — order/market stämmer (SE/NO/DK)
[ ] Godkänn & skicka en gång — status → replied
[ ] Visa nästa om kö finns (granska fullt svar innan godkännande)
[ ] Deep link “Öppna i dashboard” → /cases/{id}?from=messenger
[ ] En regenerate (valfritt) — skickar inte
```

### Jonatan — dashboard / Telegram (backup)

```text
[ ] /cases?suggest=1 — notera n★
[ ] Öppna ★-case — orderpanel visar status/total
[ ] Godkänn & nästa — landar på nästa open
[ ] Telegram: Visa + Godkänn på säkert rutinärende
[ ] En regenerate — skickar inte
```

### ★-kvalitet (n≥10 när volym tillåter)

False-positive suggest på return/billing/abuse måste vara **0**. Vid FP: skapa ticket och **sänk inte** trösklar.

### Efter soak

```text
[ ] python -m ecom_ops kpis --days 7 → median TTA / n_approved
[ ] Fyll outcome-rad nedan med riktiga tal
[ ] Behåll auto_send_enabled: false
```

### Outcome-logg

| date | host | n poll create | n★ sample | FP suggest | TTA median | notes |
|------|------|---------------|-----------|------------|------------|-------|
| 2026-07-29 | _blocked_on: Oscar prod access_ | — | — | — | — | **Soak ej klar.** Oscar + Jonatan måste köra checklistan och ersätta denna rad. |

### Explicit blocker

- **Blocked since:** 2026-07-29  
- **Unblock:** Kör pre-flight + soak på prod; fyll outcome med riktiga tal.  
- **Inte i soak:** Aktivera `auto_send_enabled` (se FU9 i [`CASES.md`](CASES.md)); sänka suggest-confidence utan fixtures.

## Baseline (support-tid)

För att kunna mäta “50% mindre support-tid” behövs en mänskligt ifylld baseline:

| Fält | Exempel |
|------|---------|
| `start_date` | datum då mätning börjar |
| `hours_per_week_or_proxy` | Jonatans uppmätta supporttimmar/vecka **eller** `median_active_handling_sec` × veckovolym från `python -m ecom_ops kpis` (`median_time_to_approve_sec` inkluderar väntetid i kö och återöppnade trådar) |
| `source` | var siffran kommer ifrån |
| `notes` | blockers, undantagsveckor |

Siffror får **inte** hittas på av agents. Lägg resultatet i ops-anteckningar / Oscar-ägd lagring efter soak — inte som påhittad “klart”-status i repo.

## Mock soft-soak (utvecklare / agent)

```bash
# cwd: repo-root — script sätter AZOM_USE_MOCK=1 och AZOM_NULL_SEND=1
bash bin/mock-soak-azom.sh
# inkluderar cases poll under null-send + cases shadow-report (--actor oscar)
python -m ecom_ops classify-eval
python -m ecom_ops kpis --days 7
# expect: grönt lokalt + eventuellt skuggspår — ersätter INTE A1 live soak
# FU9 förblir unwired; agents får inte markera soak klar
```

### Live soft-soak / shadow (Oscar — inte A1 soak)

Null-send är **default av**. Systemd sätter den **inte**. För live-read skuggspår (fortfarande ingen kundmail):

1. På host `/opt/azom-agent`: öppna `.env`.
2. Sätt `AZOM_USE_MOCK=0` (redan typiskt i prod) och `AZOM_NULL_SEND=1`.
3. Starta om: `sudo systemctl restart azom-cases-poll.timer azom-dashboard.service` (eller motsvarande oneshot + dashboard).
4. Bekräfta: `python -m ecom_ops status` visar `null_send=on`; dashboard visar null-send-banner; `bin/cases-poll.sh` loggar `null_send=on`.
5. Oscar: `python -m ecom_ops --actor oscar cases shadow-report --days 7`.
6. Avsluta soft-soak: sätt `AZOM_NULL_SEND=0` (eller ta bort), restart samma tjänster.

**Detta är inte A1 live soak och inte FU9-wire.** Se [`CASES.md`](CASES.md).

## Incident-runbooks

| Scenario | Runbook |
|----------|---------|
| Woo webhook avstängd | [`runbooks/woo-webhook-disabled.md`](runbooks/woo-webhook-disabled.md) |
| OpenRouter-budget slut | [`runbooks/openrouter-budget-exhausted.md`](runbooks/openrouter-budget-exhausted.md) |
| Modellroute / ChatGPT OAuth | [`runbooks/model-oauth.md`](runbooks/model-oauth.md) |
| Mail-poll fastnar | [`runbooks/mail-poll-stuck.md`](runbooks/mail-poll-stuck.md) |
| Gmail OAuth revoked | [`runbooks/gmail-oauth-revoked.md`](runbooks/gmail-oauth-revoked.md) |
| cases.db korrupt | [`runbooks/cases-db-corrupt.md`](runbooks/cases-db-corrupt.md) |
| Dashboard rate-limit 429 | [`runbooks/dashboard-rate-limited.md`](runbooks/dashboard-rate-limited.md) |

Index: [`runbooks/README.md`](runbooks/README.md).

## Eskalering

| Trigger | Till |
|---------|------|
| abuse / legal / critical | Oscar ticket |
| secrets / OAuth / probe-fel | Oscar UI |
| kod/SSH utanför allowlist | Oscar |
| osäker retur/refund | människa, ingen ★-suggest |

## Relaterat

- Install: [`AUTO_INSTALL.md`](AUTO_INSTALL.md) · [`DEPLOY_UBUNTU24_HETZNER.md`](DEPLOY_UBUNTU24_HETZNER.md)
- Mail: [`MAIL_PROVIDERS.md`](MAIL_PROVIDERS.md)
- Compliance: [`COMPLIANCE.md`](COMPLIANCE.md)
