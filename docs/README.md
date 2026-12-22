# Documentation index

**Purpose:** Canonical entry points, full living-doc inventory (73 files), and coverage map for AzomOps-Agent v3.0.0.  
**Audience:** Everyone (operators, Oscar, Jonatan, developers, coding agents).  
**Read this first:** [`CURRENT_STATE.md`](CURRENT_STATE.md) for what is true now; [`DOC_STYLE.md`](DOC_STYLE.md) before editing docs; [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md) for the full architecture atlas.

Language split: **Swedish** = ops/pilot/runbooks · **English** = agents/dev/architecture. See [`DOC_STYLE.md`](DOC_STYLE.md).

Product story for humans (Swedish): [`FUNKTIONER.md`](FUNKTIONER.md). GitHub landing: [`../README.md`](../README.md).

## Glossary

| Term | Meaning |
|------|---------|
| **Living doc** | Maintained Markdown contract in root, `docs/`, `docs/runbooks/`, `skills/*/SKILL.md`, or `wordpress-plugin/azom-ops-bridge/README.md` (`72` files total). |
| **Coverage matrix** | Mapping from each product/ops surface to its single primary living doc. |
| **Skill card** | Structured `SKILL.md` loaded progressively at runtime via `skills/ecom_ops/skill_loader.py` (`16` total). |
| **Historical snapshot** | Point-in-time audit or upgrade report (for example `TOOLCHAIN_AUDIT_REPORT.md` or `openclaw-upgrade-report.md`); `CURRENT_STATE.md` always governs live v3.0.0 counts. |

## Ops & Runbooks (Swedish)

| Doc | Audience | Topic |
|-----|----------|--------|
| [`FUNKTIONER.md`](FUNKTIONER.md) | Oscar / Jonatan / GitHub | What 3.0.0 does and how the pieces fit |
| [`PILOT_OPS.md`](PILOT_OPS.md) | Oscar / Jonatan | Daily drift, dashboard, **live soak**, runbooks |
| [`CASES.md`](CASES.md) | Support ops | Cases 2.0 + Path B + **FU9 auto-send gates** |
| [`MAIL_PROVIDERS.md`](MAIL_PROVIDERS.md) | Oscar / ops | Gmail/Outlook/Graph/IMAP/POP3 setup |
| [`MESSENGER_OPENCLAW.md`](MESSENGER_OPENCLAW.md) | Ops | Meta Messenger daily driver |
| [`TELEGRAM_OPENCLAW.md`](TELEGRAM_OPENCLAW.md) | Ops | Telegram backup bot |
| [`V2_OAUTH_GMAIL.md`](V2_OAUTH_GMAIL.md) | Setup | Gmail browser OAuth |
| [`AUTO_INSTALL.md`](AUTO_INSTALL.md) | Ops | One-shot Ubuntu install |
| [`DEPLOY_UBUNTU24_HETZNER.md`](DEPLOY_UBUNTU24_HETZNER.md) | Ops | Hetzner sizing & deploy |
| [`DOCKER_CONFIG_OVERLAY.md`](DOCKER_CONFIG_OVERLAY.md) | Ops | Config ro vs data rw (`/app/.azom-data`) |
| [`COMPLIANCE.md`](COMPLIANCE.md) | Oscar | GDPR / retention / DPIA gaps |
| [`memory-hygiene.md`](memory-hygiene.md) | Agents / Oscar | What memory may keep |
| [`memory-cleanup-proposals.md`](memory-cleanup-proposals.md) | Oscar | Pending memory cleanup proposals (not executed) |
| [`openclaw-md-inventory.md`](openclaw-md-inventory.md) | Agents | Markdown inventory for the local OpenClaw upgrade |
| [`openclaw-upgrade-report.md`](openclaw-upgrade-report.md) | Oscar | Point-in-time local OpenClaw upgrade report |

### Runbooks (`docs/runbooks/`, Swedish — 18 operational runbooks + index)

