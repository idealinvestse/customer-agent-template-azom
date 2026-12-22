# Developer guide

**Purpose:** How to set up, run, test, and change this repository without inventing capabilities or weakening safety.  
**Audience:** Developers and coding agents.  
**Read this first:** [`CURRENT_STATE.md`](CURRENT_STATE.md), [`DOC_STYLE.md`](DOC_STYLE.md), [`AGENTS.md`](../AGENTS.md).

**What you get:** The whole product on your machine with `AZOM_USE_MOCK=1`: cases, dashboard, bots, marketing fixtures, and WordPress review, without calling the shop. CI is ruff plus coverage at or above 70%. What the product is for: [`FUNKTIONER.md`](FUNKTIONER.md).

## Glossary

| Term | Meaning |
|------|---------|
| **Mock mode** | `AZOM_USE_MOCK=1` — no real Woo/mail/Telegram/OpenRouter network; safe local default. |
| **Live mode** | `AZOM_USE_MOCK=0` — real credentials required; production posture. |
| **Package root** | Importable Python package at `skills/ecom_ops/` (module name `ecom_ops`). |
| **Skill card** | Metadata for agent hosts at `skills/ecom-ops/SKILL.md` (hyphen in folder name). |

## Repository layout

| Path | Role |
|------|------|
| `skills/ecom_ops/` | Importable `ecom_ops` package (`actions`, `cases`, `bot`, `integrations`, `model_router`, `wp_ops`, `seo`, `shop_intel`, `research`, `marketing`, `cli`) |
| `skills/*/SKILL.md` | **16** skill cards loaded progressively by `skills/ecom_ops/skill_loader.py` (primary: `skills/ecom-ops/SKILL.md`) |
| `wordpress-plugin/` | Companion Bridge `azom-ops-bridge` **v2.2.0** (`schema_version: 2`, 43 route paths / 47 handlers, 12 PHP files) + `azom-staging-guard` **v1.0.0** MU-plugin |
| `infrastructure/dashboard/` | Flask dashboard (**166** routes) + webhooks + Oscar probes + compiled `static/` assets (`templates/` uses `_ui.html` / `_icons.html` / `error.html`) |
| `infrastructure/dashboard/frontend/` | Build-time-only Tailwind CSS v4 + `@alpinejs/csp` + Fontsource pipeline (not used at runtime) |
| `infrastructure/systemd/` | Unit files for Ubuntu install |
| `infrastructure/docker-compose.prod.yml` | Production Docker compose |
| `config/` | YAML/JSON config (read-only in Docker) |
| `bin/` | Install, start, poll, soak helper scripts |
| `tests/` | pytest suite + fixtures |
| `docs/` | Living documentation (this tree) |
| `.env.example` | Env var contract — copy to `.env` for local work |

## Prerequisites

1. Python **3.11+**
2. Git
3. On Windows: PowerShell is fine for most commands; use Git Bash or WSL for `bash bin/*.sh` scripts when needed.
4. Do **not** put real production secrets in the repo or in commits.

## Local setup (mock-first)

```bash
# cwd: repository root
python -m pip install -r requirements-dev.txt
python -m pip install -e .

# Linux/macOS
export AZOM_USE_MOCK=1
export AZOM_CONFIG_DIR=./config
export AZOM_DATA_DIR=./.azom-data

# Windows PowerShell
# $env:AZOM_USE_MOCK="1"
# $env:AZOM_CONFIG_DIR="./config"
# $env:AZOM_DATA_DIR="./.azom-data"

python -m ecom_ops version
# expect: package version string / JSON including 3.0.0

python -m ecom_ops status
# expect: mock flags and config paths; no network required
```

Optional: copy `.env.example` to `.env` and keep `AZOM_USE_MOCK=1`.

The WordPress review checks use `php -l` only when PHP is on `PATH`; it parses files and does not execute them. `bin/fetch-wp-runtime.py` can place pinned PHP 8.3.37 and WordPress 7.1.5 outside the repo on Windows. That directory is not added to `PATH`, and it is not the review sandbox. WPCS, Plugin Check, PHPUnit, asset lint, egress, WordPress runtime, and browser preview require isolated runtimes and are expected to report `unavailable` until those runtimes are installed and integrated. Do not treat a missing tool as a pass.

