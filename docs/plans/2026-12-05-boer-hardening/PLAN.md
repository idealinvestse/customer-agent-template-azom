# Boer-hårdning — plan

**Syfte:** Samlad hårdningsplan ("Australian Boer"-linsen: robust, stabil, kraftfull, tydlig, målmedveten) baserad på tre skrivskyddade granskningar (core, wp, infra). Planen ändrar ingen kod; den styr vad som görs i vilken ordning.
**Målgrupp:** Oscar (beslut), Jonatan (granskning), kodagenter som genomför ticketarna i [`SPRINT.md`](SPRINT.md).
**Läs först:** [`../../CURRENT_STATE.md`](../../CURRENT_STATE.md), [`../../../AGENTS.md`](../../../AGENTS.md), [`../../DOC_STYLE.md`](../../DOC_STYLE.md), [`../../MODEL_ROUTER.md`](../../MODEL_ROUTER.md), [`../../WORDPRESS_OPS.md`](../../WORDPRESS_OPS.md).

> Status: **förslag**, ej genomfört. Granskningarna är grep-/stickprovsbaserade, inte uttömmande — varje ticket börjar med att verifiera fyndet mot nuvarande kod (`CURRENT_STATE` > AGENTS.md > kod/tester > chatt).

## Ordlista

| Term | Betydelse |
|------|-----------|
| **Boer-linsen** | Teknisk hållning: systemet ska tåla fel, vara förutsägbart, och säga sanningen när det går fel. |
| **Fail-closed** | Saknad/ogiltig konfig ⇒ neka (se `DOC_STYLE.md`). |
| **Crash-only** | Omstart när som helst lämnar inget halvt tillstånd. |
| **Kompensation** | Åtgärd som rullar tillbaka eller markerar ett halvfärdigt flerstegsförlopp. |
| **Ratchet** | Guard-test med tillåtelselista som bara får krympa, aldrig växa. |

## 1. Boer-linsen och de 12 principerna

Utgångspunkt: AGENTS.md vinner alltid (mock-first, svagare tester är förbjudet, inga hemligheter i loggar, misslyckad modellrutt rapporteras som misslyckad).

| # | Princip | Anti-mönster (grep) | Acceptanskontroll |
|---|---------|---------------------|-------------------|
| 1 | Fail-closed defaults | `.get(KEY, "1")` på enable-flaggor; `except Exception: pass` | Test med env unset/tom/skräp ⇒ nekat; ny gate i `PROTECTED_OVERLAY_KEYS` |
| 2 | Timeout överallt | `requests.*(`, `urlopen(`, `IMAP4*(`, `subprocess.run(` utan `timeout=` | AST-test: noll anrop utan timeout |
| 3 | Retry + backoff + jitter + budget | `while True` + `sleep`; retry av mail-POST | Fake-klocka: försök ≤ N, 401/403 ej retry |
| 4 | Circuit breakers | Per-funktion providerval | N fel ⇒ öppen; cooldown ⇒ ett provanrop |
| 5 | Ärlig degradering | Fallback som `ok=True` utan orsak | Tvingat ruttfel ⇒ status failed + klass, fallbacktext finns |
| 6 | Klassade fel | `raise Exception("…")`, `str(e)` till användare | Varje felväg testar klass (auth/config/rate_limit/unavailable/validation/refused) |
| 7 | Validera vid gränser | `json.loads(` utan schema, `open(user_path)`, `shell=True` | Negativa tester per ingång; `compare_digest` på signaturer |
| 8 | Atomiskt + idempotent + crash-only | `open(p,"w")` på state; `write_text` till slutfil | Kill-mid-write lämnar gamla filen; körs två gånger ⇒ en effekt |
| 9 | Begränsade resurser | `Queue()` utan `maxsize`; `.read()` helt svar | Mättnadstest ⇒ backpressure |
| 10 | Kill-switch + HITL + RBAC | Muterande funktion utan behörighetskontroll | Matristest aktör × åtgärd; kill ⇒ nekat med svenskt meddelande |
| 11 | Observerbarhet utan läckor | `log.*(token\|body\|headers)`, `print(` | Canary-secret-test: token saknas i logg/db/export |
| 12 | Tydliga svenska operatörsmeddelanden | Engelsk/rå exception-text i bot/dashboard | Snapshot-test per felklass |