| Runbook | Audience | Incident / Procedure |
|---------|----------|----------------------|
| [`runbooks/README.md`](runbooks/README.md) | Oscar / Ops | Runbook index, severity triage & quick links |
| [`runbooks/cases-db-corrupt.md`](runbooks/cases-db-corrupt.md) | Oscar / Ops | `cases.db` SQLite corruption / WAL recovery |
| [`runbooks/dashboard-rate-limited.md`](runbooks/dashboard-rate-limited.md) | Oscar / Ops | Dashboard Basic Auth rate-limit lockout |
| [`runbooks/gmail-oauth-revoked.md`](runbooks/gmail-oauth-revoked.md) | Oscar / Ops | Gmail OAuth token expired or revoked |
| [`runbooks/mail-poll-stuck.md`](runbooks/mail-poll-stuck.md) | Oscar / Ops | `azom-cases-poll.timer` stalled or failing |
| [`runbooks/openrouter-budget-exhausted.md`](runbooks/openrouter-budget-exhausted.md) | Oscar / Ops | OpenRouter USD 100 cap reached |
| [`runbooks/woo-webhook-disabled.md`](runbooks/woo-webhook-disabled.md) | Oscar / Ops | WooCommerce HMAC webhook disabled/failing |
| [`runbooks/model-oauth.md`](runbooks/model-oauth.md) | Oscar | ChatGPT / xAI / OpenRouter model routes & OAuth |
| [`runbooks/openclaw-upgrade.md`](runbooks/openclaw-upgrade.md) | Oscar | Local OpenClaw client upgrade |
| [`runbooks/gateway-recovery.md`](runbooks/gateway-recovery.md) | Oscar | OpenClaw Gateway will not start |
| [`runbooks/secret-leak-response.md`](runbooks/secret-leak-response.md) | Oscar | Token or key exposure response |
| [`runbooks/ubuntu26-hetzner-deploy.md`](runbooks/ubuntu26-hetzner-deploy.md) | Oscar / Ops | Ubuntu 26.x / 24.04 Hetzner deployment |
| [`runbooks/wp-ops-backup.md`](runbooks/wp-ops-backup.md) | Oscar / Ops | WordPress mock backup manifest & restore drill |
| [`runbooks/wp-ops-files.md`](runbooks/wp-ops-files.md) | Oscar / Ops | WordPress read-only SFTP & file edit guardrails |
| [`runbooks/wp-ops-read-pilot.md`](runbooks/wp-ops-read-pilot.md) | Oscar | WordPress read-only pilot checklist |
| [`runbooks/wp-ops-bridge-and-deploy.md`](runbooks/wp-ops-bridge-and-deploy.md) | Oscar / Ops | `azom-ops-bridge` v2.2.0 setup, deploy SFTP & Change Vault rollback |
| [`runbooks/wp-ops-plugin-lifecycle.md`](runbooks/wp-ops-plugin-lifecycle.md) | Oscar / Ops | Plugin updates, auto-update policies, WSOD quarantine & MU-plugins |
| [`runbooks/wp-ops-staging-mirror.md`](runbooks/wp-ops-staging-mirror.md) | Oscar / Jonatan | Staging mirror (`staging.azom.no`), `bin/wp-staging-sync.sh` & 4-stage promotion |
| [`runbooks/deploy-rollback.md`](runbooks/deploy-rollback.md) | Oscar | `bin/deploy.sh` dry-run-first release, rollback & `bin/restore-azom-data.sh` |

## Agents, architecture & developers (English unless noted)