### Smoke commands (mock)

```bash
python -m ecom_ops --mock order-status --order-id 1001 --status completed
python -m ecom_ops --mock mail fetch
python -m ecom_ops --mock cases poll
python -m ecom_ops --mock --null-send cases poll
python -m ecom_ops --mock support --message "Var är order 1001?"
python -m ecom_ops --mock marketing digest --days 7
python -m ecom_ops --mock search --query "WooCommerce HPOS hooks" --profile technical_docs
python -m ecom_ops --mock research start --topic "Nordisk CarPlay marknadsanalys" --depth quick --wait
python -m ecom_ops classify-eval
python -m ecom_ops kpis --days 7
bash bin/mock-soak-azom.sh
bash bin/mock-marketing-azom.sh
# expect: scripts and CLI exit 0; cases/mail use in-memory or local mock stores
```

Dashboard (local):

```bash
./bin/start-dashboard.sh
# expect: Flask on 127.0.0.1:8080
# mock Basic Auth passwords: jonatan / oscar  (ONLY when AZOM_USE_MOCK=1)
```

Dashboard frontend build (Node is build-time only — zero Node required at runtime/Docker/systemd; run only when changing `infrastructure/dashboard/templates/` or `infrastructure/dashboard/frontend/src/input.css`):

```bash
# cwd: repository root
npm --prefix infrastructure/dashboard/frontend install
npm --prefix infrastructure/dashboard/frontend run build
# expect: syncs alpine-csp.min.js + 24 woff2 font files and compiles infrastructure/dashboard/static/css/dashboard.css
```

Bot (needs token only for real Telegram; mock paths covered by tests):

```bash
python -m ecom_ops.bot
```

## Tests and CI

```bash
pytest
# CI also runs Ruff and enforces coverage fail_under 70 (see pyproject.toml)

bash tests/test_spinup.sh
# optional spinup smoke
```

### Offline orchestration checks

Use the mock setup above. These tests cover turn deadlines, interrupted deliveries, role changes, duplicate tool calls, correction handling and verification after edits.

```bash
python -m ecom_ops --mock --actor jonatan ops missions start --site mock-shop --team --goal "Granska tillägg och säkerhetskopior"
python -m ecom_ops --mock --actor jonatan ops missions start --project --team --goal "Prioritera support och marknadsföring"
python -m pytest -q tests/test_project_orchestration.py tests/test_project_dialogue.py tests/test_project_operations.py tests/test_project_platforms.py tests/test_project_engineering.py tests/test_dashboard_project_missions.py
python -m pytest -q tests/test_team_runtime.py tests/test_team_driver.py tests/test_team_channels.py tests/test_dashboard_team.py
python -m pytest -q tests/test_mission_runtime.py tests/test_mission_specialists.py tests/test_bot_missions.py tests/test_dashboard_missions.py
python -m pytest -q tests/test_read_orchestration.py tests/wp/test_loop_progress_orchestration.py tests/test_telegram_orchestration.py tests/test_messenger_orchestration.py
python -m ecom_ops --mock ops status --json
```

[Team runtime tests](../tests/test_team_runtime.py) use the real SQLite scheduler and router with synthetic transports. They exercise nested delegation, reviewer-initiated investigations, revision, disagreement, distinct model identities, cancellation, crash recovery and shared call limits. [Dialogue tests](../tests/test_project_dialogue.py) also cover reciprocal questions, isolated replies, invalid recipients, restart and failed review dependencies. The CLI smoke test uses a deterministic offline simulation. Neither test establishes live provider availability. Local live checks on this working tree used OpenRouter after ChatGPT and xAI routes failed; keep those failures visible.

