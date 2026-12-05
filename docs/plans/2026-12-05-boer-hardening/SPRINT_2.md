# Boer-hårdning — sprint 2-backlog (1–2 veckor)

**Syfte:** Ordnade, verifierade tickets (`BH-19`–`BH-27`) för sprint 2 av Boer-hårdningen, byggda på [`PLAN.md`](PLAN.md), Sprint 1-leveransen (`11b9598`, `BH-01`–`BH-18`) och Oscars fyra beslut.
**Målgrupp:** Kodagenter och utvecklare som implementerar; separat launch-agent (operativ systemd-utrullning); Oscar och Jonatan som granskar och beslutar.
**Läs först:** [`PLAN.md`](PLAN.md), [`SPRINT.md`](SPRINT.md), [`../../CURRENT_STATE.md`](../../CURRENT_STATE.md), [`../../../AGENTS.md`](../../../AGENTS.md), [`../../DEVELOPER_GUIDE.md`](../../DEVELOPER_GUIDE.md).

## Utgångsläge efter Sprint 1 (`11b9598`)

- **Levererat och mergat i `main`:** `BH-01`–`BH-18` (guard-tester + ratchet, IMAP-timeout, webhook-worker, escalation POST-body, waitress-krav + gränser + SIGTERM, minimal `/health`, svenska dashboard-felhanterare, krasch-säker backup med `AZOM_BACKUP_OUTBOX` `.tar.gz` + `.sha256` utan `rsync`, `promotion_partial`-blockering + manuell lösning + TTL-omkontroll, atomisk `LocalTransport`/`deploy.py`, `LockTimeout`, fail-closed `auto_send`/flaggor/aktörer, `ecom_ops.clock`, `bin/deploy.sh` + `bin/restore-azom-data.sh` dry-run, klassade fel i cases/dialog/Messenger, PHP skyddsfiler + `__return_true`-check, CI-skärpning).
- **Oscars beslut inför Sprint 2 (låsta):**
  1. **Proxy rate limits** (konservativa, förbereds i Sprint 2, rullas ej ut av kodagent): `/login` 5 req/min per IP, `/webhooks/*` 60 req/min per IP, övriga rutter 120 req/min per IP; svenskt `429`-svar.
  2. **`promotion_partial` auto-rollback:** manuell lösning (`resolve_promotion_partial`) behålls som standard; auto-rollback via `parent_change_id` byggs som egen Sprint 2-ticket (`BH-21`) med obligatorisk staging-först-testgrind innan produktionsanvändning.
  3. **Systemd-härdning:** förbered drop-in-filer (`/etc/systemd/system/azom-*.service.d/hardening.conf`, källkod i repot) samt ett dry-run/verify-utrullningsskript (`systemd-analyze verify`, en tjänst i taget med automatisk återställning) för separat launch-agent. **Ändra inte** repots ordinarie `infrastructure/systemd/*.service`-filer.
  4. **Extern backup:** redan klar i Sprint 1 (`AZOM_BACKUP_OUTBOX`, ingen `rsync`) — stängd, ingen ny ticket.

## Regler för alla tickets

- `git status -sb` först; egen gren per ticket; orelaterade lokala ändringar rörs inte.
- Mock/syntetiskt (`AZOM_USE_MOCK=1`, `--mock`); inga live-anrop, inga live-enables, ingen push/merge/deploy.
- Inga tester försvagas eller hoppas över. `ruff check .` 0 fel; full `pytest` grön (≥ baseline, coverage ≥ 70 %).
- Nya opt-in-flaggor/kill-switchar läggs i `PROTECTED_OVERLAY_KEYS`; ändrat antal filer i `bin/`, rutter eller runbooks ⇒ uppdatera `docs/CURRENT_STATE.md` (och vid behov `docs/SYSTEM_OVERVIEW.md`).
- Ägaryta: **core** = `skills/ecom_ops/` utom `wp_ops/seo/shop_intel/research`; **wp** = dessa + `wordpress-plugin/`; **infra** = `infrastructure/`, `bin/`, `config/`, `docs/`, `.github/`.
- Storlek: S ≤ 0,5 dag, M ≈ 1–2 dagar, L ≥ 3 dagar.