## 2. Sammanställda fynd per tema

Källor: core (#28), infra (#30), wp (#32). Referenser är från granskningarna; verifiera rad­nummer före ändring.

### Tema A — Flerstegs-mutationer och produktionssäkerhet (P0)

| ID | Fynd | Plats |
|----|------|-------|
| A1 | Delvis lyckad produktionspromotion saknar kompensation; planen förblir `staging_approved` och retry kör om kodsteget | `skills/ecom_ops/wp_ops/staging_promotion.py:1846-1945, 1999` |
| A2 | Godkännandets TTL kontrolleras bara före skrivningarna, inte i slutlåset | `staging_promotion.py:1727-1757, 1971-1979` |
| A3 | `LocalTransport.write_bytes` och deploy-skrivning är icke-atomiska; backup skrivs över | `wp_ops/file_transport.py:144-150`, `wp_ops/review/deploy.py:170-178` |
| A4 | Ingen deploy-/rollbackväg; ingen hälsogrind | `bin/` (saknas), `.github/workflows/ci.yml` |

### Tema B — Backup, återställning och diskhantering (P0/P1)

| ID | Fynd | Plats |
|----|------|-------|
| B1 | Backup ej krasch-säker: ingen `.partial`, trap, df-preflight, integritetskontroll | `bin/backup-azom-data.sh:47-49, 119-210` |
| B2 | `rsync -a --delete` utan timeout sprider lokal korruption off-box | `bin/backup-azom-data.sh:216` |
| B3 | Ingen disk-full-hantering (`/ready`, telemetri, backup) | `infrastructure/dashboard/` |
| B4 | Återställningsskript saknas (endast Azom-data; WP prod-restore förblir nekad) | `bin/` |

### Tema C — Nätverk: timeout, retry, breaker (P1)

| ID | Fynd | Plats |
|----|------|-------|
| C1 | IMAP utan timeout (SMTP/POP3 har 30 s) | `integrations/mail_providers/smtp_imap.py:185,187` |
| C2 | Ingen retry/backoff/jitter i utgående anrop (OpenRouter, xAI, GA4, Ads, OAuth, Messenger, WP-bridge GET) | `model_router/openrouter.py:198`, `xai_api_key.py:146`, `integrations/ga4.py:126`, `google_ads.py:214`, `messenger_adapter.py:674/715/787`, `integrations/wp/bridge_client.py:3125-3180` |
| C3 | Webhook-arbetare dör vid handler-exception ⇒ kön fylls tyst | `integrations/webhooks.py:134-149` |
| C4 | `threading.Lock.acquire()` utan timeout; advisory-lock kastar rå `OSError` | `wp_ops/locks.py:30,55-57,96-97`, `staging_promotion.py:87` |

### Tema D — Atomiska skrivningar och fail-closed-tillstånd (P1/P2)

| ID | Fynd | Plats |
|----|------|-------|
| D1 | `tmp+replace` utan fsync på state (auto_send-räknare, retention, messenger, suggest_store, ops_status, feature_flags, actors) | se #28 punkt 7–8 |
| D2 | `auto_send._read()` öppnar fail-open (räknare → 0 vid korrupt fil) — måste vara fail-closed före ev. FU9 (rails förblir **ej inkopplade**) | `cases/auto_send.py:124-132` |
| D3 | `feature_flags.py`/`actors.py` sväljer `OSError` — kill-switch/aktörskarta ska fail-closed | `feature_flags.py:380-390`, `bot/actors.py:60-84` |
| D4 | `wp_ops/store.py:atomic_write_text` saknar fsync; flera `write_text` på state | `wp_ops/store.py:36`, `review/checks.py:107,283`, `workspace_io.py:289,307`, `workspace_ops.py`, `preview_coordinator.py` |
| D5 | PHP skyddsfiler (`.htaccess` m.fl.) skrivs med `@file_put_contents` utan returkontroll; `@rename` vid swap | `wordpress-plugin/azom-ops-bridge/includes/class-plugins.php:63-73,1308-1389`, `class-snapshots.php:89-99` |
| D6 | Enbart ett `.azom-bak`-generation | `file_transport.py:144` |

### Tema E — Klockor och determinism (P1)

| ID | Fynd | Plats |
|----|------|-------|
| E1 | `datetime.now(UTC)`/`time.time()` i seo/shop_intel/wp_ops/research utan injicerbar klocka (samma klass som det nyligen trasiga testet) | `seo/service_proposals.py:738,898,1429,1586`, `seo/research_bridge.py:473`, `seo/models.py:122`, `shop_intel/models.py:67`, `shop_intel/context_builder.py:248`, `shop_intel/store.py:535`, `wp_ops/change_ledger.py:410`, `review/checks.py:71`, `tools/drift.py:92`, `tools/validation.py:272`, `research/store.py:66` |

### Tema F — Klassade fel, ärlig degradering, läckor (P1/P2)

| ID | Fynd | Plats |
|----|------|-------|
| F1 | `except Exception: continue` sväljer firewall-/parsefel | `cases/service.py:368,623-625`, `bot/dialog_actions.py:204` |
| F2 | Messenger läser provider-felkropp (500 tecken) och `resp.read()` obegränsat | `bot/messenger_adapter.py:675,715,719,791` |
| F3 | Escalation lägger bot-token i GET-URL | `escalation.py:116` |
| F4 | GC-fel tysta; ~10 `OSError: pass` | `ops_gc.py:804,959,1115`, `cases/service.py` |
| F5 | Breda `except Exception` i bot/chat/wp_turn/cdp/sftp (≈90 st) | `bot/__main__.py`, `chat_agent.py`, `wp_handlers.py`, `wp_turn.py` m.fl. |
| F6 | `staging_promotion.py:1826` mappar allt till `BridgeHealthCheckFailed` utan klass | `staging_promotion.py:1826` |
| F7 | Dashboard: CSRF/413 på engelska, saknade 400/405/408/413/429/503-handlers, ingen korrelations-id | `infrastructure/dashboard/app.py:251,338-365`, `auth.py:155` |
| F8 | Publik `/health` läcker hållning; `readiness_from_last_poll()` utan try/except | `infrastructure/dashboard/health_routes.py:18-19,35-60` |

### Tema G — Driftsyta (infra, P0/P1)

| ID | Fynd | Plats |
|----|------|-------|
| G1 | Flask dev-server-fallback i live | `infrastructure/dashboard/app.py:430-435` |
| G2 | Waitress utan `channel_timeout`/`connection_limit`/`max_request_body_size`; ingen SIGTERM-drain | `app.py:433` |
| G3 | systemd: ingen `StartLimit*`, `TimeoutStopSec`, resursgränser, svag sandboxning, ingen `OnFailure=` | `infrastructure/systemd/*.service` |
| G4 | CI: inga timeouts/permissions/concurrency, smalare ruff-scope än lokalt, ingen smoke-grind, ingen `pip-audit` | `.github/workflows/ci.yml` |
| G5 | Caddy/nginx: ingen body-gräns, upstream-timeouts, säkerhetsheaders, rate-limit | `infrastructure/caddy/Caddyfile`, `infrastructure/nginx/dashboard.azom.no.conf` |
| G6 | Docker: ingen `read_only`/`cap_drop`/`no-new-privileges`/`pids_limit`; healthcheck utan timeout; mutabel image-tagg | `infrastructure/docker-compose.prod.yml` |
| G7 | `/metrics` — verifiera Bearer i appen, inte bara i proxyn | dashboard |
| G8 | Skal-skript: ingen `trap`; `pip install` i startväg; `source .env` | `bin/start-dashboard.sh:31`, `bin/dashboard.sh`, `bin/cases-poll.sh` m.fl. |

### Tema H — Obegränsade loopar och processskydd (P2)

- H1: `while True` i `chat_agent.py:2276,3081`, `cases/store.py:36`, `cdp_browser.py:214`, `launcher.py:701,725`, `bot/job_store.py:299`, `wp_ops/tools/loops.py:1720` — bekräfta hårda gränser (iteration/tid); `steer`-`continue` kan kringgå räknare.
- H2: Repo-täckande guard-tester (AST/grep) — timeout, `except Exception: pass`, direkta skrivningar — ratchet. **Hög hävstång, fas 0.**
- H3: PHP-routes: CI-kontroll att inget `permission_callback` är `__return_true` (`bin/build-wp-bridge-plugin.py --check`).

**Redan bra (rör ej):** timeouts på requests/urlopen/SMTP/POP3, `compare_digest`/`hash_equals`, webhook-kö `maxsize=1000`, Telegram `Retry-After`, router-breaker, kundmail endast via explicit approve.

## 3. Fasad ändringsplan

Gemensamma regler för alla faser: `git status -sb` först; egen gren; endast mock/syntetisk data; inga live-enables; ingen push/merge/deploy utan begäran; `ruff check .` och `pytest` (cov ≥ 70) gröna; nya gates i `PROTECTED_OVERLAY_KEYS` + räkningar i `CURRENT_STATE.md` uppdateras om tool-/route-antal ändras; inga nya `docs/superpowers|solutions|ideation`.

### Fas 0 — Skyddsnät och snabbvinster (dag 1–3)

Mål: gör framtida regressioner synliga innan beteende ändras.

| Åtgärd | Teman | Beroende |
|--------|-------|----------|
| Guard-tester med ratchet: nätverksanrop utan timeout, `except Exception: pass/continue`, `datetime.now(` utanför klockmodul, `write_text` på state | H2, C1, E1, D4 | inget |
| Snabba S-fix: IMAP-timeout, webhook-worker `except`, `escalation.py` token i POST, dev-server-fail i live, `/health` minimalt + try/except | C1, C3, F3, G1, F8 | guard-tester (för att visa grönt) |
| Svensk felhantering i dashboard (CSRF/413/429/503, korrelations-id) | F7 | — |
| `rsync`-flaggor (`--timeout`, utan `--delete`) | B2 | Oscar-beslut om semantik |

**Klart när:** guard-tester körs i CI med dokumenterad allowlist; S-fix har tester; baseline 2441 passed / 2 skipped bevarad.

### Fas 1 — P0 (vecka 1–2)

| Åtgärd | Teman | Beroende |
|--------|-------|----------|
| Promotion: `promotion_partial`-status, persistera `change_ids`, blockera blind retry, TTL-omkontroll i slutlås | A1, A2, F6 | fas 0 klockseam (E1 delvis) |
| Atomisk filskrivning + versionerade backuper i `LocalTransport`/`deploy.py` | A3, D6 | — |
| Krasch-säker backup (`.partial`, trap, df, verify, rotera endast med manifest) | B1 | rsync-fix |
| Waitress-kwargs + SIGTERM-drain | G2 | G1 |
| `bin/deploy.sh` (dry-run default) + `restore-azom-data.sh --dry-run` | A4, B4 | **Oscar-beslut**; B1 |

**Klart när:** partial-promotion-test visar ej-`staging_approved` + vägrad retry; kill-mid-write-test lämnar originalet; backup utan manifest existerar aldrig; deploy-test med falsk `systemctl` återställer symlink vid ohälsa.

### Fas 2 — P1 (vecka 2–4)

- Delad HTTP-guard (retry/backoff/jitter/budget/`Retry-After`) för modell-, Google-, OAuth-, Messenger- och WP-GET-anrop; aldrig för mail-POST eller auth-fel (C2).
- Klockseam `ecom_ops.clock.now()` i alla pkg (E1).
- Lås med timeout + typad `LockTimeout` (C4); fsync-migrering och fail-closed state (D1–D4).
- Klassade fel i `cases/service.py`, `dialog_actions.py`, Messenger (F1, F2, F6).
- systemd-härdning, CI-skärpning, proxy- och Docker-härdning (G3–G6), disk-full i `/ready` (B3).
- PHP: kontrollera skyddsfilsskrivning, `__return_true`-kontroll i bygg-check (D5, H3).

### Fas 3 — P2 (löpande)

- Sanering av breda `except Exception` med ratchet (F5), GC-rapport med `failed:<klass>` (F4), loop-gränser (H1), skal-skript trap/`source .env` (G8), install-dry-run-test, runbook deploy/rollback (se SPRINT).

### Beroendekarta

```mermaid
flowchart LR
  G[Guard-tester fas 0] --> S[S-fix fas 0]
  G --> E[Klockseam E1]
  E --> A[Promotion A1/A2]
  B2[rsync-fix] --> B1[Krasch-säker backup]
  B1 --> D[deploy.sh + restore]
  H[HTTP-guard C2] --> W[WP-GET retry]
  S --> F[Fas 2 sanering]
```

## 4. Risker och rollback

| Risk | Åtgärd/rollback |
|------|-----------------|
| Guard-tester blockerar befintlig kod | Ratchet med allowlist per fil; allowlisten får bara krympa; aldrig `skip` |
| Retry dubblerar sidoeffekt | Endast GET/idempotent; mail-POST och promotion aldrig; test per klass |
| Fail-closed bryter pilot (flaggor/aktörskarta) | Ändra i egen commit; `git revert`; verifiera `status`/`smoke` i mock; Oscar bekräftar före live |
| Ny promotion-status migrerar gamla planer | Bakåtkompatibel läsning; okänd status behandlas som blockerad (fail-closed) |
| systemd/proxy-härdning stoppar tjänst i prod | Rullas ut av Oscar steg för steg; `systemd-analyze verify` + gammal unit sparas; återställ unit-fil + `daemon-reload` |
| `fsync` ger latens | Endast på state-skrivningar (små filer); mät i test |
| Klockseam missar anrop | AST-test bannar `datetime.now(` utanför modul |

Allmän rollback: varje ticket = egen commit/gren, ingen datamigrering utan backup (`bin/backup-azom-data.sh`), ingen deploy ingår.

## 5. Definition of Done (per ticket och fas)

1. Fyndet verifierat mot kod; ändringen minimal och i egen slice.
2. Nya tester (mock/syntetiskt) täcker felvägen **och** acceptansen; inga tester försvagade eller överhoppade.
3. `ruff check .` 0 fel; `pytest` grönt (≥ baseline 2441 passed, 2 skipped); coverage ≥ 70 %.
4. Felvägar ger klass (auth/config/rate_limit/unavailable) och svenskt operatörsmeddelande; inga tokens/kroppar i logg (canary-test där relevant).
5. Levande docs uppdaterade (`DOC_STYLE.md`-rubriker; `CURRENT_STATE.md` vid ändrade räkningar; relevant runbook).
6. Inga live-enables, inget FU9-wiring, ingen push/merge/deploy.
7. Verifierare (annan agent/Jonatan) har läst diffen.

## 6. Mätetal

| Mått | Baseline | Mål (sprint) | Mål (fas 3) |
|------|----------|--------------|-------------|
| Nätverksanrop utan timeout | ≥ 2 (IMAP) | 0 (guard) | 0 |
| `except Exception: pass/continue` | ≈ 90+ breda | ratchet fryst | −50 % |
| Icke-atomiska state-skrivningar (lista i D1/D4) | ≈ 20 | −10 | 0 |
| Direkta `datetime.now(` i seo/shop_intel/wp_ops/research | ≈ 12 | 0 | 0 |
| Test: full svit | 2441 pass / 2 skip | ≥ baseline + nya | ≥ baseline + nya |
| Backup utan manifest efter fel | möjligt | omöjligt (test) | omöjligt |
| Partial-promotion lämnar `staging_approved` | ja | nej (test) | nej |
| Publika endpoints som läcker hållning | `/health` | 0 | 0 |
| Felmeddelanden på engelska i dashboard | ≥ 3 | 0 | 0 |

## 7. Beslut som kräver Oscar/människa

1. Deploy-skript: ägarskap och målmiljö (A4). Deploy är Oscar-ägt; agenter bygger bara skriptet med dry-run.
2. systemd-härdning och proxy-/rate-limit-utrullning i prod (G3, G5).
3. Semantik för extern backupdestination — får `--delete` finnas efter verifierad backup? (B2)
4. Promotion: auto-rollback vs. mänsklig lösning av `promotion_partial` (A1).
5. Docker: får `config` bli skrivbar (settings-UI) eller ska overlay-vägen gälla? (G6)

## 8. Utanför scope

FU9/auto-send-inkoppling, live-soak-markering, NO/DK-brevlådor, live-providerenable, produktions-WP-restore, autonoma WordPress-uppdateringar, multi-tenant, push/deploy.
