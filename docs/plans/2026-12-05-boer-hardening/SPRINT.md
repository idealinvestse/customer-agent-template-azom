# Boer-hårdning — sprint-backlog (1–2 veckor)

**Syfte:** Konkreta, ordnade tickets för första hårdningssprinten, härledda från [`PLAN.md`](PLAN.md) (fas 0 + fas 1 + utvalda fas 2-delar).
**Målgrupp:** Kodagenter och utvecklare som implementerar; Oscar/Jonatan som granskar och beslutar.
**Läs först:** [`PLAN.md`](PLAN.md), [`../../CURRENT_STATE.md`](../../CURRENT_STATE.md), [`../../../AGENTS.md`](../../../AGENTS.md), [`../../DEVELOPER_GUIDE.md`](../../DEVELOPER_GUIDE.md).

## Regler för alla tickets

- `git status -sb` först; egen gren per ticket; orelaterade lokala ändringar rörs inte.
- Mock/syntetiskt (`AZOM_USE_MOCK=1`, `--mock`); inga live-anrop, ingen push/merge/deploy.
- Inga tester försvagas eller hoppas över. Baseline: `ruff check .` 0 fel, `pytest` 2441 passed / 2 skipped.
- Fil- och radreferenser kommer från granskningen — verifiera först. Ändras tool-/route-/nyckelantal ⇒ uppdatera `docs/CURRENT_STATE.md`.
- Ägaryta: **core** = `skills/ecom_ops/` utom `wp_ops/seo/shop_intel/research`; **wp** = dessa + `wordpress-plugin/`; **infra** = `infrastructure/`, `bin/`, `config/`, `docs/`, `.github/`.
- Storlek: S ≤ 0,5 dag, M ≈ 1–2 dagar, L ≥ 3 dagar.

## Ordning och översikt

| Ordning | ID | Titel | Yta | Prio | Storlek | Beroende | Människa? |
|---------|----|-------|-----|------|---------|----------|-----------|
| 1 | BH-01 | Guard-tester med ratchet | core | P1 (fas 0) | M | — | nej |
| 2 | BH-02 | IMAP-timeout | core | P1 | S | BH-01 | nej |
| 3 | BH-03 | Webhook-worker tål handlerfel | core | P1 | S | — | nej |
| 4 | BH-04 | Escalation: token i POST-body | core | P2 | S | — | nej |
| 5 | BH-05 | Dashboard: live kräver waitress | infra | P0 | S | — | nej |
| 6 | BH-06 | `/health` minimal + robust readiness | infra | P1 | S | — | nej |
| 7 | BH-07 | Svenska dashboard-felhanterare + korrelations-id | infra | P1 | S | — | nej |
| 8 | BH-08 | Waitress-gränser + SIGTERM | infra | P0 | S–M | BH-05 | nej |
| 9 | BH-09 | Backup: krasch-säker + rsync-flaggor | infra | P0 | M | — | **Oscar (rsync)** |
| 10 | BH-10 | Promotion: `promotion_partial` + TTL-omkontroll | wp | P0 | M | — | **Oscar (rollback)** |
| 11 | BH-11 | Atomisk filskrivning i LocalTransport/deploy | wp | P0 | S | — | nej |
| 12 | BH-12 | Lås med timeout + `LockTimeout` | wp | P1 | S | — | nej |
| 13 | BH-13 | `auto_send`/flaggor/aktörer fail-closed + fsync | core | P2 | S–M | — | nej |
| 14 | BH-14 | Klockseam `ecom_ops.clock` | wp | P1 | M | BH-01 | nej |
| 15 | BH-15 | `bin/deploy.sh` + `restore-azom-data.sh` (dry-run) | infra | P0 | M | BH-09 | **Oscar** |
| 16 | BH-16 | Klassade fel: cases/dialog/Messenger | core | P1 | S–M | — | nej |
| 17 | BH-17 | PHP: skyddsfiler fail-closed + `__return_true`-check | wp | P1 | S | — | nej |
| 18 | BH-18 | CI-skärpning | infra | P1 | M | — | nej |