## Ordning och översikt

| Ordning | ID | Titel | Yta | Prio | Storlek | Beroende | Operativ grind |
|---------|----|-------|-----|------|---------|----------|----------------|
| 1 | BH-19 | Proxy rate limits, headers, body-gränser och ProxyFix | infra | P1 | M | — | Oscar (prod-proxy) |
| 2 | BH-20 | Systemd drop-in-härdning + dry-run/verify-utrullning | infra | P1 | M | — | Launch-agent / Oscar |
| 3 | BH-21 | `promotion_partial` auto-rollback via `parent_change_id` | wp | P0 | M–L | — | Staging-grind + Oscar |
| 4 | BH-22 | Disk-full i `/ready` + telemetri `ENOSPC`-degradering | infra/core | P1 | M | — | nej |
| 5 | BH-23 | Docker-härdning (`prod` read-only/caps, `base` mock-first) | infra | P1 | S | — | Oscar (Docker prod) |
| 6 | BH-24 | Delad HTTP-guard (retry, backoff, jitter, `Retry-After`) | core/wp | P1 | M–L | — | nej |
| 7 | BH-25 | `fsync`-migrering i `wp_ops`/research + allowlist-sänkning | wp | P1 | S–M | — | nej |
| 8 | BH-26 | Loop-gränser och skal-skript-härdning (`trap`, säker `.env`) | core/wp/infra | P2 | M | — | nej |
| 9 | BH-27 | Ärlig GC-rapport (`failed:<klass>`) + första `except`-ratchet | core | P2 | S–M | — | nej |

Rekommenderad takt: **Vecka 1** `BH-19`, `BH-20`, `BH-21`, `BH-22`, `BH-23` (parallellt per yta). **Vecka 2** `BH-24`, `BH-25`, `BH-26`, `BH-27` (stretch).

```mermaid
flowchart LR
  BH19[BH-19 Proxy + ProxyFix] --> PROD1[Prod-utrullning: Oscar]
  BH20[BH-20 Systemd drop-ins + script] --> PROD2[Utrullning: Launch-agent]
  BH21[BH-21 Auto-rollback] --> STG[Staging-grind -> Oscar]
  BH22[BH-22 Disk-full + ENOSPC]
  BH23[BH-23 Docker-härdning]
  BH24[BH-24 Delad HTTP-guard]
  BH25[BH-25 fsync + ratchet]
  BH26[BH-26 Loopar + skal-skript]
  BH27[BH-27 GC-rapport + except-ratchet]
```

## Tickets

### BH-19 — Proxy rate limits, säkerhetsheaders, body-gränser och ProxyFix
- **Yta:** infra · **Prio:** P1 · **Storlek:** M
- **Filer (verifierade mot `11b9598`):**
  - `infrastructure/caddy/Caddyfile` (rad 1–16)
  - `infrastructure/nginx/dashboard.azom.no.conf` (rad 1–60)
  - `infrastructure/dashboard/app.py` (rad 220–233 `ProxyFix` via `TRUSTED_PROXY_COUNT`, rad 378/403 `429`-hantering)
  - `infrastructure/dashboard/auth.py` (rad 162–166, 317–322, 442–443, 488–504)
  - `infrastructure/dashboard/core_routes.py` (rad 189 `/metrics`)
  - ny testfil `tests/test_proxy_hardening.py`
