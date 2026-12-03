# Documentation index

**Purpose:** Canonical entry points and coverage map for living docs.  
**Audience:** Everyone.  
**Read this first:** [`CURRENT_STATE.md`](CURRENT_STATE.md) for what is true now; [`DOC_STYLE.md`](DOC_STYLE.md) before editing docs.

Language split: **Swedish** = ops/pilot/runbooks · **English** = agents/dev/architecture. See [`DOC_STYLE.md`](DOC_STYLE.md).

Product story for humans (Swedish): [`FUNKTIONER.md`](FUNKTIONER.md). GitHub landing: [`../README.md`](../README.md).

## Ops (Swedish)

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
| [`DOCKER_CONFIG_OVERLAY.md`](DOCKER_CONFIG_OVERLAY.md) | Ops | Config ro vs data rw |
| [`COMPLIANCE.md`](COMPLIANCE.md) | Oscar | GDPR / retention / gaps |
| [`runbooks/`](runbooks/) | Ops | Incident procedures |
| [`runbooks/model-oauth.md`](runbooks/model-oauth.md) | Oscar | ChatGPT / xAI / OpenRouter model routes |
| [`runbooks/openclaw-upgrade.md`](runbooks/openclaw-upgrade.md) | Oscar | Local OpenClaw client upgrade |
| [`runbooks/gateway-recovery.md`](runbooks/gateway-recovery.md) | Oscar | Gateway will not start |
| [`runbooks/secret-leak-response.md`](runbooks/secret-leak-response.md) | Oscar | Token or key exposure |
| [`memory-hygiene.md`](memory-hygiene.md) | Agents / Oscar | What memory may keep |
| [`openclaw-md-inventory.md`](openclaw-md-inventory.md) | Agents | Markdown inventory for this upgrade |
| [`openclaw-upgrade-report.md`](openclaw-upgrade-report.md) | Oscar | Point-in-time upgrade report |

## Agents / developers (English)

