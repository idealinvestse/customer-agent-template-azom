# AzomOps Driftmanualer (Runbooks)

**Syfte:** Samlad ingång till alla 18 operativa drift- och incidentmanualer (symptom → diagnos → åtgärd → verifiering) för AzomOps-Agent v3.0.0.  
**Målgrupp:** Oscar (`full_admin`, drift/eskalering), Jonatan (`viewer`, begränsade granskningssteg) och kod-/driftagenter.  
**Läs först:** [`PILOT_OPS.md`](../PILOT_OPS.md), [`CURRENT_STATE.md`](../CURRENT_STATE.md) och [`DOC_STYLE.md`](../DOC_STYLE.md).

**I korthet:** När mejl, ärendedatabas, OAuth, modellbudget, webhook, dashboard, gateway eller WordPress-drift stannar finns den auktoritativa återställningsvägen här. Varje runbook följer formen: **trigger/symptom → diagnos → åtgärd → verifiering**, med tydlig skillnad mellan systemd-sökvägar (`/opt/azom-agent`, `/var/lib/azom`, `/var/log/azom`) och Docker-sökvägar (`/app/.azom-data`).

## Ordlista

| Term | Betydelse |
|------|-----------|
| **`AZOM_DATA_DIR`** | Datakatalog för tillstånd och SQLite-databaser: `/var/lib/azom` under systemd (Ubuntu/Hetzner) eller `/app/.azom-data` under Docker Compose. |
| **Fail-closed** | Säkerhetsprincip där en funktion vägrar exekvera om en live-flagga, hemlighet, allowlist eller godkänd hash saknas. |
| **HITL (Human-in-the-Loop)** | Krav på uttryckligt mänskligt godkännande innan kundmejl skickas, annonser ändras eller WordPress skrivs i produktion. |
| **Nödstopp (Kill-switch)** | Skyddad processmiljövariabel (t.ex. `AZOM_AUTO_SEND_KILL`, `AZOM_WP_DEPLOY_KILL`, `AZOM_WP_PLUGIN_MUTATE_KILL`) som omedelbart spärrar skrivande åtgärder. |
| **`/ops/runtime`** | Oscars driftyta i webbpanelen (visar poller-lease, köer, kretsbrytare, OAuth-TTL, diskutrymme och GC via `POST /ops/runtime/gc`). |

## Snabbtriage före åtgärd

