# Google Ads + GA4 — Azom marketing ops

**Purpose:** Living guide for Google Analytics 4, Google Ads, and Merchant feed capacity in AzomOps-Agent.  
**Audience:** Oscar (secrets/live), Jonatan (read + suggest approve), coding agents.  
**Read this first:** [`CURRENT_STATE.md`](CURRENT_STATE.md), [`SOUL.md`](../SOUL.md), [`CLI_REFERENCE.md`](CLI_REFERENCE.md).

**What you get:** One ledger for Ads, GA4, and Woo revenue. Jonatan reads it and approves suggestions. Live reads are shipped. Changing a campaign, sending Measurement Protocol hits, or writing Merchant data stays off until Oscar enables that path. Woo revenue is the commerce number. Ads ROAS and GA revenue stay labeled as their own views.

## Glossary

| Term | Meaning |
|------|---------|
| **Commerce truth** | WooCommerce order revenue — never conflated with Ads-reported ROAS or modeled GA revenue. |
| **Suggest queue (`marketing_suggests.jsonl`)** | Proposed negatives/bid/budget recommendations built from waste/pacing reports; requires explicit human approve/deny. |
| **MER (Marketing Efficiency Ratio)** | Total Woo revenue divided by total Ads spend for the matching date window. |
| **GAQL** | Google Ads Query Language used for live read-only Ads REST searches (`AZOM_USE_MOCK=0`). |
| **Fail-closed allowlists** | Empty `AZOM_GA4_PROPERTY_IDS` or `AZOM_GADS_CUSTOMER_IDS` in live mode denies live reads. |

## Truth hierarchy (hard)

1. **Woo order revenue** = commerce truth.  
2. **Ads-reported ROAS** = labeled marketing view (Ads attribution).  
3. **GA revenue / purchases** = labeled GA view (may be modeled / consent-affected).  

Never invent metrics. Always cite source + date range. Do not collapse Ads+GA+Woo into one “true ROAS” number.

## Surfaces

| Surface | What |
|---------|------|
| CLI | `python -m ecom_ops marketing …` (`digest`, `health`, `waste`, `pacing`, `consistency`, `mer`, `snapshot`, `suggests` [`build`/`list`/`deny`/`approve`], `mp-queue`, `merchant-queue`, `research`) |
| Dashboard | `/marketing` (`GET`, `POST /marketing/suggests/build`, `/deny`, `/approve`); Oscar `/oscar/google` (GA4/GSC config + probes) & `/oauth/google/start` |
| Bot | Read-only `/marketing` snapshot; mutate only via explicit approve |
| Probes | `ga4`, `google_ads`, `merchant` on Oscar secrets/Google pages |

## Auth and allowlists

- OAuth tokens: `$AZOM_DATA_DIR/oauth/google_marketing.json` (`/var/lib/azom/oauth/` in systemd; `/app/.azom-data/oauth/` in Docker)
- Env: `GOOGLE_OAUTH_CLIENT_ID/SECRET`, `GOOGLE_ADS_DEVELOPER_TOKEN`, optional `GOOGLE_ADS_LOGIN_CUSTOMER_ID`
- Fail-closed in live (`AZOM_USE_MOCK=0`): empty `AZOM_GA4_PROPERTY_IDS` or `AZOM_GADS_CUSTOMER_IDS` → deny
- Mock: `AZOM_USE_MOCK=1` uses in-memory fixtures (no network)
- Live **reads** (GA4 `runReport`, Ads GAQL search) use REST (`requests`) + OAuth token when `AZOM_USE_MOCK=0` and allowlists are set. The optional extra `pip install 'azom-ecom-ops[marketing-live]'` is **not required** for those reads (official Google client libs; reserved). Mutate / Measurement Protocol remain **not wired**.
- Oscar owns OAuth + developer token. Agents must not enable mutate flags.

## RBAC

| Actor | Permissions | Typical marketing actions |
|-------|-------------|---------------------------|
| **Jonatan** (`viewer`) | `MARKETING_READ`, `MARKETING_SUGGEST` | Digest/health; suggest build/deny; **approve negatives** |
| **Oscar** (`full_admin`) | + `MARKETING_MUTATE` | Pause/budget/etc. approve; OAuth start; probes |
| **agent** (`operator`) | `MARKETING_READ` only | Read digest/snapshot — not suggest build |

Auth source: `config/rbac.yaml` + `skills/ecom_ops/rbac.py`.

## Mutate / HITL

- Default: `ads_mutate_enabled: false` (and peers) in [`config/marketing.yaml`](../config/marketing.yaml)
- Kill-switches: `AZOM_ADS_MUTATE_KILL`, `AZOM_GA_MUTATE_KILL`, `AZOM_MP_KILL` → always deny when set
- `AZOM_GA_MUTATE_KILL` / `ga_mutate_allowed` is a **reserved rail** until a GA-admin mutate path exists (no invent mutate)
- `config/integrations.yaml` `google_*` flags are **non-gating reserved** — live gating uses marketing.yaml + env allowlists
- Flow: suggest → human approve → execute (never free-text / silent auto-pause)
- Recommendation auto-apply subscriptions: **out of scope**

## Soft mock path

```bash
bash bin/mock-marketing-azom.sh
# or:
python -m ecom_ops --mock marketing digest --days 7
python -m ecom_ops --mock marketing consistency --days 7
python -m ecom_ops --mock marketing suggests list
```

## Phases shipped in code

| Phase | Capability | Live API |
|-------|------------|----------|
| P0 | Mock transports, probes, OAuth (Oscar-only start), status | OAuth exchange live; reports mock unless allowlists + live mode |
| P1 | Digest, conversion/event health, waste report, pacing alerts | Live GA4 `runReport` + Ads GAQL via REST when not mock |
| P2 | Woo↔GA↔Ads consistency (date-window Woo), landing/shopping read, MER | Woo + GA/Ads live reads when not mock |
| P3 | Suggest queue (approve/deny, deduped rebuild) | N/A |
| P4 | HITL Ads mutate + kill-switch + result gating | Mock mutate only until Live wired |
| P5 | HITL Measurement Protocol + Merchant write | Mock only until Live wired |

## Do / Do not

**Do:** Use mock locally; label metrics; escalate auth failures to Oscar; approve mutates explicitly.  
**Do not:** Auto-pause campaigns; silent MP `purchase` events; commit OAuth tokens; treat GA revenue as Woo truth.

## Related

- Architecture: [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md)
- Web research (`marketing research`): [`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md)
- Skill card: [`skills/ecom-ops/SKILL.md`](../skills/ecom-ops/SKILL.md)
- Config: [`config/marketing.yaml`](../config/marketing.yaml)
