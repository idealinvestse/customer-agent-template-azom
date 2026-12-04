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