Rekommenderad takt: **Vecka 1** BH-01…BH-12 (parallellt per yta). **Vecka 2** BH-13…BH-18; BH-15 endast om Oscar beslutat.

```mermaid
flowchart LR
  BH01 --> BH02
  BH01 --> BH14
  BH05 --> BH08
  BH09 --> BH15
```

## Tickets

### BH-01 — Guard-tester med ratchet
- **Yta:** core · **Prio:** P1 · **Storlek:** M
- **Filer:** ny `tests/test_boer_guards.py`; ev. `tests/boer_allowlist.json`.
- **Gör:** AST/grep-tester över `skills/` och `infrastructure/`: (a) nätverksanrop (`requests.*`, `urlopen`, `IMAP4*`, `SMTP*`, `POP3*`, `subprocess.run`) utan `timeout=`; (b) `except Exception:` följt av `pass`/`continue`; (c) bar `datetime.now(`/`time.time()` i `wp_ops|seo|shop_intel|research`; (d) `.write_text(`/`open(…,"w")` på state-sökvägar. Befintliga träffar läggs i allowlist (antal får bara minska).
- **Acceptans:** testet är grönt med nuvarande kod + allowlist; ett nytt syntetiskt brott (i testets egen fixtur) fäller testet; allowlist-storlek asserteras `<=` fryst tal.
- **Tester:** själva guard-testet + negativ fixtur.
- **Obs:** inga produktionsfiler ändras; inga tester försvagas.

### BH-02 — IMAP-timeout
- **Yta:** core · **Prio:** P1 · **Storlek:** S
- **Filer:** `skills/ecom_ops/integrations/mail_providers/smtp_imap.py:185,187`; test i `tests/` för mail providers.
- **Acceptans:** `IMAP4_SSL`/`IMAP4` får `timeout=` (samma 30 s-källa som SMTP, konfigurerbar); timeout klassas `unavailable` med svenskt meddelande; inga kundmail skickas (fetch-väg).
- **Tester:** patcha imaplib-ctor ⇒ `timeout` skickas; simulerad `TimeoutError` ⇒ klass `unavailable`; BH-01 allowlist krymper.

### BH-03 — Webhook-worker tål handlerfel
- **Yta:** core · **Prio:** P1 · **Storlek:** S
- **Filer:** `skills/ecom_ops/integrations/webhooks.py:134-149`.
- **Acceptans:** handler-exception loggas (endast `type(exc).__name__` + räknare), tråden lever; full kö ⇒ `put_nowait` avvisar ärligt (loggat, räknat), ingen tyst förlust.
- **Tester:** handler som kastar en gång, andra händelsen behandlas; full kö (`maxsize` liten) ⇒ avvisning; canary-secret i exception-text saknas i `caplog`.

### BH-04 — Escalation: token i POST-body
- **Yta:** core · **Prio:** P2 · **Storlek:** S
- **Filer:** `skills/ecom_ops/escalation.py:116` (mönster: `budget.py:115-119`).
- **Acceptans:** Telegram-token aldrig i URL-query; normal `import urllib.parse`; vid fel loggas endast klass.
- **Tester:** mockad transport inspekterar URL (ingen token) + body; canary-token saknas i loggar vid fel.

### BH-05 — Dashboard: live kräver waitress
- **Yta:** infra · **Prio:** P0 · **Storlek:** S
- **Filer:** `infrastructure/dashboard/app.py:430-435`; test i dashboardtester.
- **Acceptans:** `AZOM_USE_MOCK=0` + saknad waitress ⇒ felmeddelande (svenska) och `SystemExit(1)`; mock tillåter fallback.
- **Tester:** monkeypatch ImportError ⇒ `SystemExit` i live, fallback i mock.