| Doc | Audience | Topic |
|-----|----------|--------|
| [`../AGENTS.md`](../AGENTS.md) | Coding agents | Always-read operating notes |
| [`../SOUL.md`](../SOUL.md) | OpenClaw / LLM | Voice + hard constraints (Swedish prose) |
| [`CURRENT_STATE.md`](CURRENT_STATE.md) | Agents / eng | Version, shipped, blockers |
| [`MATURITY.md`](MATURITY.md) | Agents / eng | Code vs ops maturity scores (snapshot; not a soak sign-off) |
| [`DOC_STYLE.md`](DOC_STYLE.md) | Authors / agents | How to write docs |
| [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md) | Everyone | Architecture map |
| [`DEVELOPER_GUIDE.md`](DEVELOPER_GUIDE.md) | Developers | Setup, mock, tests, contrib |
| [`TEMPLATE_GUIDE.md`](TEMPLATE_GUIDE.md) | Developers | Instantiate this repo for a new single-tenant customer |
| [`CLI_REFERENCE.md`](CLI_REFERENCE.md) | Developers | Full CLI |
| [`WOO_WORDPRESS.md`](WOO_WORDPRESS.md) | Developers | Woo/WP V2.1 capabilities |
| [`WORDPRESS_OPS.md`](WORDPRESS_OPS.md) | Developers | WordPress site ops, Phase 1–2 mock, typed file edit, SSH settings |
| [`WP_LIVE_BRIDGE_ARCHITECTURE.md`](WP_LIVE_BRIDGE_ARCHITECTURE.md) | Developers / Oscar | Live REST audit fixes, `azom-ops-bridge` companion plugin, `*-wp-deployer` SFTP, Change Vault & rollback |
| [`runbooks/wp-ops-bridge-and-deploy.md`](runbooks/wp-ops-bridge-and-deploy.md) | Oscar / ops | Setup `azom-ops-bridge.zip` (v2.2.0), deploy-SFTP och återställning i `/wp/<site_id>/changes` (SV) |
| [`runbooks/wp-ops-staging-mirror.md`](runbooks/wp-ops-staging-mirror.md) | Oscar / Jonatan | Staging-kopia (`staging.azom.no`), `bin/wp-staging-sync.sh`, säkerhetsspärrar & 4-stegs promotion-flöde (SV) |
| [`WP_SKILL_GUARDRAILS.md`](WP_SKILL_GUARDRAILS.md) | Coding agents | Shared budgets, HITL gates, URL/zero-PII rules for WordPress skill cards |
| [`TOOLCHAIN_REVIEW_FRAMEWORK.md`](TOOLCHAIN_REVIEW_FRAMEWORK.md) | Coding agents / reviewers | Kanoniskt granskningsramverk (`P1`–`P8`, skala `1–5`, `P0`–`P3`, anti-patterns, Release Gates & Review Card) (SV) |
| [`TOOLCHAIN_AUDIT_REPORT.md`](TOOLCHAIN_AUDIT_REPORT.md) | Coding agents / Oscar / Jonatan | Fullständig granskningsrapport för toolchains (`A`–`D`), 81 `TOOL_REGISTRY`-verktyg, 17 chattverktyg, 16 skills, 22 playbooks & åtgärdsplan (SV) |
| [`MARKETING_GOOGLE.md`](MARKETING_GOOGLE.md) | Developers / Oscar | Google Ads + GA4 mock-first HITL |
| [`MODEL_ROUTER.md`](MODEL_ROUTER.md) | Developers / Oscar | Model routes, ChatGPT OAuth, xAI, OpenRouter |
| [`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md) | Developers / Oscar | Web search providers, Deep Research worker, PII/SSRF firewall, `/research` |
| [`SHOP_INTEL.md`](SHOP_INTEL.md) | Developers / Ops | Webshop Intelligence (`shop_intel`): 7-domain learning, `si-*`/`sid-*`/`sif-*`, `/shop-intel` |
| [`../skills/ecom-ops/SKILL.md`](../skills/ecom-ops/SKILL.md) | Skill hosts | Skill card |
| [`../skills/webshop-intelligence/SKILL.md`](../skills/webshop-intelligence/SKILL.md) | Skill hosts | Webshop Intelligence (`shop_intel`) skill card |
| [`../skills/wordpress-review/SKILL.md`](../skills/wordpress-review/SKILL.md) | Skill hosts | Homepage source review, three evidence layers |
| [`../skills/wordpress-theme-dev/SKILL.md`](../skills/wordpress-theme-dev/SKILL.md) | Skill hosts | Theme workspace, no production write |
| [`../skills/wordpress-plugin-dev/SKILL.md`](../skills/wordpress-plugin-dev/SKILL.md) | Skill hosts | Site plugin workspace, third-party read-only |
| [`../README.md`](../README.md) | Everyone | Project intro + quick start |

## Coverage matrix

Each major surface has one **primary** living doc:

| Surface | Primary doc |
|---------|-------------|
| Product story (what it does) | [`FUNKTIONER.md`](FUNKTIONER.md) |
| Current status / blockers | [`CURRENT_STATE.md`](CURRENT_STATE.md) |
| Maturity scores (code vs ops) | [`MATURITY.md`](MATURITY.md) |
| Architecture / RBAC / security | [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md) |
| Local dev / CI | [`DEVELOPER_GUIDE.md`](DEVELOPER_GUIDE.md) |
| CLI | [`CLI_REFERENCE.md`](CLI_REFERENCE.md) |
| Cases + approve + FU9 + Shadow Live Ledger | [`CASES.md`](CASES.md) |
| Pilot / soak / dashboard day-2 | [`PILOT_OPS.md`](PILOT_OPS.md) |
| Mail providers | [`MAIL_PROVIDERS.md`](MAIL_PROVIDERS.md) |
| Marketing Google (Ads+GA4) | [`MARKETING_GOOGLE.md`](MARKETING_GOOGLE.md) |
| Model router | [`MODEL_ROUTER.md`](MODEL_ROUTER.md) · [`runbooks/model-oauth.md`](runbooks/model-oauth.md) |
| Web search & Deep Research | [`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md) |
| Webshop Intelligence (`shop_intel`) | [`SHOP_INTEL.md`](SHOP_INTEL.md) |
| Toolchain & skill audit | [`TOOLCHAIN_REVIEW_FRAMEWORK.md`](TOOLCHAIN_REVIEW_FRAMEWORK.md) · [`TOOLCHAIN_AUDIT_REPORT.md`](TOOLCHAIN_AUDIT_REPORT.md) |
| Telegram | [`TELEGRAM_OPENCLAW.md`](TELEGRAM_OPENCLAW.md) |
| Messenger | [`MESSENGER_OPENCLAW.md`](MESSENGER_OPENCLAW.md) |
| Woo / WordPress content API | [`WOO_WORDPRESS.md`](WOO_WORDPRESS.md) |
| WordPress site operations | [`WORDPRESS_OPS.md`](WORDPRESS_OPS.md) · [`WP_LIVE_BRIDGE_ARCHITECTURE.md`](WP_LIVE_BRIDGE_ARCHITECTURE.md) · [`runbooks/wp-ops-staging-mirror.md`](runbooks/wp-ops-staging-mirror.md) |
| Install / deploy | [`AUTO_INSTALL.md`](AUTO_INSTALL.md) · [`DEPLOY_UBUNTU24_HETZNER.md`](DEPLOY_UBUNTU24_HETZNER.md) |
| Docker overlays | [`DOCKER_CONFIG_OVERLAY.md`](DOCKER_CONFIG_OVERLAY.md) |
| Secrets / Gmail OAuth | [`V2_OAUTH_GMAIL.md`](V2_OAUTH_GMAIL.md) + `.env.example` |
| Incidents | [`runbooks/`](runbooks/) |
| OpenClaw client upgrade | [`runbooks/openclaw-upgrade.md`](runbooks/openclaw-upgrade.md) · [`openclaw-upgrade-report.md`](openclaw-upgrade-report.md) |
| Memory hygiene | [`memory-hygiene.md`](memory-hygiene.md) |
| Compliance | [`COMPLIANCE.md`](COMPLIANCE.md) |
| Agent voice | [`../SOUL.md`](../SOUL.md) |

## Source of truth

When docs disagree: **`CURRENT_STATE.md` > `AGENTS.md` > code/tests > chat memory**.

Historical specs/plans/ideation/solutions were **deleted after absorption** into living docs. Do not recreate them; update the living doc for the surface instead.