| Doc | Audience | Topic |
|-----|----------|--------|
| [`../README.md`](../README.md) | Everyone | Project intro + Swedish quick start |
| [`../AGENTS.md`](../AGENTS.md) | Coding agents | Always-read operating notes & constraints |
| [`../SOUL.md`](../SOUL.md) | OpenClaw / LLM | Voice + hard HITL constraints (Swedish prose) |
| [`CURRENT_STATE.md`](CURRENT_STATE.md) | Agents / eng | Version **3.0.0**, verified counts, shipped, blockers |
| [`MATURITY.md`](MATURITY.md) | Agents / eng | Code vs ops maturity scores (snapshot; not a soak sign-off) |
| [`DOC_STYLE.md`](DOC_STYLE.md) | Authors / agents | How to write docs |
| [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md) | Everyone | Visual architecture atlas, component dependencies & security boundaries |
| [`DEVELOPER_GUIDE.md`](DEVELOPER_GUIDE.md) | Developers | Setup, mock mode, tests, contributing |
| [`TEMPLATE_GUIDE.md`](TEMPLATE_GUIDE.md) | Developers | Instantiate this repo for a new single-tenant customer |
| [`CLI_REFERENCE.md`](CLI_REFERENCE.md) | Developers | Full `python -m ecom_ops` CLI & `launcher` reference |
| [`WOO_WORDPRESS.md`](WOO_WORDPRESS.md) | Developers | Woo/WP V2.1 content & store API capabilities |
| [`WORDPRESS_OPS.md`](WORDPRESS_OPS.md) | Developers | WordPress site ops, staging mirror promotion, workspaces, sandbox & SSH |
| [`WP_LIVE_BRIDGE_ARCHITECTURE.md`](WP_LIVE_BRIDGE_ARCHITECTURE.md) | Developers / Oscar | Companion Bridge v2.2.0, `azom-staging-guard`, `*-wp-deployer` SFTP, Change Vault & rollback |
| [`../wordpress-plugin/azom-ops-bridge/README.md`](../wordpress-plugin/azom-ops-bridge/README.md) | Developers / Oscar | `azom-ops-bridge` v2.2.0 (`schema_version: 2`, 43 route paths / 47 handlers, 12 PHP files) |
| [`WP_SKILL_GUARDRAILS.md`](WP_SKILL_GUARDRAILS.md) | Coding agents | Shared budgets (`80` `TOOL_REGISTRY`, `73` `ALL_FILE_TOOLS`, `17` `WP_TOOL_NAMES`, `48` `PARALLEL_SAFE_TOOLS`), HITL gates, zero-PII rules |
| [`TOOLCHAIN_REVIEW_FRAMEWORK.md`](TOOLCHAIN_REVIEW_FRAMEWORK.md) | Coding agents / reviewers | Kanoniskt granskningsramverk (`P1`–`P8`, skala `1–5`, `P0`–`P3`, anti-patterns, Release Gates & Review Card) (SV) |
| [`TOOLCHAIN_AUDIT_REPORT.md`](TOOLCHAIN_AUDIT_REPORT.md) | Coding agents / Oscar / Jonatan | Historisk granskningsrapport (ögonblicksbild vid 81 verktyg / 22 playbooks; nuvarande v3.0.0-baslinje är `80` `TOOL_REGISTRY`-verktyg, `23` `PLAYBOOK_TOPICS`, `16` skills) (SV) |
| [`MARKETING_GOOGLE.md`](MARKETING_GOOGLE.md) | Developers / Oscar | Google Ads + GA4 mock-first HITL |
| [`SEO_STUDIO.md`](SEO_STUDIO.md) | Developers / Ops | SEO Studio (SE/NO/DK), 11 `wp_seo_*` tools, vetted link packages, Change Vault & GSC |
| [`MODEL_ROUTER.md`](MODEL_ROUTER.md) | Developers / Oscar | Model routes, **9** profiles, ChatGPT OAuth, xAI, OpenRouter |
| [`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md) | Developers / Oscar | Web search providers, **13** profiles, Deep Research worker, PII/SSRF firewall, `/research` |
| [`SHOP_INTEL.md`](SHOP_INTEL.md) | Developers / Ops | Webshop Intelligence (`shop_intel`): 7-domain learning, `si-*`/`sid-*`/`sif-*`, `/shop-intel` |

### Skill cards (`skills/*/SKILL.md` — all 16 skills)

| Skill card | Version | Purpose |
|------------|---------|---------|
| [`../skills/ecom-ops/SKILL.md`](../skills/ecom-ops/SKILL.md) | `3.0.0` | Primary ecom-ops skill card & full WordPress/store operator surface |
| [`../skills/wordpress-review/SKILL.md`](../skills/wordpress-review/SKILL.md) | `3.0.0` | Homepage & named-page source review across three evidence layers |
| [`../skills/wordpress-theme-dev/SKILL.md`](../skills/wordpress-theme-dev/SKILL.md) | `3.0.0` | Child theme / `theme.json` / template workspace editing |
| [`../skills/wordpress-plugin-dev/SKILL.md`](../skills/wordpress-plugin-dev/SKILL.md) | `3.0.0` | Custom site plugin & MU-plugin workspace scaffolding (`azom-site-*`) |
| [`../skills/wordpress-plugin-ops/SKILL.md`](../skills/wordpress-plugin-ops/SKILL.md) | `3.0.0` | Plugin updates, auto-update policies, WSOD recovery & MU-plugins |
| [`../skills/wordpress-ui-iteration/SKILL.md`](../skills/wordpress-ui-iteration/SKILL.md) | `3.0.0` | Iterative DOM inspection, live overlay preview & visual self-check |
| [`../skills/wordpress-page-builder/SKILL.md`](../skills/wordpress-page-builder/SKILL.md) | `3.0.0` | Standalone page drafts, synthetic zero-PII fixtures & HITL draft push |
| [`../skills/wordpress-seo/SKILL.md`](../skills/wordpress-seo/SKILL.md) | `3.0.0` | Nordic SEO Studio audits, batch Change Vault fixes & link packages |
| [`../skills/webshop-intelligence/SKILL.md`](../skills/webshop-intelligence/SKILL.md) | `3.0.0` | 7-domain zero-PII store learning & security drift (`shop_intel`) |
| [`../skills/web-research/SKILL.md`](../skills/web-research/SKILL.md) | `3.0.0` | Bounded web search, URL extraction & async Deep Research (`res-*`) |
| [`../skills/research-profiles/SKILL.md`](../skills/research-profiles/SKILL.md) | `3.0.0` | Selection guide across all **13** `SearchProfile`s |
| [`../skills/change-verification/SKILL.md`](../skills/change-verification/SKILL.md) | `3.0.0` | Pre-change `<clarify>` scoping before workspace mutations |
| [`../skills/azom-safe-ops/SKILL.md`](../skills/azom-safe-ops/SKILL.md) | `1.0.0` | Core Azom safety invariants (`--mock`, `--null-send`, `/cases approve`, FU9) |
| [`../skills/model-router-health/SKILL.md`](../skills/model-router-health/SKILL.md) | `1.0.0` | Model router diagnostics across all 4 `ROUTE_IDS` |
| [`../skills/oauth-incident/SKILL.md`](../skills/oauth-incident/SKILL.md) | `1.0.0` | OAuth expiry/leak incident handling & `auth.json` isolation |
| [`../skills/openclaw-upgrade/SKILL.md`](../skills/openclaw-upgrade/SKILL.md) | `1.0.0` | Safe local OpenClaw client upgrade procedure |

## Coverage matrix

Each major surface has one **primary** living doc:

| Surface | Primary doc |
|---------|-------------|
| Product story (what it does) | [`FUNKTIONER.md`](FUNKTIONER.md) |
| Current status / blockers | [`CURRENT_STATE.md`](CURRENT_STATE.md) |
| Maturity scores (code vs ops) | [`MATURITY.md`](MATURITY.md) |
| Architecture / RBAC / security | [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md) |
| Documentation rules | [`DOC_STYLE.md`](DOC_STYLE.md) |
| Local dev / CI | [`DEVELOPER_GUIDE.md`](DEVELOPER_GUIDE.md) |
| Single-tenant fork guide | [`TEMPLATE_GUIDE.md`](TEMPLATE_GUIDE.md) |
| CLI | [`CLI_REFERENCE.md`](CLI_REFERENCE.md) |
| Cases + approve + FU9 + Shadow Live Ledger | [`CASES.md`](CASES.md) |
| Pilot / soak / dashboard day-2 | [`PILOT_OPS.md`](PILOT_OPS.md) |
| Mail providers | [`MAIL_PROVIDERS.md`](MAIL_PROVIDERS.md) |
| Marketing Google (Ads+GA4) | [`MARKETING_GOOGLE.md`](MARKETING_GOOGLE.md) |
| SEO Studio (SE / NO / DK) | [`SEO_STUDIO.md`](SEO_STUDIO.md) · [`../skills/wordpress-seo/SKILL.md`](../skills/wordpress-seo/SKILL.md) |
| Model router | [`MODEL_ROUTER.md`](MODEL_ROUTER.md) · [`runbooks/model-oauth.md`](runbooks/model-oauth.md) |
| Web search & Deep Research | [`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md) |
| Missions, model teams, agent sessions & coding jobs (`orchestration`) | [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md#parallel-store-reviews) (sections 1.4 and 2.15) · [`CLI_REFERENCE.md`](CLI_REFERENCE.md#ops-missions) · [`MODEL_ROUTER.md`](MODEL_ROUTER.md#mission-teams) · [`DEVELOPER_GUIDE.md`](DEVELOPER_GUIDE.md#offline-verification-for-coding-jobs) |
| Webshop Intelligence (`shop_intel`) | [`SHOP_INTEL.md`](SHOP_INTEL.md) · [`../skills/webshop-intelligence/SKILL.md`](../skills/webshop-intelligence/SKILL.md) |
| Toolchain & skill audit | [`TOOLCHAIN_REVIEW_FRAMEWORK.md`](TOOLCHAIN_REVIEW_FRAMEWORK.md) · [`TOOLCHAIN_AUDIT_REPORT.md`](TOOLCHAIN_AUDIT_REPORT.md) · [`WP_SKILL_GUARDRAILS.md`](WP_SKILL_GUARDRAILS.md) |
| Telegram | [`TELEGRAM_OPENCLAW.md`](TELEGRAM_OPENCLAW.md) |
| Messenger | [`MESSENGER_OPENCLAW.md`](MESSENGER_OPENCLAW.md) |
| Woo / WordPress content API | [`WOO_WORDPRESS.md`](WOO_WORDPRESS.md) |
| WordPress site operations & staging mirror | [`WORDPRESS_OPS.md`](WORDPRESS_OPS.md) · [`WP_LIVE_BRIDGE_ARCHITECTURE.md`](WP_LIVE_BRIDGE_ARCHITECTURE.md) · [`runbooks/wp-ops-staging-mirror.md`](runbooks/wp-ops-staging-mirror.md) · [`../wordpress-plugin/azom-ops-bridge/README.md`](../wordpress-plugin/azom-ops-bridge/README.md) |
| Install / deploy | [`AUTO_INSTALL.md`](AUTO_INSTALL.md) · [`DEPLOY_UBUNTU24_HETZNER.md`](DEPLOY_UBUNTU24_HETZNER.md) |
| Docker overlays | [`DOCKER_CONFIG_OVERLAY.md`](DOCKER_CONFIG_OVERLAY.md) |
| Secrets / Gmail OAuth | [`V2_OAUTH_GMAIL.md`](V2_OAUTH_GMAIL.md) |
| Incidents | [`runbooks/README.md`](runbooks/README.md) |
| OpenClaw client upgrade | [`runbooks/openclaw-upgrade.md`](runbooks/openclaw-upgrade.md) · [`openclaw-upgrade-report.md`](openclaw-upgrade-report.md) · [`openclaw-md-inventory.md`](openclaw-md-inventory.md) |
| Memory hygiene & cleanup proposals | [`memory-hygiene.md`](memory-hygiene.md) · [`memory-cleanup-proposals.md`](memory-cleanup-proposals.md) |
| Compliance | [`COMPLIANCE.md`](COMPLIANCE.md) |
| Agent voice | [`../SOUL.md`](../SOUL.md) |
| Skill host entry point | [`../skills/ecom-ops/SKILL.md`](../skills/ecom-ops/SKILL.md) |

## Source of truth

When docs disagree: **`CURRENT_STATE.md` > `AGENTS.md` > code/tests > chat memory**.

Historical specs/plans/ideation/solutions were **deleted after absorption** into living docs. Do not recreate them; update the living doc for the surface instead.