### BH-06 — `/health` minimal + robust readiness
- **Yta:** infra · **Prio:** P1 · **Storlek:** S
- **Filer:** `infrastructure/dashboard/health_routes.py:18-19,35-60`; `infrastructure/docker-compose*.yml` (healthcheck → `/live`, `timeout=3`); ev. autentiserad `/status`.
- **Acceptans:** anonym `/health` saknar `messenger`, `budget_ratio`, `null_send`, `last_poll_errors`; `readiness_from_last_poll()` som kastar ⇒ 503 JSON med klass `unavailable`; detaljer endast bakom auth. Rutt-antal i `CURRENT_STATE.md` uppdateras om ny rutt skapas (Dashboard=166).
- **Tester:** anonym GET saknar nycklar; patchad readiness kastar ⇒ 503; autentiserad vy visar detaljer.

### BH-07 — Svenska dashboard-felhanterare
- **Yta:** infra · **Prio:** P1 · **Storlek:** S
- **Filer:** `infrastructure/dashboard/app.py:251,338-365`, `auth.py:155`, ev. mall för felsida.
- **Acceptans:** handlers för 400/405/408/413/429/503 på svenska utan stacktrace; CSRF-fel på svenska; korta korrelations-id visas och loggas; traceback endast i loggfil (aldrig tokens/kroppar).
- **Tester:** för stor POST ⇒ 413 svensk text; CSRF-fel ⇒ svensk text; canary i request-body saknas i svar/logg.

### BH-08 — Waitress-gränser + SIGTERM
- **Yta:** infra · **Prio:** P0 · **Storlek:** S–M
- **Filer:** `infrastructure/dashboard/app.py:433` (resolver à la `_resolve_dashboard_threads`); `infrastructure/systemd/azom-dashboard.service` (`TimeoutStopSec`).
- **Acceptans:** `channel_timeout=60`, `connection_limit=100`, `max_request_body_size=2 MiB` m.fl. från env med klamrade värden; ogiltigt värde ⇒ säker default; SIGTERM ger kontrollerad nedstängning.
- **Tester:** resolver-enhetstest (tomt/skräp/för stort/för litet).

### BH-09 — Backup: krasch-säker + rsync-flaggor
- **Yta:** infra · **Prio:** P0 · **Storlek:** M
- **Filer:** `bin/backup-azom-data.sh:47-49,119-216`; ny pytest för bash med temp-kataloger och falska `sqlite3`/`tar`/`rsync`.
- **Acceptans:** bygg i `<ts>.partial` + `trap`-städning; `df`-preflight (svenskt dö-meddelande); `PRAGMA integrity_check` och `tar -tzf`; manifest skrivs före atomisk `mv`; rotation räknar bara kataloger med manifest; `rsync` med `--timeout` och kontrollerad rc; `--delete` borttaget eller endast efter verifierad backup.
- **Tester:** falsk `tar`-fel ⇒ ingen katalog utan manifest, exit ≠ 0; rsync-stub ⇒ flaggor assertas; dry-run ändrar inget.
- **Oscar:** beslut om `--delete`/extern destinationssemantik. Utan beslut: ta bort `--delete` (säkrast).

### BH-10 — Promotion: `promotion_partial` + TTL-omkontroll
- **Yta:** wp · **Prio:** P0 · **Storlek:** M
- **Filer:** `skills/ecom_ops/wp_ops/staging_promotion.py:1826,1846-1945,1971-1999`; tester i `tests/wp/test_wp_staging_promotion.py` (nya tester; befintliga orörda).
- **Acceptans:** (1) fel efter kodsteget ⇒ planen får `promotion_partial` under lås, `change_ids` persisteras, ny promote nekas med svenskt meddelande tills människa löst; (2) `check_staging_approval` körs om i slutlåset med injicerad klocka; (3) `fail_result` bär felklass; (4) fyrastegskedjan och forbud mot direkt-prod-bypass oförändrade; agent-aktör kan fortfarande aldrig godkänna/promovera.
- **Tester:** fake page-upsert som kastar efter kodsteget; klocka som hoppar förbi TTL mellan deploy och finalize; okänd/gammal status behandlas som blockerad.
- **Oscar:** välj auto-rollback via `parent_change_id` (senare ticket) eller enbart mänsklig lösning (denna ticket implementerar blockering + persistens).