- **Gör:**
  1. **nginx:** lägg till `limit_req_zone` (konservativa gränser enligt Oscar): `/login` `5r/m`, `/webhooks/` `60r/m`, `/` `120r/m` per `$binary_remote_addr`, `limit_req_status 429` och svenskt `429`-svar (`error_page 429` med svensk JSON/text); lägg till `proxy_connect_timeout`, `proxy_read_timeout`, `proxy_send_timeout`, `server_tokens off`, säkerhetsheaders (`Strict-Transport-Security`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`). Behåll `client_max_body_size 2m;` och `X-Hub-Signature-256`.
  2. **Caddy:** lägg till `request_body { max_size 2MB }`, upstream-timeouts (`transport http { dial_timeout 5s; response_header_timeout 60s }`), samma säkerhetsheaders, `handle_errors` med svenskt svar vid 429/502/503/504, samt dokumenterad rate-limit-konfig (inbyggd eller tydligt märkt modul/kommentar + matching limits `5/min`, `60/min`, `120/min`) så `caddy validate` håller sig giltig utan okända plugins om standard-Caddy används.
  3. **Flask/ProxyFix & `/metrics`:** verifiera med test att `TRUSTED_PROXY_COUNT=1` gör att `auth.py` begränsar på klient-IP (inte `127.0.0.1` globalt) och att `TRUSTED_PROXY_COUNT=0` ignorerar förfalskad `X-Forwarded-For`; verifiera att `/metrics` kräver Bearer-token även direkt mot `127.0.0.1` (annars lägg till fail-closed-krav i `core_routes.py:189`).
- **Acceptans:**
  - Båda proxy-konfigfilerna innehåller alla tre gränserna (`5/m`, `60/m`, `120/m`), timeouts, body-gräns `2m`/`2MB`, säkerhetsheaders och svenskt `429`-meddelande.
  - Flask-test bevisar klient-IP-isolering bakom `TRUSTED_PROXY_COUNT=1` och spoof-skydd vid `0`.
  - Oautentiserat `GET /metrics` ger `401`/`403` direkt mot Flask-appen.
  - Ingen ändring görs i prod-proxy av kodagenten.
- **Tester:** `tests/test_proxy_hardening.py` (parsar `Caddyfile` + `dashboard.azom.no.conf`, testar `ProxyFix` + login-limiter med två `X-Forwarded-For`-IP, testar `/metrics` utan och med Bearer).

### BH-20 — Systemd drop-in-härdning + dry-run/verify-utrullningsskript
- **Yta:** infra · **Prio:** P1 · **Storlek:** M
- **Filer (verifierade mot `11b9598`):**
  - **Rör INTE** `infrastructure/systemd/azom-*.service` (enligt Oscars beslut #3).
  - Nya drop-in-filer under `infrastructure/systemd/dropins/<unit>.d/hardening.conf` för de 6 tjänsterna (`azom-dashboard.service`, `azom-bot.service`, `azom-backup.service`, `azom-cases-poll.service`, `azom-daily-brief.service`, `azom-retention-purge.service`, `azom-shop-intel.service` — 7 `.service`-enheter totalt).
  - Nytt skript `bin/rollout-systemd-hardening.sh` (LF-radslut, `set -euo pipefail`, `trap`, dry-run som standard, `--execute` krävs).
  - Ny svensk runbook `docs/runbooks/systemd-hardening-rollout.md` (DOC_STYLE-rubriker) + länk i `docs/runbooks/README.md` och `docs/README.md`; uppdatera `bin/`- och runbook-antal i `docs/CURRENT_STATE.md`.
  - Ny testfil `tests/test_systemd_dropins.py`.
- **Gör:**
  1. Skapa drop-ins med säkra gränser anpassade per enhetstyp (långlivade `dashboard`/`bot`: `Restart=always`, `StartLimitIntervalSec=300`, `StartLimitBurst=5`, `TimeoutStartSec=30`, `TimeoutStopSec=30`, `MemoryMax=`, `TasksMax=`, `LimitNOFILE=`; `oneshot`-enheter: `TimeoutStartSec=`, `MemoryMax=`, `TasksMax=`) samt sandboxning (`ProtectKernelTunables=yes`, `ProtectKernelModules=yes`, `ProtectControlGroups=yes`, `RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX`, `RestrictNamespaces=yes`, `LockPersonality=yes`, `SystemCallFilter=@system-service`, `CapabilityBoundingSet=`, `UMask=0077`). Behåll nödvändiga skrivvägar (`AZOM_DATA_DIR`, loggkatalog).
  2. Bygg `bin/rollout-systemd-hardening.sh`: kopierar **en** drop-in i taget till `/etc/systemd/system/<unit>.d/hardening.conf` (konfigurerbar rot för test), kör `systemd-analyze verify`, `systemctl daemon-reload`, startar om/verifierar tjänsten (för dashboard: `/live` + `/ready` inom timeout), och **återställer automatiskt** drop-in-filen + `daemon-reload` + omstart om verifiering eller hälsokoll misslyckas. Avbryter loopen vid första fel med tydligt svenskt felmeddelande.
- **Acceptans:**
  - `git diff infrastructure/systemd/*.service` är helt tom.
  - Drop-in finns för alla 7 `.service`-enheter; varje fil har nödvändiga nycklar och LF-radslut.
  - Dry-run ändrar inga filer; `--execute` med falsk `systemd-analyze`/`systemctl` som misslyckas på tjänst #2 återställer #2 och lämnar #1 intakt.
  - Runbooken anger tydligt att utrullning körs av separat launch-agent / Oscar, aldrig av kodagent.
- **Tester:** `tests/test_systemd_dropins.py` (parsar alla drop-ins, kör `bin/rollout-systemd-hardening.sh` med temp-kataloger och falska binärer via `tests/bash_support.py`).

### BH-21 — `promotion_partial` auto-rollback via `parent_change_id` (staging-först)
- **Yta:** wp · **Prio:** P0 · **Storlek:** M–L
- **Filer (verifierade mot `11b9598`):**
  - `skills/ecom_ops/wp_ops/staging_promotion.py` (rad 118–155, 379–435 `resolve_promotion_partial`, rad 2019/2052/2097 `parent_change_id`)
  - `skills/ecom_ops/wp_ops/rollback_service.py` (rad 466–481)
  - `skills/ecom_ops/wp_ops/change_ledger.py` (rad 343, 384, 421–469)
  - `skills/ecom_ops/runtime_env.py` (ny opt-in-flagga i `PROTECTED_OVERLAY_KEYS`, t.ex. `AZOM_WP_PROMOTION_AUTO_ROLLBACK=0`)
  - ny testfil `tests/wp/test_wp_promotion_auto_rollback.py`
- **Gör:**
  1. Lägg till ny fail-closed env-gate `AZOM_WP_PROMOTION_AUTO_ROLLBACK` (default `0`, i `PROTECTED_OVERLAY_KEYS`; uppdatera `PROTECTED_OVERLAY_KEYS`-antal i `docs/CURRENT_STATE.md`). När `0` gäller Sprint 1-beteendet exakt (blockera + manuell `resolve_promotion_partial`).
  2. När opt-in är på **och** ett partiellt fel uppstår efter minst en skriven ändring: kör kompensation i omvänd ordning över persisterade `change_ids` (länkade med `parent_change_id` i `change_ledger.py`) via `RollbackService`.
  3. **Staging-först-grind:** auto-rollback på en produktionssajt vägras (fail-closed) om inte samma kompensationsflöde har verifierats på staging-paret eller explicit är godkänt i gate; misslyckas någon kompensationsåtgärd förblir planen i `promotion_partial` (`state="rollback_failed"`) med alla `change_ids` + `rollback_change_ids` + felklass loggade och svenskt meddelande till Oscar.
  4. Agent-aktör kan fortsatt aldrig anropa varken manuell `resolve_promotion_partial` eller initiera promotion.
- **Acceptans:**
  - Default (`AZOM_WP_PROMOTION_AUTO_ROLLBACK` unset/`0`): oförändrat Sprint 1-beteende (ingen auto-rollback).
  - Med opt-in på staging (`mock-staging`): misslyckat steg 2/3 triggar omvänd kompensation via `parent_change_id`, loggar rollback-poster i `change_ledger`, och markerar `promotion_partial` som `rolled_back` (med spårbarhet).
  - Om kompensationen själv misslyckas: planen förblir blockerad (`rollback_failed`), ny promote vägras, och svenskt operatörsmeddelande pekar på Oscar.
  - Alla befintliga tester i `tests/wp/test_wp_staging_promotion.py` och `tests/wp/test_wp_promotion_partial.py` förblir orörda och gröna.
- **Tester:** `tests/wp/test_wp_promotion_auto_rollback.py` (default off, staging success-rollback, dubbel-fel `rollback_failed`, prod utan staging-bevis vägras, RBAC-matris).

### BH-22 — Disk-full-hantering i `/ready` och telemetri `ENOSPC`
- **Yta:** infra/core · **Prio:** P1 · **Storlek:** M
- **Filer (verifierade mot `11b9598`):**
  - `infrastructure/dashboard/health_routes.py` (rad 69–120 `/ready`)
  - `skills/ecom_ops/telemetry.py` (rad 83–118 `record`)
  - `.gitignore` (kontrollera att runtime `infrastructure/dashboard/.azom-data/` inte kan spåras)
  - ny testfil `tests/test_disk_full_resilience.py`
- **Gör:**
  1. Lägg till `shutil.disk_usage` i `/ready` mot `AZOM_DATA_DIR` (konfigurerbar minsta fria gräns via env, t.ex. `AZOM_MIN_FREE_DISK_MB`, default `200`). Under gräns ⇒ `503` JSON `{ok: false, error_class: "unavailable", reason: "disk"}` med svenskt meddelande (inga absoluta diskdetaljer till anonyma om känsligt).
  2. Fånga `OSError` (`errno.ENOSPC` m.fl.) i `telemetry.py:record()` så en full disk aldrig kraschar ett kund- eller dashboardanrop; logga strukturerad varning med `error_class="unavailable"` (utan tokens/kroppar) och räkna tappade telemetriposter så degraderingen är ärlig och synlig.
  3. Verifiera att `infrastructure/dashboard/.azom-data/` är ignorerat i `.gitignore`.
- **Acceptans:**
  - Monkeypatchad `shutil.disk_usage` under gräns ⇒ `/ready` returnerar `503` med `error_class: "unavailable"` och `reason: "disk"`.
  - Telemetriskrivning som kastar `OSError(errno.ENOSPC, ...)` kraschar inte anroparen, loggar varning utan läcka och ökar dropped-räknare.
- **Tester:** `tests/test_disk_full_resilience.py`.

### BH-23 — Docker-härdning
- **Yta:** infra · **Prio:** P1 · **Storlek:** S
- **Filer (verifierade mot `11b9598`):**
  - `infrastructure/docker-compose.prod.yml` (rad 1–76)
  - `infrastructure/docker-compose.yml` (rad 1–44 — verifierat `AZOM_USE_MOCK:-1`, behåll mock-first!)
  - ny testfil `tests/test_docker_compose_hardening.py`
- **Gör:**
  1. I `docker-compose.prod.yml`: lägg till `read_only: true`, `tmpfs: [/tmp:size=64m,noexec,nosuid]`, `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `pids_limit: 128` på både dashboard och bot; lägg till healthcheck på bot-tjänsten; granska minnesgräns (t.ex. `512M` i stället för `256M` om 32 trådar kan köras, eller klamra trådar i prod-env) och verifiera att `config:ro` + overlay enligt `docs/DOCKER_CONFIG_OVERLAY.md` inte kräver skrivbar `/app/config`; dokumentera digest-pinning (`AZOM_IMAGE_DIGEST` eller kommentar/exempel).
  2. Lämna `docker-compose.yml` med `AZOM_USE_MOCK: ${AZOM_USE_MOCK:-1}`.
- **Acceptans:**
  - YAML-test verifierar alla säkerhetsdirektiv på samtliga tjänster i `docker-compose.prod.yml`, healthcheck med `timeout=` och `/live`, samt att `docker-compose.yml` har default mock (`1`).
- **Tester:** `tests/test_docker_compose_hardening.py`.

### BH-24 — Delad HTTP-guard med retry, backoff, jitter och budget
- **Yta:** core/wp · **Prio:** P1 · **Storlek:** M–L
- **Filer (verifierade mot `11b9598`):**
  - ny modul `skills/ecom_ops/integrations/http_retry.py` (eller utökning av befintlig guard — kontrollera först om `integrations/wp/http_guard.py` kan återanvändas utan cirkelimport)
  - anropare: `skills/ecom_ops/model_router/openrouter.py`, `skills/ecom_ops/model_router/xai_api_key.py`, `skills/ecom_ops/model_router/catalog.py`, `skills/ecom_ops/integrations/ga4.py`, `skills/ecom_ops/integrations/google_ads.py`, `skills/ecom_ops/bot/messenger_adapter.py`, `skills/ecom_ops/integrations/wp/bridge_client.py` (endast idempotenta `GET`/health)
  - ny testfil `tests/test_http_retry_guard.py`
- **Gör:**
  1. Implementera en delad hjälpare: max 3 försök, total tidsbudget (deadline), exponentiell backoff + begränsad jitter (injicerbar `sleep`/`clock`/`rng`), respekterar `Retry-After` (klampad inom deadline).
  2. Retry **endast** på idempotenta anrop (`GET`/uttryckligen idempotent slot) vid `429`/`5xx`/anslutnings- eller timeoutfel. **Aldrig** retry på `401`/`403`/övrig `4xx`, aldrig på mail-send `POST`, aldrig på muterande WP-POST utan idempotensnyckel.
  3. Följ `docs/MODEL_ROUTER.md`: välj aldrig ny provider inne i hjälparen; retry sker bara inom aktuell rutt-slot för transienta fel, och misslyckad rutt rapporteras fortfarande som misslyckad.
- **Acceptans:**
  - Fake-klocka-test bevisar försök ≤ 3, växande fördröjningar, begränsad jitter, `Retry-After` respekteras, `401`/`403` retrias aldrig, total deadline bryter loopen.
  - WP-bridge `GET` retriar `503 -> 503 -> 200`, `403` retrias ej, muterande `POST` retrias ej.
  - Inga tokens eller provider-kroppar i loggar (canary-test).
- **Tester:** `tests/test_http_retry_guard.py` + WP-bridge-test i `tests/wp/`.

### BH-25 — `fsync`-migrering i `wp_ops`/research och ratchet-sänkning
- **Yta:** wp · **Prio:** P1 · **Storlek:** S–M
- **Filer (verifierade mot `11b9598`):**
  - `skills/ecom_ops/wp_ops/store.py` (rad 18–45 `atomic_write_text`)
  - `skills/ecom_ops/research/store.py` (rad 146–160 `_atomic_write_text`)
  - icke-atomiska state-skrivningar: `skills/ecom_ops/wp_ops/review/checks.py`, `skills/ecom_ops/wp_ops/review/workspace_io.py`, `skills/ecom_ops/wp_ops/review/workspace_ops.py`, `skills/ecom_ops/wp_ops/review/preview_coordinator.py`
  - `tests/boer_allowlist.json` (regenereras via `py -3.11 tests/test_boer_guards.py` efter ändring)
- **Gör:**
  1. Lägg till `fh.flush()` + `os.fsync(fh.fileno())` före `os.replace` i `wp_ops/store.py:atomic_write_text` och `research/store.py:_atomic_write_text` (behåll modulnivå-anrop på `os.replace` så befintliga monkeypatch-tester fortsätter fungera).
  2. Migrera state-JSON-skrivningarna i de fyra review-filerna till `atomic_write_text`.
  3. Kör `py -3.11 tests/test_boer_guards.py` så `state_write`-antalet i `tests/boer_allowlist.json` krymper.
- **Acceptans:**
  - Test med patchad `os.fsync` visar att `fsync` anropas före `os.replace`.
  - Test med krasch under skrivning lämnar föregående fil intakt.
  - `tests/test_boer_guards.py` grön med lägre `state_write`-total.
- **Tester:** nya tester i `tests/wp/test_atomic_state_writes.py` + `tests/test_boer_guards.py`.

### BH-26 — Loop-gränser och skal-skript-härdning
- **Yta:** core/wp/infra · **Prio:** P2 · **Storlek:** M
- **Filer (verifierade mot `11b9598`):**
  - Loopar: `skills/ecom_ops/wp_ops/tools/loops.py`, `skills/ecom_ops/bot/chat_agent.py`, `skills/ecom_ops/cases/store.py`, `skills/ecom_ops/integrations/wp/cdp_browser.py`, `skills/ecom_ops/launcher.py`, `skills/ecom_ops/bot/job_store.py`
  - Skript: `bin/start-dashboard.sh` (ta bort runtime `pip install`), `bin/dashboard.sh`, `bin/dedicated-bot.sh`, `bin/cases-poll.sh` (byt `source .env` mot säker parser som `load_dotenv_defaults` i `bin/healthcheck.sh`), samt `trap 'echo "ERROR line $LINENO" >&2' ERR` i de längre `bin/*.sh`-skripten.
- **Gör:**
  1. Verifiera och säkra hårda iterations-/tidsgränser i samtliga `while True`-loopar ovan (särskilt att `continue`-vägar som `steer` i `loops.py` alltid räknas mot budgeten och avslutar med tydlig misslyckad status).
  2. Ta bort o-pinnad runtime `pip install` ur `bin/start-dashboard.sh` (misslyckas i stället tydligt på svenska om venv/flask saknas).
  3. Ersätt `source .env` med säker nyckel=värde-laddning (ingen kodexekvering ur `.env`) och lägg till `ERR`-trap med temp-städning i långa `bin/*.sh`.
- **Acceptans:**
  - Stub som alltid returnerar steer/ogiltigt anrop i `loops.py` terminerar inom budget och rapporterar felstatus.
  - `bin/start-dashboard.sh` anropar aldrig `pip install`.
  - Skript-test med skadlig rad i dummy-`.env` (t.ex. `$(touch pwned)`) exekverar inget kommando; `bash -n` passerar på alla `bin/*.sh`.
- **Tester:** nya tester i `tests/test_loop_bounds.py` och `tests/test_shell_scripts_hardening.py`.

### BH-27 (stretch) — Ärlig GC-rapport och första `except`-ratchet
- **Yta:** core · **Prio:** P2 · **Storlek:** S–M
- **Filer (verifierade mot `11b9598`):**
  - `skills/ecom_ops/ops_gc.py`
  - urval av breda `except Exception` i `skills/ecom_ops/bot/` (högst risk först)
  - `tests/boer_allowlist.json`
- **Gör:**
  1. Rapportera misslyckade GC-steg som `failed:<error_class>` i `ops_gc.py`-rapporten i stället för tyst `pass`.
  2. Städa minst 10 breda `except Exception` i `bot/` till klassade svenska svar utan `str(exc)` och sänk `except_swallow`-ratcheten.
- **Acceptans:**
  - Tvingat `OSError` i ett GC-steg syns som `failed:unavailable` i GC-rapporten.
  - Snapshot-test bekräftar svenska felmeddelanden utan rå exception-text.
- **Tester:** tillägg i `tests/test_ops_gc.py` (eller ny `tests/test_ops_gc_honest_report.py`) + `tests/test_boer_guards.py`.

## Sprint 2 — Definition of Done

1. Varje genomförd ticket (`BH-19`–`BH-26`, ev. `BH-27`) ligger i egen commit/gren, verifierad av oberoende verifierare.
2. `ruff check .` 0 fel; full `pytest` grön utan nya skips och utan försvagade tester; coverage ≥ 70 %.
3. `tests/boer_allowlist.json` har lika lågt eller lägre totalantal än före Sprint 2 (aldrig tillväxt).
4. `infrastructure/systemd/*.service` är helt orörda; `docker-compose.yml` är fortsatt mock-first; ingen live-enable, inget FU9-wiring, ingen push/deploy gjord av kodagent.
5. `docs/CURRENT_STATE.md` (och `docs/SYSTEM_OVERVIEW.md` om `bin/`/runbooks/`PROTECTED_OVERLAY_KEYS` ändras) stämmer mot koden; ny runbook följer `docs/DOC_STYLE.md`.

## Vad som lämnas till drift / människa efter Sprint 2

| Moment | Ticket | Utförare | Krav före prod |
|--------|--------|----------|----------------|
| Lägga in nya Caddy/nginx-regler och `TRUSTED_PROXY_COUNT=1` i prod | BH-19 | Oscar | Granskad diff + testad 429 på staging/lokalt |
| Köra `bin/rollout-systemd-hardening.sh --execute` en tjänst i taget | BH-20 | Separat launch-agent / Oscar | Dry-run grön + färsk `backup-azom-data.sh` |
| Ev. aktivering av `AZOM_WP_PROMOTION_AUTO_ROLLBACK=1` i prod | BH-21 | Oscar | Verifierad staging-körning först |
| Utrullning av härdad `docker-compose.prod.yml` | BH-23 | Oscar | Verifierad `config:ro` + overlay i prod-lik miljö |
| Resterande `except Exception`-sanering (fas 3) | efter Sprint 2 | Kodagent i Sprint 3 | Fortsatt ratchet i `boer_allowlist.json` |