Kör först för att få en samlad lägesbild (read-only):

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: AZOM_USE_MOCK=0 (prod) eller AZOM_USE_MOCK=1 (mock)
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops ops status
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops systemcheck --mode auto
# expect: JSON/sammanfattning med poller-status, köer, kretsbrytare, OAuth-TTL och diskutrymme
```

I webbpanelen (Oscar): öppna **`/ops/runtime`** (även tillgänglig som `/oscar/runtime`) och kör vid behov **`POST /ops/runtime/gc`** (torrkörning först) eller motsvarande CLI `python -m ecom_ops ops gc --dry-run`.

---

## Alla 18 operativa runbooks per incidentdomän

### 1. Mail & Ärenden

| Runbook | Snabbtrigger (symptom) | Allvarlighetsgrad | Ägare |
|---------|------------------------|-------------------|-------|
| [mail-poll-stuck.md](mail-poll-stuck.md) | Inga nya ärenden skapas, `IngestResult.errors > 0`, mail-probe röd | **P2 Hög** | Oscar / ops |
| [gmail-oauth-revoked.md](gmail-oauth-revoked.md) | `invalid_grant`, `Token has been expired or revoked`, Gmail-probe `missing` | **P2 Hög** | Oscar + Jonatan (consent) |
| [cases-db-corrupt.md](cases-db-corrupt.md) | `database disk image is malformed`, `disk I/O error`, `/cases` ger HTTP 500 | **P1 Kritisk** | Oscar / ops |
| [woo-webhook-disabled.md](woo-webhook-disabled.md) | Inga Woo-events når `/webhooks/woo`, status `Disabled` i Woo, `signature mismatch` | **P2 Hög** | Oscar / ops |

### 2. Dashboard, Gateway & Säkerhet

| Runbook | Snabbtrigger (symptom) | Allvarlighetsgrad | Ägare |
|---------|------------------------|-------------------|-------|
| [dashboard-rate-limited.md](dashboard-rate-limited.md) | HTTP 429 `"Too many failed login attempts"` vid inloggning i webbpanelen | **P3 Normal** | Oscar / ops |
| [gateway-recovery.md](gateway-recovery.md) | OpenClaw Gateway svarar inte på `127.0.0.1:18789`, portkonflikt, config-/plugin-/SQLite-lås | **P2 Hög** | Oscar |
| [secret-leak-response.md](secret-leak-response.md) | Token, API-nyckel eller OAuth-kod har synts i logg, chat, git, telemetry eller export | **P1 Kritisk** | Oscar (meddela Jonatan vid kunddata) |

### 3. Modeller, OAuth & OpenClaw

| Runbook | Snabbtrigger (symptom) | Allvarlighetsgrad | Ägare |
|---------|------------------------|-------------------|-------|
| [model-oauth.md](model-oauth.md) | `needs_reauth`, `invalid_grant`, `OPEN_AUTH`-kretsbrytare öppen, SIWC/Grok Build/xAI-fel | **P2 Hög** | Oscar |
| [openrouter-budget-exhausted.md](openrouter-budget-exhausted.md) | `llm_budget_skip` i telemetry, OpenRouter-cap ($100) nådd, utkast faller tillbaka till mall | **P3 Normal** | Oscar / ops |
| [openclaw-upgrade.md](openclaw-upgrade.md) | Planerad backup, uppgradering, `doctor --lint` och rollback av lokal OpenClaw-klient | **P3 Planerad** | Oscar / klientägare |

### 4. WordPress, Bridge, Staging & Plugins

| Runbook | Snabbtrigger (symptom) | Allvarlighetsgrad | Ägare |
|---------|------------------------|-------------------|-------|
| [wp-ops-read-pilot.md](wp-ops-read-pilot.md) | Checklista för framtida read-only WP-pilot (`wp_sites.mock.yaml`, sandbox & `check_run`) | **P3 Planerad** | Oscar (Jonatan läser) |
| [wp-ops-backup.md](wp-ops-backup.md) | Skapa lokalt mock-manifest (`wp backup`) eller registrera staging-drill (`wp restore-drill`) | **P3 Normal** | Oscar / operator |
| [wp-ops-files.md](wp-ops-files.md) | Typad redigering (`file-propose` / `file-apply`) eller read-only `*-wp-reader` SFTP-inställningar | **P2 Hög** | Oscar (prod) / operator (staging) |
| [wp-ops-bridge-and-deploy.md](wp-ops-bridge-and-deploy.md) | Installera/uppgradera `azom-ops-bridge` v2.2.0, `*-wp-deployer` SFTP, Change Vault & `AZOM_WP_DEPLOY_KILL` | **P1–P2** | Oscar |
| [wp-ops-plugin-lifecycle.md](wp-ops-plugin-lifecycle.md) | Pluginuppdateringar (`plu-*`), autouppdatering (`pau-*`), WSOD-karantän/återställning (`plr-*`) & MU-plugins | **P1 Kritisk** (vid WSOD) | Oscar |
| [wp-ops-staging-mirror.md](wp-ops-staging-mirror.md) | Provisionera/synka `staging.azom.no` (`bin/wp-staging-sync.sh`) och köra 4-stegs promotion till prod | **P2–P3** | Oscar (Jonatan godkänner staging) |

### 5. Drift & Deploy

| Runbook | Snabbtrigger (symptom) | Allvarlighetsgrad | Ägare |
|---------|------------------------|-------------------|-------|
| [ubuntu26-hetzner-deploy.md](ubuntu26-hetzner-deploy.md) | Nyinstallation/verifiering på Ubuntu 26.04 + Hetzner + Caddy HTTPS (`bin/install-ubuntu26.sh`, 12 systemd-enheter) | **P2–P3** | Oscar / ops |
| [deploy-rollback.md](deploy-rollback.md) | Släpp ny release (`bin/deploy.sh`, dry-run först), automatisk/manuell rollback och restore av Azom-data (`bin/restore-azom-data.sh`) | **P2 Hög** | Oscar |

---

## Gör / Gör inte

**Gör:**
- Verifiera alltid `AZOM_USE_MOCK=0` vs `AZOM_USE_MOCK=1` och aktuell arbetskatalog (`cwd`) innan du kör kommandon.
- Håll isär systemd-sökvägar (`/opt/azom-agent`, `/var/lib/azom`, `/var/log/azom`) och Docker-sökvägar (`/app/.azom-data`, se [`DOCKER_CONFIG_OVERLAY.md`](../DOCKER_CONFIG_OVERLAY.md)).
- Dokumentera vilken runbook som användes och vilken verifiering som gick grönt.

**Gör inte:**
- Markera aldrig live-soak, FU9 auto-send, NO/DK-brevlådor eller produktionsprovisionering av `staging.azom.no` som klart från en runbook — det ägs av Oscar + Jonatan via [`PILOT_OPS.md`](../PILOT_OPS.md) och [`CASES.md`](../CASES.md).
- Klistra aldrig in tokens, lösenord, OAuth-koder eller `.env`-rader i loggar, ärenden eller runbooks.
- Aktivera aldrig `AZOM_NULL_SEND=1` som standard i systemd-enheter (`/etc/systemd/system/azom-*.service`).