### BH-11 — Atomisk filskrivning i LocalTransport/deploy
- **Yta:** wp · **Prio:** P0 · **Storlek:** S
- **Filer:** `skills/ecom_ops/wp_ops/file_transport.py:144-150`, `wp_ops/review/deploy.py:170-178`.
- **Acceptans:** temp-fil i samma katalog + `fsync` + `os.replace`; backup skrivs före ersättning och skrivs inte över (tidsstämplad eller första bevaras).
- **Tester:** skrivning som kastar mitt i ⇒ originalbytes intakta; andra skrivningen förlorar inte första backupen; `fsync` anropas.

### BH-12 — Lås med timeout
- **Yta:** wp · **Prio:** P1 · **Storlek:** S
- **Filer:** `wp_ops/locks.py:30,55-57,96-97`, `staging_promotion.py:87`.
- **Acceptans:** `acquire(timeout=N)` ⇒ typad `LockTimeout` (klass `unavailable`, "Sajten är låst av en annan körning"); advisory-lock: endast busy ⇒ `LockTimeout`, övriga OSError propageras.
- **Tester:** tråd håller låset ⇒ andra anropet kastar inom N s; icke-busy OSError propageras.

### BH-13 — `auto_send`, flaggor och aktörskarta fail-closed
- **Yta:** core · **Prio:** P2 · **Storlek:** S–M
- **Filer:** `cases/auto_send.py:124-132`, `feature_flags.py:380-390`, `bot/actors.py:60-84`, `cases/retention.py:132`, `bot/messenger_adapter.py:912`, `marketing/suggest_store.py:87`, `ops_status.py:60` ⇒ `model_router.store.atomic_write_text`.
- **Acceptans:** korrupt/trunkerad räknare ⇒ tak nått (`can_send` falskt); oläsbar flagg-/aktörsfil ⇒ funktion avstängd/nekad och loggad. **Auto-send kopplas inte in (FU9 kräver Oscars skriftliga enable).**
- **Tester:** `os.replace` kastar ⇒ gammal fil intakt; korrupt fil ⇒ cap; oläsbar flagga ⇒ disabled.

### BH-14 — Klockseam `ecom_ops.clock`
- **Yta:** wp · **Prio:** P1 · **Storlek:** M
- **Filer:** ny `skills/ecom_ops/clock.py`; anropsplatser i E1-listan (PLAN.md tema E).
- **Acceptans:** ett patchbart `now()`; anropen i listan går via seam eller `clock=`-kwarg; BH-01 (c)-allowlist töms.
- **Tester:** frusen klocka ⇒ expiry i fix-plan/link-pack deterministisk; AST-test bannar `datetime.now(` utanför modulen.

### BH-15 — `deploy.sh` + `restore-azom-data.sh` (endast dry-run-säkra)
- **Yta:** infra · **Prio:** P0 · **Storlek:** M
- **Filer:** ny `bin/deploy.sh`, `bin/restore-azom-data.sh`; ny runbook `docs/runbooks/deploy-rollback.md` (svenska, DOC_STYLE-rubriker) + länk i `docs/runbooks/README.md` och `docs/README.md`.
- **Acceptans:** dry-run som standard, `--execute` krävs; backup → `releases/<sha>` → atomisk `current`-symlinkbyte → omstart → poll `/live`,`/ready` med timeout → auto-revert vid fel; rör aldrig `.env`; restore verifierar checksum; **ingen WP-prod-restore**; ingen deploy körs av agenten.
- **Tester:** temp-kataloger + falsk `systemctl`: ohälsa ⇒ symlink återställd; dry-run ändrar inget.
- **Oscar:** måste godkänna ägarskap/mål innan ticketen startar.

