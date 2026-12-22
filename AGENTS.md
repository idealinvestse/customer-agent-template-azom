# AGENTS.md — Azom customer agent

**Purpose:** Always-on operating notes for coding agents working in this repository.  
**Audience:** Coding agents (primary). Humans may skim.  
**Read this first:** [`docs/CURRENT_STATE.md`](docs/CURRENT_STATE.md), [`docs/DOC_STYLE.md`](docs/DOC_STYLE.md), then the living doc for the surface you touch.

## Read order (do this before coding)

1. [`docs/CURRENT_STATE.md`](docs/CURRENT_STATE.md) — version, verified v3.0.0 counts, shipped, blockers, non-goals  
2. [`SOUL.md`](SOUL.md) — voice + hard HITL constraints (Swedish customer/ops voice)  
3. [`docs/SYSTEM_OVERVIEW.md`](docs/SYSTEM_OVERVIEW.md) — architecture & component atlas  
4. Surface docs (index: [`docs/README.md`](docs/README.md)):
   - Product story for humans: [`docs/FUNKTIONER.md`](docs/FUNKTIONER.md) (Swedish). Not a status override.
   - Maturity & template: [`docs/MATURITY.md`](docs/MATURITY.md) · [`docs/TEMPLATE_GUIDE.md`](docs/TEMPLATE_GUIDE.md) · [`docs/COMPLIANCE.md`](docs/COMPLIANCE.md) (Swedish)
   - Cases / FU9 & Pilot / soak: [`docs/CASES.md`](docs/CASES.md) · [`docs/PILOT_OPS.md`](docs/PILOT_OPS.md) (Swedish)
   - Dev/tests & CLI: [`docs/DEVELOPER_GUIDE.md`](docs/DEVELOPER_GUIDE.md) · [`docs/CLI_REFERENCE.md`](docs/CLI_REFERENCE.md)
   - Mail & Gmail OAuth: [`docs/MAIL_PROVIDERS.md`](docs/MAIL_PROVIDERS.md) · [`docs/V2_OAUTH_GMAIL.md`](docs/V2_OAUTH_GMAIL.md) (Swedish)
   - Woo/WP: [`docs/WOO_WORDPRESS.md`](docs/WOO_WORDPRESS.md)
   - WordPress site ops: [`docs/WORDPRESS_OPS.md`](docs/WORDPRESS_OPS.md) · Live Bridge & Change Vault: [`docs/WP_LIVE_BRIDGE_ARCHITECTURE.md`](docs/WP_LIVE_BRIDGE_ARCHITECTURE.md) · Guardrails & Toolchain Audit: [`docs/WP_SKILL_GUARDRAILS.md`](docs/WP_SKILL_GUARDRAILS.md), [`docs/TOOLCHAIN_REVIEW_FRAMEWORK.md`](docs/TOOLCHAIN_REVIEW_FRAMEWORK.md), [`docs/TOOLCHAIN_AUDIT_REPORT.md`](docs/TOOLCHAIN_AUDIT_REPORT.md) · Staging Mirror Runbook (SV): [`docs/runbooks/wp-ops-staging-mirror.md`](docs/runbooks/wp-ops-staging-mirror.md) · DK Market Launch Runbook (SV): [`docs/runbooks/wp-market-launch-dk.md`](docs/runbooks/wp-market-launch-dk.md)
   - Marketing Google (Ads+GA4): [`docs/MARKETING_GOOGLE.md`](docs/MARKETING_GOOGLE.md)
   - SEO Studio (SE/NO/DK): [`docs/SEO_STUDIO.md`](docs/SEO_STUDIO.md) · Skill: [`skills/wordpress-seo/SKILL.md`](skills/wordpress-seo/SKILL.md)
   - Model router: [`docs/MODEL_ROUTER.md`](docs/MODEL_ROUTER.md) · [`docs/runbooks/model-oauth.md`](docs/runbooks/model-oauth.md)
   - Web search & research: [`docs/WEB_SEARCH_RESEARCH.md`](docs/WEB_SEARCH_RESEARCH.md)
   - Missions, agent sessions & coding jobs (`orchestration`): [`docs/SYSTEM_OVERVIEW.md`](docs/SYSTEM_OVERVIEW.md#parallel-store-reviews) ("Parallel store reviews" through "Model teams") · [`docs/CLI_REFERENCE.md`](docs/CLI_REFERENCE.md#ops-missions) · [`docs/MODEL_ROUTER.md`](docs/MODEL_ROUTER.md#mission-teams) · [`docs/DEVELOPER_GUIDE.md`](docs/DEVELOPER_GUIDE.md#offline-verification-for-coding-jobs)
   - Webshop Intelligence (`shop_intel`): [`docs/SHOP_INTEL.md`](docs/SHOP_INTEL.md) · Skill: [`skills/webshop-intelligence/SKILL.md`](skills/webshop-intelligence/SKILL.md)
   - Messenger & Telegram: [`docs/MESSENGER_OPENCLAW.md`](docs/MESSENGER_OPENCLAW.md) · [`docs/TELEGRAM_OPENCLAW.md`](docs/TELEGRAM_OPENCLAW.md) (Swedish)
   - Install, Docker & Runbooks: [`docs/AUTO_INSTALL.md`](docs/AUTO_INSTALL.md) · [`docs/DEPLOY_UBUNTU24_HETZNER.md`](docs/DEPLOY_UBUNTU24_HETZNER.md) · [`docs/DOCKER_CONFIG_OVERLAY.md`](docs/DOCKER_CONFIG_OVERLAY.md) · [`docs/runbooks/README.md`](docs/runbooks/README.md) (Swedish)
5. Skill cards (`17` under `skills/*/SKILL.md`, primary: [`skills/ecom-ops/SKILL.md`](skills/ecom-ops/SKILL.md))

**Source of truth order:** `CURRENT_STATE` > this file > code/tests > chat memory.

## Budget and roles

- OpenRouter budget: **USD 100** (`config/limits.yaml`)
- **Jonatan:** `viewer` (+ mail/SSH read, non-secret settings, **CASE_REPLY**, **MARKETING_READ** + **MARKETING_SUGGEST**, **WP_OPS_READ**, **WEB_SEARCH** + **RESEARCH_RUN**)
- **Oscar:** `full_admin` + escalation target (critical + code_edit + secrets UI + experiment flags + **MARKETING_MUTATE** + `shadow-report` / `retention-purge` + **WP_OPS_ADMIN** + **RESEARCH_ADMIN**; **WP_OPS_RESTORE** still refuses)
- **Agent automation:** `operator` (order/product/support, **MAIL_SEND**+**MAIL_READ**, **CASE_REPLY**, SSH read, cases poll, **MARKETING_READ**, **WP_OPS_OPERATE** for staging health, mock backup, staging drill, and a staging theme/plugin file edit, **WEB_SEARCH** + **RESEARCH_RUN**)

## Goals

- 3 months: ~50% less support time + high engagement (needs baseline + soak — human-owned)
- Onboarding: Telegram bot + password-protected web dashboard — **shipped** (v2)

## Runtime target

- **Package version:** **3.0.0** (`pyproject.toml` + `ecom_ops.__version__` — keep in sync)
- **OS:** Ubuntu 26.x (primary) / 24.04 LTS
- **Host:** Hetzner Cloud — **CX22 / CPX21** (2 vCPU, 4 GB RAM)
- **Auto-install:** `sudo bash bin/install.sh` or `bin/install-ubuntu26.sh`
- Docs: [`docs/SYSTEM_OVERVIEW.md`](docs/SYSTEM_OVERVIEW.md), [`docs/AUTO_INSTALL.md`](docs/AUTO_INSTALL.md), [`docs/DEPLOY_UBUNTU24_HETZNER.md`](docs/DEPLOY_UBUNTU24_HETZNER.md), [`docs/PILOT_OPS.md`](docs/PILOT_OPS.md)

## Identity (OpenClaw)

- **SOUL:** [`SOUL.md`](SOUL.md) — Swedish ops voice, human-in-the-loop, no silent send, order truth via tools
- **Skill card:** [`skills/ecom-ops/SKILL.md`](skills/ecom-ops/SKILL.md)
- Telegram (backup): [`docs/TELEGRAM_OPENCLAW.md`](docs/TELEGRAM_OPENCLAW.md)
- Meta Messenger (daily driver): [`docs/MESSENGER_OPENCLAW.md`](docs/MESSENGER_OPENCLAW.md) — fail-closed PSID allowlist/map in prod

## Hard constraints (never violate)

**Do:**

- Keep case customer mail on explicit approve paths only.
- Use mock mode (`AZOM_USE_MOCK=1` / `--mock`) for local work unless Oscar authorized live.
- Escalate critical / code_edit / secrets / unsafe SSH to Oscar.
- Update living docs when behavior or CLI changes ([`docs/DOC_STYLE.md`](docs/DOC_STYLE.md)).

## Modellrouting

- Use the model router. Do not choose a provider inside a single function.
- The ChatGPT OAuth session is owned and rotated by Azom.
- The xAI Grok Build session is owned and updated by Grok Build.
- OpenRouter is the fallback. It is not required for an OAuth route.
- On model failure, classify it as auth, config, rate limit, or unavailable.
- Never log tokens, authorization codes, or raw provider bodies.
- Detail: [`docs/MODEL_ROUTER.md`](docs/MODEL_ROUTER.md) · [`docs/runbooks/model-oauth.md`](docs/runbooks/model-oauth.md).

## Drift

- Do not make live provider calls without an explicit enable.
- Use mock or synthetic data for tests.
- Keep the template fallback when a model route is missing or fails.
- Report a failed route as failed. Do not hide the failure behind a fallback success.

## Säkerhet

- Do not read, copy, or rotate Grok Build `auth.json`.
- Do not reuse the Gmail, Google Marketing, Codex CLI, or any other application OAuth client.
- Keep tokens, authorization codes, and provider response bodies out of logs, telemetry, UI, SQLite, and export.
- Use the RBAC, HITL, null-send, kill switches, and human approval already defined in this file.

## Uppgradering

- Back up OpenClaw data and config before an upgrade.
- Stop the Gateway and dependent local services in a controlled way.
- Upgrade with the method that matches the install. Do not deploy Azom as part of a CLI upgrade.
- Run doctor and health after start.
- Verify Telegram, Messenger, dashboard, a model test, and OAuth status.
- Procedure: [`docs/runbooks/openclaw-upgrade.md`](docs/runbooks/openclaw-upgrade.md).

## Git och arbetsyta

- Run `git status -sb` before edits.
- Use a separate branch when the change should not land directly on the current branch.
- Do not push, merge, or deploy without an explicit request.
- Leave unrelated local changes untouched.
- Agent session worktrees live under `AZOM_DATA_DIR/agent-workspaces/` on `azom/agents/ses-*` branches. Do not delete them by hand. Archive the session, then use `ops missions session remove-workspace`.

## Minneshygien

- Save only durable facts, preferences, and active projects.
- Mark expired decisions as archived, not deleted.
- Check critical facts against current code or docs.
- Do not decide from stale model choices or old OAuth flows.
- Rules: [`docs/memory-hygiene.md`](docs/memory-hygiene.md). Proposals: [`docs/memory-cleanup-proposals.md`](docs/memory-cleanup-proposals.md).

**Do not:**

- Silent-send customer mail from free-text / NL “godkänn”.
- Wire auto-send into poll (FU9) without Oscar **written** enable + all gates in [`docs/CASES.md`](docs/CASES.md).
- Mark live soak complete — only Oscar + Jonatan can ([`docs/PILOT_OPS.md`](docs/PILOT_OPS.md)).
- Enable NO/DK mailboxes without Oscar + credentials.
- Commit secrets (`.env`, OAuth tokens, `secrets.env`).
- Weaken tests to pass CI.
- Recreate deleted history folders (`docs/superpowers/`, `docs/solutions/`, `docs/ideation/`).
- Default-on `AZOM_NULL_SEND` in systemd (Oscar sets it in `.env` for soft-soak only).
- Enable `AZOM_MISSIONS_LIVE_ENABLED`, `AZOM_MISSION_MODELS_ENABLED`, `AZOM_AGENT_WORKTREES_ENABLED` or `AZOM_AGENT_CODING_ENABLED` without Oscar. Treat a mission result or reviewed proposal as evidence only, never as approval.

## V1 core (still in 3.x)

- order-status, product-desc, support, SSH, mail via `skills/ecom_ops`
- Mail providers: gmail, outlook, exchange_graph, generic_imap, generic_pop3
- CLI: `python -m ecom_ops` · `./bin/ecom-automation.sh`
- Tests: `pytest` (CI: ruff + cov ≥ 70%)

## Shipped capability tracks (summary)

Detail: [`docs/CURRENT_STATE.md`](docs/CURRENT_STATE.md).

- **V2.0:** Dashboard, Gmail OAuth, Telegram + Messenger, install/Docker, status/smoke CLI
- **Cases 2.0 + Path B:** suggest-approve; auto-send rails **default off** + `AZOM_AUTO_SEND_KILL`; **not wired**
- **Path B2:** richer return/billing drafts; never ★
- **Shadow Live Ledger:** null-send (`AZOM_NULL_SEND` / `--null-send`) + `cases shadow-report` (Oscar); mock soak via `bin/mock-soak-azom.sh`
- **V2.1:** Woo/WP capacity — [`docs/WOO_WORDPRESS.md`](docs/WOO_WORDPRESS.md)
- **V2.2:** live `probe_mail`, mail env matrix, bulk close
- **V2.3:** robustness (thread reopen, OAuth expiry, probe fail-closed); **ops next = Oscar A1 live soak**
- **Marketing Google (Ads+GA4):** mock-first ledger + HITL rails — [`docs/MARKETING_GOOGLE.md`](docs/MARKETING_GOOGLE.md); live **reads** shipped (GA4 runReport + Ads GAQL); mutate/MP still refused
- **Model router:** ChatGPT OAuth (Azom-owned refresh) + opt-in xAI Grok Build + xAI API key + OpenRouter fallback across **12** task-scoped profiles (`config/model_profiles.yaml`, incl. `i18n_translate_copy`, `i18n_translate_strings`, `i18n_qa_critic`), **10** versioned prompts (`config/prompts.yaml`), opt-in `AZOM_NATIVE_TOOLS=1`, cross-process circuit breaker, and **17** `skills/*/SKILL.md` cards (`skill_loader.py`) — [`docs/MODEL_ROUTER.md`](docs/MODEL_ROUTER.md). Direct xAI OAuth is not implemented. Live SIWC connect is Oscar-owned.
- **Web Search & Async Deep Research:** Fail-closed mock-first (`AZOM_USE_MOCK=1` offline fixtures; live egress gated by `AZOM_USE_MOCK=0` + process-env `AZOM_WEB_SEARCH_ENABLED=1` / `AZOM_WEB_FETCH_ENABLED=1` / `AZOM_RESEARCH_ENABLED=1` and kill-switches unset). Parallel, Exa, Brave, Tavily, opt-in SearXNG; `OutboundQueryFirewall` zero-PII/SSRF/nonce framing; **13** `SearchProfile`s (incl. `seo_content_radar` & `seo_vendor_vetting`); `<clarify>` scoping; lazy `ResearchWorkerPool`; Dashboard `/research`; CLI `search`/`fetch-url`/`research`; isolated from OpenRouter `$100` cap (`cost_usd=0.0`, `monthly_external_usd_cap: 25.0`) — [`docs/WEB_SEARCH_RESEARCH.md`](docs/WEB_SEARCH_RESEARCH.md).
- **SEO Studio (SE/NO/DK):** Mock-first WordPress/WooCommerce SEO Studio (`azom-ops-bridge` **v2.3.0** `class-seo.php` + WooCommerce funnel canary paths `/`, `/shop/`, `/cart/`, `/checkout/` in `class-plugins.php`, read-only GSC `integrations/gsc.py` gated by `AZOM_GSC_ENABLED` / `AZOM_GSC_KILL`, `skills/ecom_ops/seo/` incl. `market_map.py`, `vendors.py`, `research_bridge.py` & `digest.py`, Bokmål leak parity `parity_norwegian_leak`, SQLite WAL `seo_studio.sqlite3` + `market_sync.sqlite3`, Change Vault `seo_meta`/`media_alt`/`seo_redirect` single + `batch_id` rollback for `seob-*`/`seor-*`, Dashboard `/seo` + `/seo/vendors` + `/seo/parity` + `/seo/digest` with Autopilot/filter/SERP/Change Vault UX, CLI `seo ...` (**25** subcommands incl. `diagnostics`, `redirects`, `redirects-propose`, `redirects-apply`, `fix-propose --target-type term --taxonomy`, `vendors` & `autopilot`), Bot `/seo ...` incl. `batch|gsc|parity|diff|digest|verify|vendors|autopilot`, **11** `wp_seo_*` tools in `TOOL_REGISTRY=119` incl. `wp_seo_autopilot`, `wp_seo_list_vendors`, `wp_seo_verify_link_package` & `wp_seo_anchor_mix`, **4** SEO playbooks in `PLAYBOOK_TOPICS=27`, `skills/wordpress-seo/SKILL.md`). Live writes gated by `AZOM_USE_MOCK=0` + `AZOM_SEO_WRITE_ENABLED=1` (`AZOM_SEO_KILL` unset) + Oscar `WP_OPS_ADMIN` SHA-256 HITL; link packages (`seol-*`) match vetted Nordic white-hat SEO shops, support draft edit, delivery tracking, read-only verification, and cumulative anchor-mix guardrails, export MD/JSON/CSV briefs, require Oscar `MARKETING_MUTATE`, and never buy links externally — [`docs/SEO_STUDIO.md`](docs/SEO_STUDIO.md).
- **Webshop Intelligence (`shop_intel`):** Fail-closed, zero-PII store learning across **7** domains (`platform_rules`, `catalog_pricing`, `theme_architecture`, `brand_voice_copy`, `policies_legal`, `plugins_ecosystem`, `security_posture`) in `skills/ecom_ops/shop_intel/`, `config/shop_intel.yaml`, and read-only WooCommerce REST v3 endpoints (`integrations/woocommerce.py`). Stores SQLite WAL `shop_intel.sqlite3` (`si-*`/`sid-*`/`sif-*`, `security_score` `0–100`) and atomic `shop_intel_artifacts/<site_id>/latest.{json,md}` dossiers with zero LLM spend (`cost_usd=0.0`). Live egress gated by `AZOM_USE_MOCK=0` + process-env `AZOM_SHOP_INTEL_LIVE_ENABLED=1` (`AZOM_SHOP_INTEL_KILL` unset/`0`, both in `PROTECTED_OVERLAY_KEYS`); `AZOM_SHOP_INTEL_INJECT=0` disables nonce-framed `SHOP_INTEL_CONTEXT` injection (`wp_turn.py`, `chat_agent.py`, `cases/drafting.py`, `actions/support.py`, `actions/product_desc.py`, no-op when absent). Exposes **9** CLI `shop-intel` subcommands, Bot `/shop-intel` & `/store-learn` + `SHOP_INTEL_INTENT_RE`, Dashboard `/shop-intel` (**5** routes, Oscar-only schedule), **4** `wp_shop_intel_*` tools (3 `READ_ONLY_TOOLS` + `wp_shop_intel_run`), **2** playbooks (in `PLAYBOOK_TOPICS=27`), `skills/webshop-intelligence/SKILL.md`, `ops_gc.prune_shop_intel_runs()`, and `azom-shop-intel.{service,timer}` via `bin/shop-intel.sh` — [`docs/SHOP_INTEL.md`](docs/SHOP_INTEL.md).
- **Missions, agent sessions & coding jobs (`skills/ecom_ops/orchestration/`, 38 modules):** Mock-first, fail-closed orchestrator on one SQLite WAL store (`AZOM_DATA_DIR/missions.sqlite3`). Fixed store reviews (`/uppdrag`, 6 groups over 7 typed read-only WordPress tools, no models), project missions across **15** permission-scoped areas, model teams (planner, up to 4 specialists, independent reviewer, synthesizer; 24 model attempts per mission; 30-minute evidence window), agent sessions (`ses-*`, 32 turns, follow-up queue of 5, forks, detached specialists, `--interactive` operator questions, results collected from child sessions), interactive artifact review, and Oscar-only isolated Git worktrees plus coding jobs (`ADMIN` + `CODE_EDIT`; file scout, 1 to 3 editors, distinct reviewer, sandboxed commands, two-viewport browser checks, 30-minute preview and undo checkpoint). Surfaces: CLI `ops missions` (**17** subcommands, `session` has **24**), Telegram and Messenger `/uppdrag` (`mission_handlers.py`, `session_handlers.py`), Dashboard `/ops/missions` (**7** routes) and `/ops/sessions` (**7** routes). Coding is CLI and dashboard only. Live execution needs `AZOM_USE_MOCK=0` plus process-env flags that must be exactly `1` and are outside the overlay allowlist and `feature_flags.json`: `AZOM_MISSIONS_LIVE_ENABLED`, then `AZOM_MISSION_MODELS_ENABLED` for model calls, then `AZOM_AGENT_WORKTREES_ENABLED` and `AZOM_AGENT_CODING_ENABLED`. `AZOM_DISABLE_BACKGROUND_WORKERS=1` stops daemon execution. A mission, proposal, answer or queued question never authorizes a send, publish, spend, deploy or code change. There is no host shell, merge, push or deployment. The packaged systemd units mount the code tree read-only, so worktrees and coding jobs need a writable Git clone. Enabling any live flag is an Oscar ops gate; runs so far are local verification, not soak evidence — [`docs/SYSTEM_OVERVIEW.md`](docs/SYSTEM_OVERVIEW.md#parallel-store-reviews) · [`docs/CLI_REFERENCE.md`](docs/CLI_REFERENCE.md#ops-missions).
- **WordPress Staging Mirror & 4-Stage Promotion Pipeline:** Companion Bridge **v2.3.0** (`schema_version: 2`, **55** REST route paths / **59** method handlers, **13** PHP files) + `wordpress-plugin/azom-staging-guard/azom-staging-guard.php` **v1.0.0** MU-plugin (`GET /staging/safety`, `GET /files/manifest`, `GET /pages/read`, `POST /pages/upsert`, `POST /products/conditional-update`, `POST /staging/order-confirmation-test`, `home_host`/`wp_environment_type`/`bridge_env` pinning, plus `class-i18n.php` **9** `/i18n/*` endpoints). 1:1 site pairing (`staging_site_id`/`production_site_id`): `azom-no ↔ azom-no-staging` (`https://staging.azom.no`, `WP_SECRET_AZOM_NO_STAGING`) and `mock-shop ↔ mock-staging`. Mandatory 4-stage `StagingPromotionService` (`Sandbox tests_passed` → `Staging Mirror staging_deployed` → `Human Review & Sign-Off staging_approved` by Jonatan or Oscar, never `agent`, 7-day TTL, auto-invalidated on any `work_sha256` change → `Promote to Prod deployed` by Oscar `WP_OPS_ADMIN` + `CODE_EDIT`), covering code files, `page_draft.json`, and `product_edits.json`, closing direct-to-prod bypasses on `DeployOrchestrator`, `push_page_draft`, and `fe-*`, plus strict `Decimal` price/currency/stock validation, Bridge+Woo conditional CAS concurrency control, unified target/permalink resolution, `target_mode` (`update_existing` fail-closed `PageNotFound`) & `expected_before_sha256` page-draft locking, `preserve` contract + multi-target `build_verification_manifest`, independent post-deploy page content readback, explicit `delivery_state`, unified PHP template resolution (`woo_runtime_harness.php`), commercial-vs-display price separation, **12** Woo dev discovery/test/coverage tools + **12** isolated Woo PHP CLI / 6-viewport Chrome CDP / acceptance tools (`TOOL_REGISTRY=119`, `ALL_FILE_TOOLS=112`, `WP_TOOL_NAMES=18`, `PARALLEL_SAFE_TOOLS=69`, `READ_ONLY_TOOLS=69`, `PLAYBOOK_TOPICS=27`, `TEMPLATE_CONTEXTS=22`, ZERO prod deploy/promote tools, backed by `VerificationPolicyService` across 7 profiles and 3 responsive viewport classes). Process-env `PROTECTED_OVERLAY_KEYS` (**46** total keys): `AZOM_WP_STAGING_DEPLOY_ENABLED=0`, `AZOM_WP_STAGING_FIRST_REQUIRED=1`, `AZOM_WP_STAGING_SAFETY_REQUIRED=1`, `AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=0`, `AZOM_WP_I18N_WRITE_ENABLED=0`, `AZOM_WP_I18N_KILL`, `AZOM_I18N_LIVE_ENABLED=0`, `AZOM_I18N_KILL`, `AZOM_TELEGRAM_BOT_DISABLED`, plus isolated `WOO_SECRET_<SITE_ID_UPPER>`. Adds CLI `wp staging-status [--compare-parity]|staging-deploy|staging-approve|staging-reject|promote`, Dashboard `/wp/<site_id>/staging/check` & `/wp/<site_id>/reviews/<plan_id>/{deploy-staging,staging-approve,staging-reject,promote-prod}`, Bot `/wp staging [site-id]`, `wpreview:stg_{push,ok,no}:<wr-*>`, and 2-step `wpreview:prod_prep:<wr-*>` → `prod_promote`/`prod_prom_g`/`prod_prom_p`/`prod_prom_gp` (hash-bound draft vs publish choice), read-only tool `wp_staging_status`, playbook `staging_mirror_and_promotion`, `prompts.yaml` `chat` v1.10 / `wp_coder` v1.9, and sync infra (`bin/wp-staging-sync.sh`, `infrastructure/nginx/staging.azom.no.conf`, `infrastructure/caddy/Caddyfile.staging.example`, `infrastructure/docker-compose.staging-wp.yml`). Provisioning live `staging.azom.no` + secrets + `bin/wp-staging-sync.sh --execute` remains an Oscar ops gate — [`docs/WORDPRESS_OPS.md`](docs/WORDPRESS_OPS.md) · [`docs/runbooks/wp-ops-staging-mirror.md`](docs/runbooks/wp-ops-staging-mirror.md).
- **Nordic Market Clone & Danish Localization (`azom.no -> azom.dk`):** Mock-first, fail-closed Clone-First & autonomous staging-only localization kit (`config/wp_sites.dk.example.yaml`, `infrastructure/nginx/staging.azom.dk.conf`, `bin/wp-market-clone.sh`, `bin/wp-i18n-sync.sh`, [`docs/runbooks/wp-market-launch-dk.md`](docs/runbooks/wp-market-launch-dk.md)) + Bridge **v2.3.0** `class-i18n.php` (**9** `/i18n/*` routes + `ChangeRollbackService` single/batch rollback) + expanded WooCommerce/WP CRUD & Omnibus guards + persistent `market_sync.sqlite3` (`MarketSyncMap`) + `skills/ecom_ops/i18n/` (`SiteDiscoveryEngine`, `LocalizationService`, `StagingTranslationApplier`, `StagingLocalizationVerifier`, `SiteLocalizationOrchestrator`) & `config/i18n/` (5 Danish legal HTML templates, Stage 1 deterministic + Stage 2 cross-family `i18n_qa_critic`, isolated budget cap, **7** `wp_i18n_*` tools in `TOOL_REGISTRY=119`, **2** playbooks in `PLAYBOOK_TOPICS=27`, `skills/nordic-localization/SKILL.md`, **11** CLI `i18n` subcommands + `i18n-eval`). Live `staging.azom.dk` / `azom.dk` provisioning & cutover remain Oscar/Jonatan ops gates.

## Cases quick CLI

```bash
python -m ecom_ops --mock cases poll
python -m ecom_ops --mock --null-send cases poll
python -m ecom_ops --mock cases list --status open,escalated
python -m ecom_ops --mock cases draft --id <uuid> --body "..."
python -m ecom_ops --mock cases reply --id <uuid>
python -m ecom_ops --mock cases close --id <uuid>
python -m ecom_ops --actor oscar cases shadow-report --days 7
python -m ecom_ops soak-preflight
python -m ecom_ops --actor oscar cases calibration-report --days 30
./bin/cases-poll.sh
```

Full reference: [`docs/CLI_REFERENCE.md`](docs/CLI_REFERENCE.md) · operator guide: [`docs/CASES.md`](docs/CASES.md)

## Mail CLI

```bash
python -m ecom_ops --mock mail send --to a@b.co --subject "Test" --body "Hej"
python -m ecom_ops --mock mail fetch
python -m ecom_ops status
```

## Marketing CLI (mock)

```bash
python -m ecom_ops --mock marketing digest --days 7
python -m ecom_ops --mock --actor jonatan marketing suggests build
bash bin/mock-marketing-azom.sh
```

## Web search & research CLI (mock)

```bash
python -m ecom_ops --mock search --query "WooCommerce HPOS hooks" --profile technical_docs
python -m ecom_ops --mock research start --topic "Nordisk CarPlay marknadsanalys" --depth quick --wait
python -m ecom_ops --mock research list
```

## SEO Studio CLI (mock)

```bash
python -m ecom_ops --mock --actor jonatan seo audit --site mock-shop
python -m ecom_ops --mock --actor jonatan seo audit --site mock-shop --scope media
python -m ecom_ops --mock --actor jonatan seo vendors --market no --budget 15000 --links 6 --table
python -m ecom_ops --mock --actor jonatan seo autopilot --site mock-shop --topic "Trådlös CarPlay Volvo & BMW" --market no --budget 15000 --links 6 --table
python -m ecom_ops --mock --actor jonatan seo link-pack --site mock-shop --name "NO CarPlay Q2" --market no --budget 15000 --links 6 --export md
```

## Webshop Intelligence CLI (mock)

```bash
python -m ecom_ops --mock --actor jonatan shop-intel status --site mock-shop
python -m ecom_ops --mock --actor jonatan shop-intel run --site mock-shop --mode full
python -m ecom_ops --mock --actor jonatan shop-intel query --site mock-shop --domain policies_legal
python -m ecom_ops --mock --actor jonatan shop-intel security --site mock-shop
python -m ecom_ops --mock --actor jonatan shop-intel diff --site mock-shop
python -m ecom_ops --mock --actor jonatan shop-intel context --site mock-shop --purpose support_draft
python -m ecom_ops --mock --actor jonatan shop-intel export --site mock-shop --format md
python -m ecom_ops --mock --actor oscar shop-intel schedule-set --site mock-shop --enabled --interval-hours 24
python -m ecom_ops --mock --actor agent shop-intel schedule-run --site mock-shop
```

## Missions & agent sessions CLI (mock)

```bash
python -m ecom_ops --mock --actor jonatan ops missions plan --site mock-shop --groups security plugins
python -m ecom_ops --mock --actor jonatan ops missions start --site mock-shop --groups security plugins --key local-review-1
python -m ecom_ops --mock --actor jonatan ops missions start --site mock-shop --team --goal "Granska tillägg och säkerhet" --groups security plugins --key local-team-1
python -m ecom_ops --mock --actor jonatan ops missions areas
python -m ecom_ops --mock --actor jonatan ops missions start --project --team --goal "Planera kundservice och kampanjuppföljning" --groups support orders marketing --key project-a
python -m ecom_ops --mock --actor jonatan ops missions list
python -m ecom_ops --mock --actor jonatan ops missions session start --solo --goal "Granska kundservice" --groups support --key first-session
python -m ecom_ops --mock --actor jonatan ops missions session list
```

Use a dedicated `AZOM_DATA_DIR` for local trials. `session start --worktree` (Oscar) creates a real Git branch and checkout even with `--mock`. Full reference: [`docs/CLI_REFERENCE.md`](docs/CLI_REFERENCE.md#ops-missions).

## WordPress Staging Mirror & Promotion CLI (mock)

```bash
python -m ecom_ops --mock --actor jonatan wp staging-status --id mock-shop
python -m ecom_ops --mock --actor oscar wp staging-deploy --id mock-shop --plan wr-aaaaaaaaaaaa --base-sha256 <64-hex> --work-sha256 <64-hex>
python -m ecom_ops --mock --actor jonatan wp staging-approve --id mock-shop --plan wr-aaaaaaaaaaaa --work-sha256 <64-hex> --note "Verified on staging"
python -m ecom_ops --mock --actor jonatan wp staging-reject --id mock-shop --plan wr-aaaaaaaaaaaa --work-sha256 <64-hex> --note "Needs adjustment"
python -m ecom_ops --mock --actor oscar wp promote --id mock-shop --plan wr-aaaaaaaaaaaa --base-sha256 <64-hex> --work-sha256 <64-hex>
```

## Danish Localization (`i18n`) CLI (mock)

```bash
python -m ecom_ops --mock i18n-eval
python -m ecom_ops --mock --actor jonatan i18n discover --source-site mock-shop --target-site mock-staging --mode full
python -m ecom_ops --mock --actor agent i18n plan --source-site mock-shop --target-site mock-staging --mode full --items-json '[{"entity_type":"product","source_entity_id":501,"field_path":"name","context":{"content_kind":"product_title"},"source_text":"Trådløs CarPlay Skjerm"}]'
python -m ecom_ops --mock --actor agent i18n run --job i18n-aaaaaaaaaaaa
python -m ecom_ops --mock --actor oscar i18n apply-staging --site mock-staging --job i18n-aaaaaaaaaaaa
python -m ecom_ops --mock --actor jonatan i18n verify-staging --site mock-staging --source-site mock-shop
python -m ecom_ops --mock --actor oscar i18n orchestrate --source-site mock-shop --target-site mock-staging --mode full --apply-staging --max-waves 3
python -m ecom_ops --mock --actor jonatan i18n status --job i18n-aaaaaaaaaaaa
python -m ecom_ops --mock --actor jonatan i18n budget
```

DK launch runbook (Swedish): [`docs/runbooks/wp-market-launch-dk.md`](docs/runbooks/wp-market-launch-dk.md)

## Telegram / Messenger env (prod)

```bash
TELEGRAM_BOT_TOKEN=...
TELEGRAM_ALLOWED_CHAT_IDS=...          # empty in live = fail-closed (deny all)
TELEGRAM_ACTOR_MAP=chat:jonatan,...    # empty in live = deny; unmapped denied when map set
MESSENGER_PAGE_ACCESS_TOKEN=...
MESSENGER_APP_SECRET=...
MESSENGER_VERIFY_TOKEN=...
MESSENGER_ALLOWED_PSIDS=...            # Jonatan PSID only in prod; empty = fail-closed
MESSENGER_ACTOR_MAP=psid:jonatan,...   # empty in live = deny
```

Messenger runs on the **dashboard** webhook (no separate systemd unit). Telegram uses `azom-bot.service`.

## Prod paths (Ubuntu systemd)

- Code: `/opt/azom-agent`
- Data: `/var/lib/azom`
- Logs: `/var/log/azom`
- Env: `/opt/azom-agent/.env` (`AZOM_USE_MOCK=0`)
- Docker data (compose): `/app/.azom-data` — see [`docs/DOCKER_CONFIG_OVERLAY.md`](docs/DOCKER_CONFIG_OVERLAY.md)

## Status (code vs goals)

- **Shipped:** Path B + Path B2 + Sprint A/B/C + SB5 + V2.1 + V2.2 + V2.3 + Shadow Live Ledger + Marketing Google (mock-first)
- **Ops next:** Oscar A1 live soak — [`docs/PILOT_OPS.md`](docs/PILOT_OPS.md) (agents must not mark done)
- **Maturity scores:** [`docs/MATURITY.md`](docs/MATURITY.md) — code vs ops snapshot. [`docs/CURRENT_STATE.md`](docs/CURRENT_STATE.md) wins if they disagree. Do not load this before every edit.
- **Mock soft-soak:** `bash bin/mock-soak-azom.sh` · `python -m ecom_ops classify-eval` · `python -m ecom_ops kpis`
- **FU9 auto-send:** rails only — see [`docs/CASES.md`](docs/CASES.md) (**do not wire** without Oscar written enable + soak preconditions)
- **NO/DK mailboxes:** remain `enabled: false` until Oscar + credentials
- **Out of scope:** multi-tenant SaaS, FAQ/KB, default-on auto-send, Meta/TikTok ads, default-on Ads mutate, managed WordPress hosting, autonomous WordPress updates or restores

## V2.1 Woo/WordPress (pointer)

See [`docs/WOO_WORDPRESS.md`](docs/WOO_WORDPRESS.md) for shipment trackings, multi-site `domain=`, WordPress client, retries, webhooks, pagination, probes.

WordPress site operations (Phase 1 mock health, Phase 2 local mock backup and staging drill, typed theme/plugin file edit): [`docs/WORDPRESS_OPS.md`](docs/WORDPRESS_OPS.md). The file edit is not a general shell. Chat may propose a named theme or plugin diff with a base hash and a result hash. That plan is review data. Live SSH stays off unless mock mode is off and `AZOM_WP_FILES_SSH=1`. Production restore stays refused. Do not contact customer sites or enable updates from that surface.