For the [session, workspace and review tests](SYSTEM_OVERVIEW.md#independent-agent-sessions), run from the project root with local Git installed and mock mode enabled.

```bash
python -m pytest -q tests/test_agent_sessions.py tests/test_agent_workspaces.py tests/test_dashboard_agent_sessions.py tests/test_session_channels.py tests/test_artifact_review.py
```

The tests run against temporary synthetic repositories, inert model transports, Flask test clients and temporary SQLite databases. They verify direct answers, fresh evidence, independent child lifetimes, simultaneous sends, scoping, Git recovery, refusal to discard edits, private excerpts, review generation conflicts and exclusive checkout export. No user checkout, provider token or remote is needed.

To extend [project missions](SYSTEM_OVERVIEW.md#project-missions), register a `Capability` with a stable key, Swedish label, required permissions and a reader in the domain's `CAPABILITIES` tuple. Keep readers bounded and read-only. Add deterministic simulation coverage and test missing, malformed, unauthorized and private data. A new area needs no separate scheduler, chat session or model provider.

For a local configuration microbenchmark, run the following Python from the repository root in an isolated process. It compares identical lookups with and without reuse of parsed YAML. Both paths read the file. The numbers exclude provider latency, model quality and delivery time.

```python
from statistics import median
from time import perf_counter
from ecom_ops import agent_loop_controller as controller

for lookup, key in [(controller.get_tool_timeout, "wp_preview_page"), (controller.get_loop_profile, "wp_file")]:
    expected = lookup(key)
    samples = [[], []]
    for trial in range(5):
        for cached in (trial % 2, 1 - trial % 2):
            lookup(key)
            start = perf_counter()
            for _ in range(30):
                if not cached:
                    controller._parse_config.cache_clear()
                result = lookup(key)
                assert result == expected
            samples[cached].append((perf_counter() - start) * 1000 / 30)
    cold, warm = map(median, samples)
    print(lookup.__name__, f"{cold:.3f} ms uncached, {warm:.3f} ms cached, {cold/warm:.1f}x")
```

### Offline verification for coding jobs

1. Complete [local setup](#local-setup-mock-first). For visual checks, install a system copy of Chrome, Chromium or Edge and run the worker as an unprivileged user with the Chromium sandbox available. Install Playwright in the worker's Python environment before going offline.

   ```bash
   # From the repository root with AZOM_USE_MOCK=1
   python -m pip install -e '.[visual]'
   ```

   Expect pip to install the Python package. The [browser verifier](../skills/ecom_ops/orchestration/browser_check.py) locates the system browser separately. It serves only selected static files in fresh offline contexts at 1280×800 and 390×844. Inspect the PNGs for design issues beyond the automated checks for overflow, blank views, missing assets, blocked requests and script errors.

2. Choose a [command runner](../skills/ecom_ops/orchestration/command_box.py). Python `-m py_compile` and Node.js `--check` use fixed local syntax parsers. Other commands require a disposable Linux sandbox with Python 3, `libseccomp.so.2` (Ubuntu package `libseccomp2`) and the tools under test already installed.

   - On Linux, set `AZOM_AGENT_BWRAP=/usr/bin/bwrap` for a trusted, non-setuid Bubblewrap install with unprivileged user namespaces available. This setting takes precedence.
   - For local Docker, set `AZOM_AGENT_COMMAND_IMAGE` to a preloaded Linux image pinned by SHA-256 digest. Include `/usr/bin/env` and omit declared volumes. The runner never pulls images.

   Both sandboxes drop all capabilities, block socket creation and discard writes after each command. A missing sandbox returns `unavailable`. Jobs accept up to 32 files totaling 1 MiB, with 256 KiB per file. Each command or browser check gets up to 45 seconds. Combined command output is capped at 128 KiB.

3. Run the synthetic tests from the repository root. Mock mode still runs local verification.

   ```bash
   export AZOM_USE_MOCK=1
   # Optional on Linux with the trusted installation above
   # export AZOM_TEST_AGENT_BWRAP=/usr/bin/bwrap
   python -m pytest -q -rs tests/test_agent_browser_check.py tests/test_agent_command_box.py tests/test_agent_code_files.py tests/test_agent_coding.py
   ```

   Dynamic web-app checks are covered by `tests/test_agent_app_box.py` and `tests/test_agent_web_runtimes.py`. The protocol and planning tests run anywhere. The container, Chrome and end-to-end tests opt in with `AZOM_TEST_AGENT_DOCKER_IMAGE` (a local image pinned by SHA-256 digest) and, for a private daemon, `AZOM_TEST_AGENT_DOCKER_SOCKET`. They need Linux or WSL, a non-root user who can reach the socket, Playwright and a system Chromium. They also assert that no `azom.app` container remains afterwards.

   ```bash
   AZOM_TEST_AGENT_DOCKER_IMAGE=sha256:<64-hex> python -m pytest -q -rs tests/test_agent_app_box.py tests/test_agent_web_runtimes.py
   # Only for a pinned image that includes Node in addition to Python and libseccomp
   AZOM_TEST_AGENT_DOCKER_IMAGE=sha256:<64-hex> AZOM_TEST_AGENT_NODE=1 python -m pytest -q -rs tests/test_agent_web_runtimes.py
   ```

   [Dynamic checks](CLI_REFERENCE.md#dynamic-browser-journeys) use the image's Python 3 and `libseccomp.so.2` for the broker and supervisor. For JavaScript, the image also needs a Node executable with native Fetch APIs. Node runs with native add-ons and JIT compilation disabled. It has a 96 MiB old-space limit and a 1 GiB virtual address allowance to accommodate V8 reservations. Physical memory is limited to 384 MiB for the entire container. Docker does not install packages or pull images during a job.

   Expect passing tests and explicit skip reasons. Real browser tests skip without Playwright, Pillow or a detected browser, or when running as root. The Node.js test skips without Node.js. The real Bubblewrap test requires Linux and `AZOM_TEST_AGENT_BWRAP`. The executable permissions test runs only on Linux, and the FIFO test skips on Windows. Most Docker tests simulate the CLI. The opt-in tests above use a real daemon.

4. Test the scheduler, queue, child results, Git catalog, multiple repositories, coding team and rollback with synthetic fixtures.

   ```bash
   python -m pytest -q -rs tests/test_agent_session_queue.py tests/test_agent_clarifications.py tests/test_agent_handoffs.py tests/test_agent_code_scout.py tests/test_agent_repositories.py tests/test_agent_file_catalog.py tests/test_agent_code_team.py tests/test_agent_code_checkpoints.py tests/test_agent_local_models.py
   ```

   The real model tests require a separate opt-in. First prepare the [two local model sockets](MODEL_ROUTER.md#local-inference-for-synthetic-sessions) and the image and browser above. Confirm the test daemon has no unrelated Azom test containers. Use a private test daemon and a non-root account. Keep the application and test flags separate.

   ```bash
   export AZOM_USE_MOCK=1
   export AZOM_TEST_AGENT_LOCAL_MODELS="$AZOM_AGENT_LOCAL_MODELS"
   python -m pytest -q -rs tests/test_agent_local_models.py -k "real_local_team or real_local_model_asks"
   ```

   Check that the lead waits for an operator preference and resumes the same session. The source selection test asks a model to locate a price calculation in three modules and run the Docker check before and after the edit. Also check for a reviewed project artifact, a successful API and DOM assertion at both widths, a different reviewer model, byte-exact undo and no remaining test container. These tests use temporary Git repositories and synthetic inputs. They require no cloud credentials. Small models can reject a task or return an invalid decision. A schema-conforming response alone does not establish correctness.

5. With a [separate local image model](MODEL_ROUTER.md#local-image-assessment) in the same pool, verify the final screenshots at both widths. Pin the same Node-capable Docker image as above. The three-model test requires independent editor, reviewer and image model identities.

   ```bash
   export AZOM_TEST_AGENT_VISION_MODELS="$AZOM_AGENT_LOCAL_MODELS"
   export AZOM_TEST_AGENT_NODE=1
   python -m pytest -q -rs tests/test_agent_local_models.py -k 'real_local_vision or real_three_models'
   ```

   The ASGI test first shows a wrong button color only on mobile. Check that the job fails at that width, then passes at both widths with the corrected input. The JavaScript test requires the coding agent to repair a wrong background color, pass the visual checks and the separate code review, and restore the original CSS through the checkpoint.

6. To test two different editor models, prepare a separate pool with two `coder` entries and a third model with the `reviewer` role. The test needs the pinned Docker image above. Use synthetic data and separate Unix sockets.

   ```bash
   export AZOM_TEST_AGENT_DISTINCT_MODELS="$AZOM_AGENT_LOCAL_MODELS"
   python -m pytest -q -rs tests/test_agent_local_models.py -k real_different_editor
   ```

   The editors work in separate repositories. Their changes must pass a single shared read-only check, independent review and undo. See [coding turns](MODEL_ROUTER.md#coding-turns) for model selection.

### Do / Do not for agents changing code

**Do:**

- Read [`CURRENT_STATE.md`](CURRENT_STATE.md) and the living doc for the surface you touch before coding.
- Prefer mock-mode tests; add fixtures under `tests/fixtures/` when classifying or drafting.
- Keep human-approve invariants: no silent customer mail; no auto-send wire without Oscar written enable + FU9 gates.
- Fix real build/test failures; keep coverage ≥ 70%.

**Do not:**

- Weaken or delete tests to make CI green.
- Commit `.env`, OAuth tokens, `AZOM_DATA_DIR/model_oauth/`, or `secrets.env`.
- Enable NO/DK mailboxes or `auto_send_enabled` without Oscar authorization.
- Invent Woo/WP/dashboard capabilities that are not in code.
- Expand into parked scope (multi-tenant SaaS, FAQ/KB, Meta ads, default-on auto-send / Ads mutate).

## Where to change what

| Goal | Start here |
|------|------------|
| CLI commands | `skills/ecom_ops/cli.py` — also update [`CLI_REFERENCE.md`](CLI_REFERENCE.md) |
| Cases poll / approve | `skills/ecom_ops/cases/` — poll in `ingest.py`, drafts in `drafting.py`, send in `approve.py`; `service.py` is the facade |
| Customer profile | `config/profile.yaml` + `skills/ecom_ops/profile.py` — [`TEMPLATE_GUIDE.md`](TEMPLATE_GUIDE.md) |
| Null-send / shadow ledger | `skills/ecom_ops/runtime_profile.py`, `cases/shadow_report.py`, `cases/auto_send.py` |
| Suggest / auto-send rails | `skills/ecom_ops/cases/suggest.py`, `auto_send.py`, `config/cases_ai.yaml` |
| Model router / ChatGPT OAuth | `skills/ecom_ops/model_router/`, facade `skills/ecom_ops/llm.py` — [`MODEL_ROUTER.md`](MODEL_ROUTER.md) |
| Web search & Deep Research | `skills/ecom_ops/integrations/search/`, `skills/ecom_ops/research/`, `config/research.yaml` — [`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md) |
| WordPress site ops & staging mirror | `skills/ecom_ops/wp_ops/`, `config/wp_sites.yaml`, `wordpress-plugin/` — [`WORDPRESS_OPS.md`](WORDPRESS_OPS.md) · [`WP_LIVE_BRIDGE_ARCHITECTURE.md`](WP_LIVE_BRIDGE_ARCHITECTURE.md) |
| SEO Studio (SE / NO / DK) | `skills/ecom_ops/seo/`, `skills/ecom_ops/integrations/gsc.py` — [`SEO_STUDIO.md`](SEO_STUDIO.md) |
| Webshop Intelligence (`shop_intel`) | `skills/ecom_ops/shop_intel/`, `config/shop_intel.yaml` — [`SHOP_INTEL.md`](SHOP_INTEL.md) |
| Runtime housekeeping & health | `skills/ecom_ops/ops_gc.py`, `skills/ecom_ops/runtime_health.py` |
| Marketing Ads+GA4 | `skills/ecom_ops/actions/marketing.py`, `skills/ecom_ops/marketing/`, `config/marketing.yaml` — [`MARKETING_GOOGLE.md`](MARKETING_GOOGLE.md) |
| Telegram / Messenger brain | `skills/ecom_ops/bot/` |
| Woo / WP clients | `skills/ecom_ops/integrations/woocommerce.py`, `wordpress.py`, `webhooks.py` |
| Mail providers | `skills/ecom_ops/integrations/mail*` |
| Parallel store missions | `skills/ecom_ops/orchestration/`, `skills/ecom_ops/bot/mission_handlers.py`, `infrastructure/dashboard/mission_routes.py` and [CLI examples](CLI_REFERENCE.md#ops-missions) |
| Dashboard routes / probes | `infrastructure/dashboard/` (`app.py` factory + `*_routes.py`; probes are Oscar UI, not CLI) |
| Dashboard UI / CSS / JS | `infrastructure/dashboard/templates/` (`base.html`, `_ui.html`, `_icons.html`, `error.html`), `infrastructure/dashboard/static/js/dashboard.js`, and `infrastructure/dashboard/frontend/src/input.css` (rebuild CSS via `npm --prefix infrastructure/dashboard/frontend run build`) |
| RBAC | `config/rbac.yaml` + `skills/ecom_ops/rbac.py` (`limits.yaml` jonatan_role is display-only) |
| Agent voice and chat prompt | `SOUL.md` + versioned `config/prompts.yaml` (`chat`) + fixed runtime policy and `WP_TOOL_GUIDE` in `skills/ecom_ops/bot/chat_agent.py`; Oscar edits the registry at `/oscar/behavior`. |

## Production target (context only)

- Ubuntu 26 primary / 24.04 supported on Hetzner CX22/CPX21.
- Systemd production paths: code `/opt/azom-agent`, data `/var/lib/azom` (`AZOM_DATA_DIR`), logs `/var/log/azom`, env `/opt/azom-agent/.env`.
- Docker compose production path: data volume `/app/.azom-data`, image tag `azom-agent:3.0`.
- Dashboard binds **127.0.0.1:8080** behind a TLS reverse proxy.
- Install docs: [`AUTO_INSTALL.md`](AUTO_INSTALL.md), [`DEPLOY_UBUNTU24_HETZNER.md`](DEPLOY_UBUNTU24_HETZNER.md), [`DOCKER_CONFIG_OVERLAY.md`](DOCKER_CONFIG_OVERLAY.md).
- Ops day-to-day: [`PILOT_OPS.md`](PILOT_OPS.md) (Swedish).

## Escalation while developing

Escalate to **Oscar** (ticket / human) when you hit: critical security issues, required code-edit on prod host, unsafe SSH, secrets/OAuth/probe failures that need credential changes, or any request to wire auto-send.

## Build-agent checklist (absorbed from former Grok build prompt)

1. Fetch and read living docs + code; do not invent features.
2. Reproduce with mock CLI/tests first.
3. Implement the smallest correct change.
4. Run `pytest` (and Ruff if you touch style-sensitive files).
5. Update living docs if behavior or CLI changed.
6. Never commit secrets.

## Related

- CLI: [`CLI_REFERENCE.md`](CLI_REFERENCE.md)
- Architecture: [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md)
- Woo/WP content & site ops: [`WOO_WORDPRESS.md`](WOO_WORDPRESS.md) · [`WORDPRESS_OPS.md`](WORDPRESS_OPS.md) · [`WP_LIVE_BRIDGE_ARCHITECTURE.md`](WP_LIVE_BRIDGE_ARCHITECTURE.md)
- SEO Studio & Shop Intel: [`SEO_STUDIO.md`](SEO_STUDIO.md) · [`SHOP_INTEL.md`](SHOP_INTEL.md)
- Cases safety: [`CASES.md`](CASES.md)
- Model router & Web search/research: [`MODEL_ROUTER.md`](MODEL_ROUTER.md) · [`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md)
