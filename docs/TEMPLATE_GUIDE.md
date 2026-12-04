# Template guide — Azom reference, fork by hand

**Purpose:** How to copy this **single-tenant Azom reference implementation** for another shop without weakening safety rails. This is not a multi-tenant SaaS control plane and not a one-command instantiate pipeline.  
**Audience:** Developers preparing a new deployment.  
**Read this first:** [`CURRENT_STATE.md`](CURRENT_STATE.md), [`DOC_STYLE.md`](DOC_STYLE.md), [`AGENTS.md`](../AGENTS.md).

**What you get:** A finished single-shop agent you can retarget. Change the profile, the domains, the voice, and the credentials. Leave the approve rails, the empty-allowlist deny, and the never-suggest categories where they are.

## Glossary

| Term | Meaning |
|------|---------|
| **Profile** | `config/profile.yaml` — customer name, brand, markets, languages, actor display names, order-status URL |
| **RBAC keys** | `config/rbac.yaml` `roles:` map — CLI `--actor` and permission checks. Must include every profile actor |
| **Single-tenant** | One customer per deployment |
| **Safety rails** | HITL approve, fail-closed allowlists, never-suggest categories, kill-switches — **not** profile-overridable |

## Honest scope

This repository ships as the **Azom** pilot (package 3.0.0). Fork it, then walk the checklist. Install scripts default to the Azom git remote; point them at your fork.

## Checklist (all required)

1. Copy the repo. Keep `AZOM_USE_MOCK=1` until the admin-equivalent signs live.
2. Edit [`config/profile.yaml`](../config/profile.yaml): `customer`, `brand`, `markets`, `languages`, `domains`, `default_site_id`, `default_currency`, `actors.viewer` / `actors.admin` / `actors.operator`, `order_status_url_template`, plus niche/sample fields (`product_path_prefixes`, `domain_topics`, `niche_terms`, `sample_order_prefix`, `sample_cities`).
3. Edit [`config/rbac.yaml`](../config/rbac.yaml) so `roles` keys **include** those three actor names. Dashboard Basic Auth usernames come from profile; CLI `--actor` comes from RBAC. Both must match.
4. Edit [`config/sites.yaml`](../config/sites.yaml) domains + customer, and [`config/wp_sites.yaml`](../config/wp_sites.yaml) for 1:1 production↔staging WordPress pairing (`staging_site_id` / `production_site_id`, `WP_SECRET_<SITE>`, `WOO_SECRET_<SITE_ID_UPPER>`). LLM spend cap is **`config/limits.yaml` `openrouter_cap`** only (`budget_cap_llm` is a display alias); Web Search / Deep Research uses its own isolated `monthly_external_usd_cap` in [`config/research.yaml`](../config/research.yaml).
5. Edit [`config/mailboxes.yaml`](../config/mailboxes.yaml). Leave extra markets `enabled: false` until credentials exist.
6. Adapt [`SOUL.md`](../SOUL.md) and [`config/prompts.yaml`](../config/prompts.yaml) (`7` prompts: `classify`, `draft`, `chat`, `product_desc`, `wp_coder`, `research_planner`, `research_synthesizer`). Preserve the fixed runtime policy, server-side RBAC, `PROTECTED_OVERLAY_KEYS`, and HITL rules.
7. Point Woo/mail/OAuth env at the new shop (and keep systemd `/var/lib/azom` vs Docker `/app/.azom-data` `AZOM_DATA_DIR` paths distinct). Never commit `.env` or tokens.
8. Update systemd `--actor` on retention-purge / shadow-report if the admin name is not `oscar`.
9. Env names stay Azom-shaped (`DASHBOARD_OSCAR_PASSWORD*`) even if the admin actor is renamed — map the person, not the env key.

## What you must not change

- Silent customer mail / wiring FU9 auto-send into poll
- Empty live allowlists becoming allow-all
- Default-on Ads mutate or auto-send
- Suggest-approve on abuse / return / billing
- Inventing order facts

## Runtime leftovers (override via profile/env)

| Location | Default | Override |
|----------|---------|----------|
| Order-status link in drafts | `order_status_url_template` in profile | Set the template |
| Woo base URL | `WOO_BASE_URL` / `WOO_BASE_URL_<DOMAIN>` | Env; else `https://azom.{domain}` |
| LLM Referer | `https://azom.se` in `skills/ecom_ops/model_router/openrouter.py` | OpenRouter fallback only |
| Install default remote | `idealinvestse/customer-agent-template-azom` | Pass your fork to install scripts |

## Verify

```bash
# cwd: repository root
# env: AZOM_USE_MOCK=1
python -m ecom_ops soak-preflight
python -m ecom_ops --mock cases poll
pytest
# expect: soak_complete false; pytest green
```
