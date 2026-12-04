# Docker — config vs data overlays

**Purpose:** Förklara skillnaden mellan read-only config och skrivbar data i Docker/prod.  
**Audience:** Ops / developers som kör compose.  
**Read this first:** [`AUTO_INSTALL.md`](AUTO_INSTALL.md), [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md), [`CURRENT_STATE.md`](CURRENT_STATE.md).

**I korthet:** Imagen `azom-agent:3.0` kör samma agent. Konfigurationen är skrivskyddad. Hemligheter, ärendedatabas och OAuth ligger i `/app/.azom-data`, inte i systemd-sökvägen `/var/lib/azom`.

## Ordlista

| Term | Betydelse |
|------|-----------|
| **Config (ro)** | YAML under `AZOM_CONFIG_DIR` — mountas `:ro` i prod compose. |
| **Data (rw)** | `AZOM_DATA_DIR` — secrets, DB, OAuth, telemetry, poll-marker. |
| **Systemd vs Docker** | Systemd använder `/var/lib/azom`; Docker compose använder `/app/.azom-data`. |

Azom skiljer **read-only config** (YAML i image/host-mount) från **skrivbar runtime-data**.

## Volume-layout

| Path | Compose | Syfte |
|------|---------|--------|
| `/app/config` | `:ro` i prod & dev | `sites.yaml`, `rbac.yaml`, `mailboxes.yaml`, `cases_ai.yaml`, … |
| `/app/.azom-data` | **read-write** | `secrets.env`, `runtime.env`, `cases.db`, Gmail/marketing OAuth, `model_oauth/` (ChatGPT refresh), telemetry, poll-marker |
| `/app/logs` | rw (prod) | Valfri logg-mount |

**Dev:** `infrastructure/docker-compose.yml` mountar data **utan** `:ro` så secrets/settings/cases.db kan skrivas.

`model_oauth/` ligger redan i data-volymen (`/app/.azom-data` eller systemd `/var/lib/azom`). Ingen ny volume krävs. `bin/backup-azom-data.sh` exkluderar `model_oauth` och `ssh-keys`. Grok Build-binären ingår inte i imagen. Sätt `XAI_GROK_BIN` bara om binären finns på hosten, och aktivera inte routen i compose förrän den är installerad.

**Image-tag (prod):** `azom-agent:3.0` i `infrastructure/docker-compose.prod.yml` (`2.0` kvar för rollback).

## Overlay-prioritet

1. Process environment / `.env` / systemd (wins for posture keys)
2. `AZOM_DATA_DIR/runtime.env` + `secrets.env` — allowlisted integration secrets only

Laddas via `ecom_ops.runtime_env.bootstrap_runtime()` (CLI, poll, bot, dashboard).  
**Aldrig** från overlay (`PROTECTED_OVERLAY_KEYS`, 41 nycklar): `AZOM_USE_MOCK`, `AZOM_NULL_SEND`, allowlists, actor maps, kill-switches, `DASHBOARD_SECRET_KEY`, samt live-egress/staging-flaggor (`AZOM_WEB_SEARCH_ENABLED`, `AZOM_SHOP_INTEL_LIVE_ENABLED`, `AZOM_WP_STAGING_DEPLOY_ENABLED`, m.fl.) ignoreras i `runtime.env`/`secrets.env` och måste komma från `.env` eller processmiljön.

## Settings UI vs Docker

- **Secrets** → alltid `AZOM_DATA_DIR/secrets.env` (fungerar med `config:ro`).
- **Non-secret YAML** → skrivs under `AZOM_CONFIG_DIR`. Med `:ro`-mount: redigera YAML på host eller gör bind writable på single-tenant VPS.

## Frontend-assets (self-hosted)

Dashboard-templates använder lokalt bundlade/self-hostade assets under `infrastructure/dashboard/static/` (Tailwind CSS v4, `@alpinejs/csp` `js/alpine-csp.min.js` och self-hostade WOFF2-typsnitt via `infrastructure/dashboard/frontend/sync-assets.mjs`) — inga externa CDN-anrop krävs vid runtime.

## Health / smoke

```bash
# cwd: host med compose up
# expect: readiness speglar last cases-poll age
curl -s http://127.0.0.1:8080/health | jq .readiness

# Opt-in smoke (mock-safe i CI; live när AZOM_USE_MOCK=0)
AZOM_LIVE_SMOKE=1 python -m ecom_ops --mock smoke
AZOM_LIVE_SMOKE=1 AZOM_USE_MOCK=0 python -m ecom_ops smoke --live
# Do not: kör --live mot prod utan Oscars OK
```

## Relaterat

- Install: [`AUTO_INSTALL.md`](AUTO_INSTALL.md)
- Deploy: [`DEPLOY_UBUNTU24_HETZNER.md`](DEPLOY_UBUNTU24_HETZNER.md)