### BH-16 — Klassade fel: cases, dialog, Messenger
- **Yta:** core · **Prio:** P1 · **Storlek:** S–M
- **Filer:** `cases/service.py:368,623-625`, `bot/dialog_actions.py:204`, `bot/messenger_adapter.py:675,715,719,791`.
- **Acceptans:** endast firewallens avvisningstyp hoppar över ord, övriga loggas och höjs klassade; ogiltiga order-id hoppas över via `(ValueError, SecurityError)`; Messenger-felkropp loggas aldrig (endast status + klass), `resp.read(MAX)`.
- **Tester:** firewall som kastar `RuntimeError` propageras; canary i felkropp saknas i `caplog`; snapshot svenskt meddelande per klass.

### BH-17 — PHP: skyddsfiler fail-closed
- **Yta:** wp · **Prio:** P1 · **Storlek:** S
- **Filer:** `wordpress-plugin/azom-ops-bridge/includes/class-plugins.php:63-73,1308-1389`, `class-snapshots.php:89-99`, `bin/build-wp-bridge-plugin.py` (`--check`).
- **Acceptans:** returvärde från `file_put_contents`/`rename` kontrolleras; misslyckad deny-fil ⇒ backup nekas; `--check` fäller vid `__return_true` som `permission_callback`. Ändras bridge-version/fil-/routeantal ⇒ uppdatera `CURRENT_STATE.md` och bygg-check.
- **Tester:** Python-test mot `build-wp-bridge-plugin.py --check` (syntetisk PHP-fixtur med `__return_true` ⇒ fel).

### BH-18 — CI-skärpning
- **Yta:** infra · **Prio:** P1 · **Storlek:** M
- **Filer:** `.github/workflows/ci.yml`; ny pytest som läser yml.
- **Acceptans:** `timeout-minutes`, `permissions: contents: read`, `concurrency` med cancel, ruff-scope = lokalt `ruff check .`, jobb som startar dashboarden i mock och anropar `/live`,`/ready`; ingen deploy-workflow.
- **Tester:** yml-test för nycklar; körning i CI.

## Backlog efter sprinten (ej i scope nu)

systemd-härdning (`StartLimit*`, `TimeoutStopSec`, resursgränser, sandboxning, `OnFailure=`) · Caddy/nginx-headers, body-gräns, rate-limit · Docker `read_only`/`cap_drop` · disk-full i `/ready` + telemetri ENOSPC · delad HTTP-guard med retry/backoff/jitter (C2, inkl. WP-bridge GET) · fsync-migrering i `wp_ops/store.py`, research, preview · sanering av breda `except Exception` (≈90) · loop-gränser (`chat_agent`, `loops.py`, `job_store`) · skal-skript `trap`/`source .env`/`pip install`.

Dessa kräver Oscar-beslut för prod-utrullning (systemd, proxy) — se `PLAN.md` §7.

## Sprintens Definition of Done

1. Alla tickets ur veckoplanen mergade av människa (inte av agent), eller uttryckligen flyttade.
2. `ruff check .` 0 fel; `pytest` ≥ baseline utan skip-ökning; coverage ≥ 70 %.
3. Guard-tester (BH-01) i CI med frusen allowlist.
4. Levande docs och `CURRENT_STATE.md` räkningar stämmer; ingen länk till borttagna historikmappar.
5. Inga live-enables, inget FU9-wiring, inget nytt fel som rapporteras som success.

## Människobeslut (sammanfattning)

| Beslut | Ticket | Ägare |
|--------|--------|-------|
| Deploy-skript: ägarskap/mål | BH-15 | Oscar |
| `rsync --delete` / extern backup | BH-09 | Oscar |
| Auto-rollback vs manuell lösning av `promotion_partial` | BH-10 | Oscar |
| Prod-utrullning av systemd/proxy (backlog) | efter sprint | Oscar |
| Granskning/sign-off av promotion- och backupändringar | BH-09/10/11 | Oscar + Jonatan |
