# System overview — AzomOps-Agent

**Purpose:** Authoritative technical architecture, visual system diagrams, complete component atlas, route/CLI/config inventories, and safety model for the single-tenant AzomOps-Agent (v3.0.0).  
**Audience:** Developers, platform engineers, and coding agents. Operators seeking the Swedish product walkthrough should read [`FUNKTIONER.md`](FUNKTIONER.md).  
**Read this first:** [`CURRENT_STATE.md`](CURRENT_STATE.md), [`DOC_STYLE.md`](DOC_STYLE.md), [`AGENTS.md`](../AGENTS.md).

---

## LLM Quick-Orientation Cheat Sheet

Use this section to orient in under 60 seconds before touching any code or docs:

- **Source-of-truth order:** [`CURRENT_STATE.md`](CURRENT_STATE.md) > [`AGENTS.md`](../AGENTS.md) > code & tests > chat memory (ignore conflicting chat memory).
- **Identity & scope:** Single-tenant e-commerce operations agent (`customer: azom`, no multi-tenant SaaS control plane) serving Swedish operations voice per [`SOUL.md`](../SOUL.md).
- **Package & runtime:** `azom-ecom-ops` **`3.0.0`** (`pyproject.toml` + `ecom_ops.__version__`), Python `>= 3.11`, Docker prod image `azom-agent:3.0`, CI `ruff` + `pytest --cov` (`fail_under = 70`).
- **Prod vs Docker vs Dev paths:**
  - **Systemd (Ubuntu 26.x / 24.04 LTS):** code `/opt/azom-agent`, writable data `/var/lib/azom` (`AZOM_DATA_DIR`), logs `/var/log/azom`, env `/opt/azom-agent/.env`.
  - **Docker Compose:** writable data `/app/.azom-data`, config mounted read-only at `/app/config` (`AZOM_CONFIG_DIR`).
  - **Local dev:** repo root, `.azom-data/`, `AZOM_USE_MOCK=1` or `--mock`.

### Verified v3.0.0 System Counts

| Metric | Verified Value | Canonical Source |
|--------|---------------|------------------|
| Python modules in `skills/ecom_ops/` | **395** `.py` files across **13** top-level package directories + root | `skills/ecom_ops/` |
| Registered WP/agent tools (`TOOL_REGISTRY`) | **119** (`119/119` `expose_to_llm=True`; `0` deploy/promote tools; `0` legacy `fe-*` tools) | `skills/ecom_ops/wp_ops/tools/registry.py` |
| File/workspace vs drift-read vs parallel-safe tools | `ALL_FILE_TOOLS=112` · `WP_TOOL_NAMES=18` (`11` shared) · `READ_ONLY_TOOLS=69` · `PARALLEL_SAFE_TOOLS=69` | `skills/ecom_ops/wp_ops/agent_tools.py` |
| Specialized non-WP / page-review tool sets | `_FAST_READ_TOOL_SCHEMAS=4` · `PAGE_REVIEW_TOOLS=4` · `RESEARCH_TOOL_SCHEMAS=5` | `chat_agent.py`, `page_review_loop.py`, `research/tools.py` |
| Playbooks & skill cards | `PLAYBOOK_TOPICS=27` · **17** `skills/*/SKILL.md` cards | `wp_ops/playbooks.py`, `skill_loader.py` |
| Model profiles, prompts & loop profiles | **9** model profiles · **7** versioned prompts · **5** loop profiles | `config/model_profiles.yaml`, `prompts.yaml`, `loop_controller.yaml` |
| Research profiles & Shop Intel domains | **13** research profiles (`$25` isolated cap) · **7** `shop_intel` domains | `config/research.yaml`, `config/shop_intel.yaml` |
| RBAC permissions & protected overlay keys | **22** `Permission` enums · **46** `PROTECTED_OVERLAY_KEYS` | `rbac.py`, `runtime_env.py` |
| Dashboard Flask routes | **184** routes (**183** non-static) (`1` app + `2` auth + `3` health + `2` webhook + `14` core + `4` cases + `4` marketing + `9` oauth + `10` google_oauth + `24` oscar + `12` research + `23` seo + `5` shop_intel + `56` wp + `7` missions + `7` agent sessions) | `infrastructure/dashboard/` |
| Companion Bridge & Staging Guard | `azom-ops-bridge` **`v2.3.0`** (`schema_version=2`, **52** REST route paths / **56** handlers, **13** PHP files, **15** hooks) + `azom-staging-guard` **`v1.0.0`** (**11** hooks) | `wordpress-plugin/` |
| Config, scripts, systemd & living docs | **18** config files · **23** `bin/` scripts · **12** systemd units (`7` `.service`, `5` `.timer`) · **73** living `.md` docs | `config/`, `bin/`, `infrastructure/systemd/` |

### Hard HITL & Safety Invariants (Never Violate)

- **Do:** Keep customer case replies, order writes, marketing mutates, SEO writes, and WordPress staging/prod deployments on explicit approve paths (`--mock` / `AZOM_USE_MOCK=1` locally unless Oscar authorizes live).
- **Do not:** Silent-send customer mail from free-text `"godkänn"`; wire FU9 auto-send into poll; mark A1 live soak complete; enable NO/DK mailboxes (`enabled: false`); weaken CI/tests; commit secrets; or bypass the 4-stage `StagingPromotionService` pipeline (`Sandbox -> Staging Mirror -> Human Review -> Prod Promote`).

### Repository Directory Map

| Path | Purpose |
|------|---------|
| `skills/ecom_ops/` | Core Python package (`ecom_ops`) — CLI, bots, cases, marketing, research, SEO, shop_intel, wp_ops, orchestration (missions, agent sessions, coding jobs), model_router, integrations, governance |
| `skills/*/SKILL.md` | **16** progressive-disclosure agent skill cards loaded by `skill_loader.py` |
| `infrastructure/dashboard/` | Flask web UI & API (`app.py`, `*_routes.py`, `wp/*.py`, `seo/*.py`, `webhooks.py`, CSP-strict `frontend/` + `templates/` + `static/`) |
| `infrastructure/systemd/` | **12** production systemd service & timer units |
| `infrastructure/nginx/`, `caddy/` | Reverse-proxy configs for `dashboard.azom.no` and `staging.azom.no` |
| `infrastructure/docker-compose*.yml` | Dev, prod (`azom-agent:3.0`), and local staging WP compose stacks |
| `wordpress-plugin/` | `azom-ops-bridge` v2.3.0 REST bridge & `azom-staging-guard` v1.0.0 MU-plugin |
| `config/` | **18** declarative YAML/JSON configs (`AZOM_CONFIG_DIR`, mounted read-only in Docker) |
| `bin/` | **23** install, launch, poll, backup, soak, staging-sync, and runtime-fetch scripts |
| `docs/` | Living documentation (`34` root docs + `18` `docs/runbooks/*.md`) |
| `tests/` | `pytest` unit/integration/doc-drift/PHP contract suites |

---

## Glossary

| Term | Meaning |
|------|---------|
| **Single-tenant** | One store installation (`customer: azom`). No multi-tenant SaaS control plane. |
| **`AZOM_DATA_DIR`** | Writable runtime state directory (`/var/lib/azom` in systemd, `/app/.azom-data` in Docker, `.azom-data/` in dev) storing SQLite WAL DBs, OAuth JSON, overlays, Change Vault, and dossiers. |
| **`AZOM_CONFIG_DIR`** | Configuration directory (`config/`), read-only in Docker containers. |
| **`PROTECTED_OVERLAY_KEYS`** | **46** security-critical env keys in `runtime_env.py` that dashboard `runtime.env` / `secrets.env` overlays can never override — process environment only. |
| **HITL** | Human-in-the-loop. Customer mail sends, marketing mutations, SEO writes, and WP staging/prod deploys require explicit human confirmation + RBAC. |
| **Fail-closed** | Live-mode (`AZOM_USE_MOCK=0`) invariant: missing allowlists/actor maps, missing secrets, or unverified safety checks deny execution rather than falling back open. |
| **Null-send** | Soft-soak mode (`AZOM_NULL_SEND=1` / `--null-send`) that refuses customer mail transmission while letting poll record shadow auto-send decisions. |
| **Shadow Live Ledger** | Poll-time audit columns in `cases.db` recording what FU9 auto-send would have done under null-send; inspected via Oscar-only `cases shadow-report`. |
| **FU9** | Wiring automatic send into `cases poll`. Guardrails exist (`auto_send.py`), default `auto_send_enabled: false` + `AZOM_AUTO_SEND_KILL`; **not wired**. |
| **Path B / Path B2** | Cases AI quality layer: Path B adds `suggest_approve` (`★`) for allowlisted categories (`order_status`, `shipping`) with high confidence and `order_id`; Path B2 enriches `return`/`billing` drafts without ever setting `★`. |
| **Change Vault (`wp_change_ledger.sqlite3`)** | Hash-pinned pre/post snapshot ledger in `azom-ops-bridge` (`wp-content` + SQLite) and AzomOps supporting single-change and batch (`seob-*`) rollback. |
| **4-Stage Staging Promotion** | Mandatory `StagingPromotionService` flow (`Sandbox tests_passed -> Staging Mirror staging_deployed -> Human Sign-Off staging_approved -> Prod Promote deployed`) blocking direct-to-prod writes. |
| **Artifact ID prefixes** | `wr-*` (WP review workspace), `pr-*` (bot write proposal), `cl-*` (clarification session), `cr-*` (WP check run), `res-*` (research job), `seob-*` (SEO batch), `seol-*` (SEO link package), `si-*` / `sid-*` / `sif-*` (Shop Intel run / diff / finding), `plu-*` / `pau-*` / `plr-*` (plugin update / autoupdate / recovery plan). |
| **`SHOP_INTEL_CONTEXT`** | Nonce-framed, zero-PII store intelligence block (`<=` configured char budget) injected into `wp_turn`, `chat_agent`, `cases/drafting`, `support`, and `product_desc` unless `AZOM_SHOP_INTEL_INJECT=0`. |
| **`DynamicLoopController`** | Shared stdlib-only bounded loop governor (`agent_loop_controller.py` + `config/loop_controller.yaml`) enforcing call/read/search/time budgets, progress-earned extensions, and anti-loop/stagnation breakers. |
| **`LiveStatusBoard`** | Telegram in-place editable status message driven by structured `ProgressEvent` updates (`batch_id`, `retry_count`, `budget_extended_to`) with 8s heartbeat and anti-flood rate limiting. |
| **`TaskScratchpad`** | Server-populated, zero-PII working memory (`<= 1500 B`, 5-entry attempt ring buffer) passed to chat turns inside `<<<UNTRUSTED_TASK_SCRATCHPAD>>>`. |
| **`OutboundQueryFirewall`** | Fail-closed egress sanitizer (`research/firewall.py`) blocking PII, secrets, internal IDs, and internal/private hosts before any web search or URL fetch leaves the host. |

---

## 1. Visual Architecture Diagrams

### 1.1 High-Level System Topology

```mermaid
flowchart TD
    subgraph External["External Channels, Webhooks and Schedules"]
        MailIn["Mail Inboxes (Gmail, IMAP, Graph, POP3)"]
        TgAPI["Telegram Bot API (Long-Poll getUpdates)"]
        MsgWH["Meta Messenger Webhook (HMAC-SHA256)"]
        WooWH["WooCommerce Webhooks (HMAC-SHA256)"]
        Timers["Systemd Timers (5m Poll, Daily Brief, Backup, Retention, Shop Intel)"]
        Users["Operators: Jonatan (viewer) and Oscar (full_admin)"]
    end

    subgraph Runtime["AzomOps Core Services (Single-Tenant)"]
        Dash["azom-dashboard.service (Flask + Waitress 127.0.0.1:8080, 166 Routes)"]
        BotSvc["azom-bot.service (Telegram Poller + Worker Pool)"]
        CLISvc["CLI and Scheduled Jobs (python -m ecom_ops)"]
        Domain["Domain Engines: Cases, Actions, Marketing, WP Ops, SEO, Shop Intel, Research"]
    end

    subgraph Guards["Fail-Closed Security and HITL Boundaries"]
        RBAC["RBAC (22 Permissions) + Protected Overlay Keys (41)"]
        HITL["Explicit Approve Gates (Dashboard POST, CLI, Bot Buttons)"]
        Firewall["OutboundQueryFirewall + _http_guard (DNS-Pinned SSRF/TLS)"]
        Kills["Kill-Switches + AZOM_NULL_SEND + Staging-First Gate"]
    end

    subgraph Integrations["Model Router and External Integrations"]
        MR["ModelRouter (ChatGPT OAuth -> Grok Build -> xAI Key -> OpenRouter $100)"]
        StoreAPI["WooCommerce REST v3 + WordPress REST v2 + SFTP Read-Only"]
        Bridge["azom-ops-bridge v2.3.0 (56 Handlers) + azom-staging-guard"]
        Google["GA4 RunReport + Google Ads GAQL + GSC Read-Only"]
        WebSearch["SearchRouter (Mock, Parallel, Exa, Brave, Tavily, SearXNG, $25 Cap)"]
    end

    subgraph Storage["Config (Read-Only) and Data Dir (AZOM_DATA_DIR)"]
        Cfg["config/*.yaml and customer.json (18 Files)"]
        SQLite["SQLite WAL: cases, telegram_jobs, messenger_jobs, research, seo, shop_intel, change_ledger"]
        Files["Artifacts: OAuth JSON (0600), JSONL Audit/Telemetry/Errors, Dossiers, Workspaces"]
    end

    MailIn --> Timers --> CLISvc --> Domain
    TgAPI --> BotSvc --> Domain
    MsgWH --> Dash
    WooWH --> Dash
    Users --> Dash
    Dash --> Domain

    Domain --> RBAC
    Domain --> HITL
    Domain --> Kills
    Domain --> MR
    Domain --> StoreAPI
    Domain --> Bridge
    Domain --> Google
    Domain --> Firewall --> WebSearch

    Cfg --> Domain
    Domain --> SQLite
    Domain --> Files
```

### 1.2 Internal Component Dependency Graph

```mermaid
flowchart LR
    subgraph Surfaces["Entry Surfaces"]
        CLI["cli.py + launcher.py"]
        Bot["bot/* (35 Modules)"]
        DashApp["infrastructure/dashboard/* (166 Routes)"]
    end

    subgraph Domains["Domain Services"]
        Cases["cases/* (14 Modules)"]
        Actions["actions/* (7 Modules)"]
        Mkt["marketing/* (4 Modules)"]
        WPOps["wp_ops/* (99 Modules)"]
        SEO["seo/* (17 Modules)"]
        ShopIntel["shop_intel/* (8 Modules)"]
        Research["research/* (13 Modules)"]
    end

    subgraph Platform["Core Platform and Integrations"]
        LLM["llm.py -> model_router/* (14 Modules)"]
        LoopCtrl["agent_loop_controller.py (5 Profiles)"]
        SkillLoad["skill_loader.py (16 Skills)"]
        Integrations["integrations/* (59 Modules) + oauth/* (4 Modules)"]
        Gov["rbac.py + security.py + runtime_env.py + runtime_profile.py"]
        Ops["ops_gc.py + runtime_health.py + ops_status.py + telemetry.py + audit.py"]
    end

    CLI --> Cases & Actions & Mkt & WPOps & SEO & ShopIntel & Research & Ops
    Bot --> Cases & Actions & Mkt & WPOps & SEO & ShopIntel & Research
    DashApp --> Cases & Actions & Mkt & WPOps & SEO & ShopIntel & Research & Ops

    Bot --> LoopCtrl & LLM & SkillLoad
    WPOps --> LoopCtrl & SkillLoad & Integrations & Gov & Ops
    Cases --> Actions & Research & ShopIntel & Integrations & Gov & Ops
    Actions --> LLM & ShopIntel & Research & Integrations & Gov & Ops
    SEO --> WPOps & Research & Integrations & Gov & Ops
    ShopIntel --> WPOps & Integrations & Gov & Ops
    Research --> LLM & Integrations & Gov & Ops
    Mkt --> Integrations & Gov & Ops
    LLM --> Gov & Ops
```

### 1.3 Cases 2.0 + Path B + Shadow Live Ledger Lifecycle

```mermaid
flowchart LR
    Inbox["Mail Inboxes (SE Active; NO/DK Disabled)"] --> Poll["cases poll (--skip-if-unconfigured)"]
    Poll --> Ingest["ingest.py -> Thread Match -> cases.db (open / escalated)"]
    Ingest --> OrderCtx["order_context.py (Woo Lookup by ID or Email)"]
    OrderCtx --> Draft["drafting.py (LLM or Template + SHOP_INTEL_CONTEXT)"]
    Draft --> PathB["Path B suggest.py (Allowlisted order_status/shipping + Conf + order_id -> Star Badge)"]
    Draft --> PathB2["Path B2 (Richer return/billing/abuse Drafts -> Never Starred)"]

    PathB --> Queue["Human Review Queue (Dashboard / CLI / Telegram / Messenger)"]
    PathB2 --> Queue

    Poll -. "AZOM_NULL_SEND=1" .-> Shadow["Shadow Live Ledger (Records FU9 Would-Have Decision; Refuses Send)"]
    AutoRails["auto_send.py (Default OFF + AZOM_AUTO_SEND_KILL; Not Wired to Poll)"] -. "Blocked" .-> Poll

    Queue --> Approve["Explicit Human Approve (CASE_REPLY RBAC; Never Free-Text Godkann)"]
    Queue --> Close["Close / Bulk-Close (closed)"]
    Approve --> SendGate{"AZOM_NULL_SEND Active?"}
    SendGate -- "Yes" --> Refused["Mail Send Refused (Logged)"]
    SendGate -- "No" --> ThreadSend["approve.py (sending -> SMTP/Graph Reply In-Reply-To -> replied)"]
```

### 1.4 Bot Dual-Channel Runtime (Telegram & Messenger)

```mermaid
flowchart TD
    TgIn["Telegram getUpdates"] --> TgInbox["telegram_jobs.sqlite3 (Durable Inbox + Worker Pool)"]
    MsgIn["POST /webhooks/messenger (HMAC Verified)"] --> MsgQ["messenger_jobs.sqlite3 (Async Queue + Mid Dedup)"]

    TgInbox --> Locks["bot_resource_locks + Max 3 Concurrent Read Tasks per Chat"]
    MsgQ --> MsgWorker["Messenger Worker (typing_on + 1950-Char Chunks)"]

    Locks --> Handler["Shared BotHandler (handlers.py + actors.py Fail-Closed)"]
    MsgWorker --> Handler

    Handler --> Router["dialog_state.py: Stage 0 Escape Hatches -> Stage 1A 45m Sticky -> Stage 1B Optional"]
    Router --> Scratch["TaskScratchpad (Zero-PII, <= 1500 B, 5 Attempts)"]
    Router --> Clarify["change_clarifier.py (Clarify Block, Max 3 Rounds, cl-* Proposal)"]

    Clarify --> Loops["DynamicLoopController Loops (wp_file, wp_file_pre_clarify, wp_drift, fast_read, non_wp_read)"]
    Loops --> Stream["_SafeTextStream (Strips Tool JSON, Clarify/Quick-Reply Tags, Channel Preambles)"]
    Loops --> Progress["ProgressEvent -> Telegram LiveStatusBoard (In-Place Edits + 8s Heartbeat)"]

    Stream --> QR["quick_replies.py (1-2 Non-Mutating qr:* Buttons; Suppressed on HITL/Clarify)"]
    Stream --> HITLBtn["Durable bot_proposals (pr-*, wpreview:*, wpfile:*, cases:approve:*)"]
```

**Scheduling and ownership.** Telegram prefers older eligible work, adds a five-second penalty per occupied chat slot and skips locked resources. Expired attempts cannot renew ownership or publish further updates. Messenger processes one job per sender in arrival order. A worker slot lock spans the handler and delivery. A restart can replay a claimed job before handler entry. Once effects are possible, uncertain jobs stop for operator review.

**Parallel reads.** Chat and WordPress submit independent reads to `read_scheduler.py`. Each process shares up to 16 threads. One batch uses at most four, including timed-out calls still draining. The caller reserves budget, groups matching reads where safe and consumes results in request order. Time spent waiting for a worker counts toward the deadline. The caller discards late results and keeps successful siblings. Running Python transports may finish after timeout. Writes, research enqueue and checks that persist artifacts stay outside this parallel path.

**Feedback and recovery.** Chat checks for revised instructions before acting on a model response. The controller tracks progress by target and revision. A cached page cannot renew a consumed continuation. Restart behavior and operator checks are documented for [Telegram](TELEGRAM_OPENCLAW.md) and [Messenger](MESSENGER_OPENCLAW.md).

#### Parallel store reviews

`skills/ecom_ops/orchestration/` coordinates bounded read-only tasks in `AZOM_DATA_DIR/missions.sqlite3` (SQLite WAL). The user chooses groups. `specialists.py` expands them to a dependency graph and checks each task against its fixed tool, the current registry, `READ_ONLY_TOOLS` and `PARALLEL_SAFE_TOOLS`. Health, backup and store history can start independently. Bridge, security, plugins and staging use the same site status prerequisite. Each task records an aggregate result. A successful read can report a warning or unknown evidence. Neither a completed review nor a successful staging read authorizes any action.

`service.py` binds the plan to actor, mode, site identity, paired environment and selected checks. The dashboard signs each preview for 30 minutes. Telegram retries use the original task ID. Command deduplication persists a digest and rejects a different intent for the same key. The worker rechecks channel access through a digest of the original peer. Each channel needs its own allowlist and actor map on the worker host. No raw message, peer ID, provider response or model transcript is copied into the mission database.

`store.py` reserves up to four concurrent steps across processes sharing the database, up to three in one mission. The least recently dispatched eligible mission goes first. Eight open missions per actor and 24 overall include paused work. `worker.py` dispatches ready tasks individually through the shared read pool. Each tool uses its configured timeout capped at 60 seconds. A caller timing out while waiting leaves the worker's deadline unchanged. A lost claim is recoverable after the deadline plus five seconds, up to three attempts per step. Only the current claim can save a result. A failed prerequisite blocks dependent steps and leaves independent branches available. Pause allows claimed reads to finish. Cancellation invalidates remaining claims. A running transport may finish locally after cancellation. Telegram also checks cancellation while waiting for ordinary chat and WordPress reads, without consuming steering messages.

A mission has a 30-minute evidence window from creation. Resume, retry and adding groups preserve earlier successes within that window. Starting a new review or running daemon maintenance removes terminal snapshots and their replay keys after seven days. The dashboard and Telegram daemons pick up eligible work on startup. `AZOM_DISABLE_BACKGROUND_WORKERS=1` disables automatic execution. Live execution additionally requires the process variable `AZOM_MISSIONS_LIVE_ENABLED=1` and all existing WordPress gates. This flag is outside the runtime overlay allowlist. See [CLI procedure](CLI_REFERENCE.md#ops-missions), [Telegram](TELEGRAM_OPENCLAW.md) and [Messenger](MESSENGER_OPENCLAW.md).

#### Project missions

`MissionService.plan/start(project=True, ...)` works with no site. `project.py` combines authorized capabilities with the store graph only when the caller provides a registered site. The preview binds the actor, mode, ordered checks, permissions, goal and optional site pair. Supplying groups makes them mandatory. Omitting them lets the team choose from the approved catalog. The caller needs `READ` and every permission for the chosen scope. Authorization is checked on access, on changes to a mission, before a model attempt or read and before a result is accepted.

| Area IDs | Additional permissions | What the team can verify |
|---|---|---|
| `support`, `orders` | `CASE_REPLY` | Active and escalated cases, missing drafts, order links and aging delivery questions. Current order state requires WooCommerce. |
| `mail` | `MAIL_READ` | Last poll, freshness, partial results and errors |
| `marketing` | `MARKETING_READ` | Saved campaign suggestions and decision counts |
| `research` | `WEB_SEARCH` and `RESEARCH_RUN` | The actor's visible research jobs, evidence quality and gaps |
| `catalog`, `seo`, `localization`, `development` | `WP_OPS_READ` | Stored product observations, SEO audits, localization jobs and WordPress review plans. A supplied site narrows these sources. |
| `runtime`, `channels`, `models`, `safety` | `ADMIN` | Runtime errors, Telegram and Messenger queues, model breaker state, change and approval records |
| `codebase`, `verification` | `ADMIN` and `CODE_EDIT` | Static inspection of the installed Python package and selected test interfaces. Direct imports only. No shell, source export or test execution. |

`capabilities.py` defines the typed context and evidence contract. Each approved reader takes a server-created context, opens existing sources and returns an aggregate level and a bounded Swedish summary. Most records represent historical project data and may lack mode provenance. The timestamp `read_at` records when this mission read the evidence. It does not establish when the source was refreshed. Mock mode simulates agent decisions and reads local files in the configured data directory. Use an isolated directory and synthetic fixtures for tests. Missing data stays unknown. Corrupt records block the affected branch. Stored evidence cannot authorize a change.

After collecting evidence, each root specialist may ask one other root specialist a question about a single area assigned to that recipient. The worker schedules a separate reply turn with the recipient's objective, the question and one observation. Its only dependency is the scoped read. Two specialists asking each other questions cannot create a wait cycle. The sender waits for a validated reply. A bad reply blocks that branch. The sender, reviewer and editor see the exchange as advice. The sender still cites only its own observations. Progress exposes the participants, topic and count. Raw dialogue stays out of task summaries, events and artifact metadata. All turns share the mission budget.

Each root specialist drafts a proposal with an area, title, action and acceptance criterion. During a correction the reviewer can share a named peer's validated report with one specialist. Other sessions remain isolated. A reviewed artifact is published only after independent acceptance and synthesis. It includes the observations used, review time and model identity. A failed or disputed review yields no current proposal. The `changes` field compares proposal text and verification criteria by area against the previous edition or the parent proposal. Downloads check actor, mode and current permissions. Internal notes, raw source records and private candidate proposals are excluded.

Operator feedback identifies a version and specialist. Up to two corrections can reuse the original observations within the evidence window and remaining call budget. Edits archive the prior version. Alternatives use `fork` on a current reviewed version to create a new mission with the same scope and a new 24-attempt budget. Prior proposals serve only as reference material. Workers fetch fresh evidence. Variants share no mutable task state. Replay keys prevent duplicate forks when resubmitting a request. Separate human approval and the original workflow remain mandatory for execution.

#### Independent agent sessions

Use [session commands](CLI_REFERENCE.md#agent-sessions) or the dashboard at `/ops/sessions`. A session (`ses-*`) has a standing objective, authenticated actor, original channel binding, fixed set of authorized areas, optional site pair, mode and an ordered history of mission IDs. A user can detach a specialist during a project run. Its objective and authorized assignment determine the new scope, including necessary read prerequisites. Private candidate proposals, sibling notes, pending tasks and execution leases stay behind. The originating run may finish or be cancelled independently.

By default, each message requests team review. In individual mode (`--solo`), a single agent can read scoped evidence, provide a direct answer or recruit a team, including after it has examined observations. A direct answer must cover all mandatory observations. It is marked unreviewed and has no deliverable, export or approval. A team still requires independent acceptance. The agent sees up to three recent completed responses. Unreviewed answers are labelled and kept out of the reviewer's and editor's history. A specialist receives only relevant previous proposal items. History is untrusted context. Each turn starts a new graph and reads fresh evidence. Each message has its own 24-attempt ceiling and 30-minute evidence window.

In an interactive session, `clarifications.py` stores a question and marks only its requesting task as waiting. Other specialists keep their leases. When no more work is ready the scheduler pauses the turn without holding a worker. The session owner can send a reply with the exact question ID and session revision. Saving the reply and releasing that task share one SQLite transaction. A manual pause remains in effect. The original turn's time and call limits stay in force. New turns inherit the option to ask questions. The raw exchange stays in its own turn.

`sessions.py` uses the same WAL database as the scheduler. A session accepts one active turn at a time. Concurrent controls use the session revision. A replay key identifies a specific create, spawn, send or fork request. Only the latest run in an open session can be steered, retried or revised. Pausing and cancelling target the specific run. Forks get independent histories, with earlier conclusions available as context. The service limits sessions to 32 turns and each actor to 40 active sessions per mode, counting archived sessions that retain a workspace. Archived sessions without a checkout and their run links expire after seven days. Ordinary mission retention cannot delete an active session's history. Background processing requires an enabled worker. A foreground `session wait` can process queued turns after restart.

A parent can collect one to four reviewed results from direct forks and detached agents. `handoffs.py` checks the original actor, channel, mode, site, local model configuration and scope again when the message enters the queue. Engineering workspaces must share the original base commits. The reference binds the child's revision and latest reviewed edition. A new team receives only the area, title, action and acceptance criterion as untrusted suggestions. Specialists see only their own areas. Fresh reads are mandatory for all cited checks. Discussions, private drafts, previous observations and code stay in each child session. The user can also register an active run by its mission ID and session revision. A single queued question waits for the selected runs to finish. The last completion and the new review are recorded in the same SQLite transaction. Changing or cancelling a selected run prevents promotion. Removing the queued question leaves each child intact. Completion alone starts no extra calls.

Users can add up to five follow-up messages, edit or remove a specific entry by ID and move one entry to the front. Completing the active turn and starting the next message share a SQLite transaction. Failure, cancellation or loss of authorization preserves the pending list. A backlog can be explicitly resumed once authorized. A new question never grants permission to run a command or edit files. Sessions can opt into [real local inference with synthetic data](MODEL_ROUTER.md#local-inference-for-synthetic-sessions). A worker must match the pinned configuration.

#### Interactive artifact review

Open a reviewed version under `/ops/missions/<id>/review/<version>`. Compare earlier editions or the source proposal for an alternative. The page highlights changed text. Select a passage in a title, proposal or acceptance criterion to discuss it. The form also works on a whole field without JavaScript.

`artifact_review.py` resolves excerpts from the stored version using Unicode code point offsets. Thread updates require the authenticated owner, current permissions, version and discussion generation. Limits are 24 threads and 64 messages per edition, with up to 200 characters per message. Discussion stays outside public status and downloaded artifacts. Submitting a specific message sends its feedback and field offsets to the original specialist for a new independent review. Historical editions remain readable and immutable. Resolving a comment never approves an action.

#### Isolated Git workspaces

Oscar can request a local worktree when selecting `codebase` or `verification`. The actor needs `ADMIN` and `CODE_EDIT`. Live workers also need `AZOM_AGENT_WORKTREES_ENABLED=1` in the process environment in addition to the model gates. Other workers skip those runs. Git operations are real even in mock mode.

1. The session reserves the local committed HEAD in SQLite. Git creates `azom/agents/<session-id>` under `AZOM_DATA_DIR/agent-workspaces/<session-id>`. The primary checkout and its uncommitted changes stay untouched. A fork starts at the same original commit, with a separate branch and directory. Git objects and repository metadata remain shared.
2. Engineering checks inspect the verified session checkout. Replanning discards cached workspace observations. Other domains use their normal ledgers. Ordinary sessions run fixed Git operations and static probes. Only the explicit coding action below permits isolated execution and edits. The service never merges, pushes, stages or commits changes. A worktree isolates files and Git index state. It provides no process isolation.
3. Git receives a limited environment with hooks, external protocols, lazy fetch and automatic maintenance disabled. The backend rejects unsupported local configuration, symlinks, submodules, tracked files named `.env`, `secrets.env` or `auth.json`, and snapshots beyond 30,000 entries or 512 MiB. Use a trusted local repository. The checks cannot detect every sensitive file.
4. An explicit Oscar export creates `azom-<mission-id>-v<number>.json` exclusively in the checkout for the latest reviewed edition. A duplicate cannot replace existing content. The file contains the proposal and its evidence, mode and base commit. It contains no discussion. Preserve exported work before cleanup.
5. Archive first, then explicitly remove a clean checkout. The backend verifies the branch, checkout identity, original HEAD, Git status including ignored files and an on-disk manifest. It refuses to discard edits or commits. The database never deletes worktrees on a timer. Interrupted operations can resume after the reservation expires. A failed initial reservation can also be retired if no checkout or branch exists. An incomplete or externally altered Git registration requires operator inspection.

**Several repositories in one session.** With [explicit local aliases](CLI_REFERENCE.md#agent-sessions), Oscar can add up to three standalone Git repositories alongside Azom. The alias map comes from `AZOM_AGENT_REPOSITORIES` in the process environment. No model or form can supply a host path. Choose trusted, separate roots with their own Git directories. The existing preflight limits apply to the aggregate. Each companion has a branch in its own repository, using the same session branch name. Its checkout is under `AZOM_DATA_DIR/agent-repositories/<alias>/agent-workspaces/<session-id>`. A fork or a detached engineering specialist receives the same original commits. The automated Azom inventory and JSON export still target the primary checkout.

The dispatcher verifies the alias bindings before claiming work. Code jobs use a virtual tree prefixed by `azom/` and the selected aliases. A joint digest binds all HEADs and index entries. Changed files appear by repository in the review. Publication acquires locks in a consistent order, checks all selected inputs, and rolls back earlier writes on an ordinary failure in any repository. Retirement checks every checkout before removing the first. A changed checkout is retained.

#### Coding jobs

Oscar can start a [coding turn](CLI_REFERENCE.md#coding-jobs) in an open Git session that includes `codebase`. Only the CLI and dashboard accept this action. The existing session revision, current actor, worktree registration and source permissions are checked again during execution. Live processes require all four opt-ins for missions, model calls, worktrees and coding. A worker without the relevant flags skips the job.

1. Choose exact paths manually or use the private Git file picker. It lists filtered stage-zero index entries without reading file contents and can bind the selection to that Git state. Up to 32 files, 256 KiB each and 1 MiB in total. The backend accepts source text in UTF-8, rejects sensitive names and common credential patterns, and refuses links, hidden paths and traversal. A new file needs an existing parent directory. Additional read-only inputs may include PNG, JPEG, GIF, WebP, SVG, WOFF or WOFF2 for the browser. Binary and SVG assets go only to the browser. Select only non-sensitive inputs, including tests and screenshots. Pattern checks cannot identify all private data.
   When Oscar approves specific directories for [automatic file selection](CLI_REFERENCE.md#coding-jobs), a separate leased task reads a bounded set of eligible tracked text files. It checks their hashes before the first model call. The selector can search and narrow the scope. It has no editing or execution action. An atomic transition replaces the candidate list with the selected paths and enqueues the editing task or team. A changed input blocks that transition.
2. The worker hashes the selected bytes at submission and checks them again before processing and publication. It also checks the Git HEAD and index identity. It runs the required checks once on the baseline and after each edit batch. A verification-only job uses zero model calls unless the operator requests a [local image assessment](MODEL_ROUTER.md#local-image-assessment). The [coding protocol](MODEL_ROUTER.md#coding-turns) can inspect more source, change the in-memory copy, request optional diagnostics or stop. Only the operator can choose mandatory checks. Extra diagnostics cannot replace them. Keep acceptance tests in read-only files. Passing a weak check such as syntax alone gives no assurance of functional correctness.
3. [Offline verification](DEVELOPER_GUIDE.md#offline-verification-for-coding-jobs) uses fixed syntax parsers or a fresh, isolated filesystem for each command. Build output is discarded between commands. Browser checks serve the selected static files, or one selected Python or JavaScript web module (`--app`) started in a fresh Docker container per viewport. The trusted launcher opens the loopback listener before restricting new sockets. It accepts Python WSGI and ASGI HTTP applications, Node HTTP handlers and Fetch handlers. No chosen source is imported on the host. The app has no network, no published port and a read-only root. A bounded stdio bridge relays only GET, HEAD and small POST requests from the browser's synthetic origin. [Dynamic journeys](CLI_REFERENCE.md#dynamic-browser-journeys) can follow an explicit local link, submit a form and require a matching API response to a click or keyboard activation. Steps target a unique HTML ID, form label or named role. A one-use method and path permit covers each new document. Each viewport starts with fresh state. Checks capture the final desktop and mobile layouts as PNGs. The worker compares each candidate with the baseline locally. The optional changed-pixel limit applies independently at each width. Comparison overlays use the same access checks, cache budget and expiry as the original screenshots. An optional local model can answer a visual question about each final viewport. Both answers must be affirmative. An uncertain answer or an unavailable model blocks the change. These checks do not sign in, navigate to remote sites or establish visual equivalence to a design.
4. The mission queue enforces its normal concurrency and model-attempt budgets. Each coding task lease lasts up to seven minutes. The optional [coding team](MODEL_ROUTER.md#coding-turns) uses separately leased tasks for planning, up to three concurrent authors and integration with independent review. An explicit `--authors` count applies to the initial assignments. With `--distinct-authors`, those tasks claim disjoint model identities before inference. Authors see the same inputs and cannot write to one another’s files. Private drafts are removed on terminal status. The operator can cancel a running job. A lost lease fails the turn. Submit a new job after inspecting the checkout. Automatic retries could repeat model charges or interrupt local edits.
5. The default preview stores only replacement line ranges in a private SQLite table. Oscar can inspect and save the exact verified result for 30 minutes, while it remains the latest turn. Starting a new turn removes the previous candidate. `revise-code` targets one proposed line and carries other preview changes forward for a new check and review. A saved change can opt into a 30-minute checkpoint. It stores the inverse line ranges and names of newly created files privately. Undo requires the same saved digest, inputs, session revision, HEAD and index. Queue maintenance prunes expired candidates. `--apply` grants permission in advance to save the first changed candidate that passes every mandatory check. Both paths compare all inputs before publication and recheck permissions under the queue lock. Each file is replaced atomically. An ordinary failure, including a failed database commit, triggers rollback of unchanged writes. A machine or process crash during a multi-file save can still require manual recovery.
6. Only the owner with current worktree access can retrieve screenshots. `--record-steps` also allows stepping through private thumbnails in the dashboard. They expire after seven days and share a 128 MiB cache across jobs. Histories retain results, file names, hashes, check outcomes and timing. They exclude source bodies, provider responses, raw process output and the review payload. Protect the local data directory and its backups.

#### Model teams

The operator selects **Agentteam** on `/ops/missions`, uses `/uppdrag team` or passes `--team --goal` to [the CLI](CLI_REFERENCE.md#ops-missions). A preview binds the normalized goal, actor, mode, site pair and scope. The operator can require a fixed set of areas or allow the planner to choose from the available project or store checks. A preview never contacts a model. Keep personal information, internal identifiers and secrets out of the goal. `protocol.py` rejects common private data patterns and validates all model outputs against the current role and observations. Pattern checks cannot identify every name or secret.

1. The planner partitions the selected checks into up to four disjoint specialist assignments. Explicitly selected groups and their prerequisites are mandatory. A planner may return `blocked` only when no groups were required and the catalog cannot address the goal.
2. Each specialist selects its own next reads. It may delegate a smaller part to one child. A child cannot delegate again. A parent waits for its child's report. The scheduler shares prerequisite reads across branches and only executes the registered read operations.
3. The reviewer gets the actual observations and root reports. It can ask a specific specialist for a correction or assign an unexamined check in the approved scope to a new specialist, citing the finding that prompted the request. The new specialist sees only that supporting evidence and its own assignment. The reviewer then checks the updated reports. An unresolved objection blocks synthesis.
4. The final model receives the accepted review, reports and observations. It must reference all observed check IDs. References establish which checks the response used. A person still needs to assess the reasoning, warnings and unknowns.

`team.py` commits each validated decision, graph change and task checkpoint in one write transaction. `turns.py` builds an isolated context for each turn. The snapshot contains the goal, objectives, validated conclusions, feedback, evidence IDs and aggregate usage. It omits raw model transcripts. Steering replaces the active graph, discards the old analysis and invalidates outstanding claims. It preserves the original permissions, scope, age, usage and successful reads. Reads are reused only when requested. A previously dispatched call may still cost money after cancellation or steering.

Each mission allows 24 model attempts including retries and fallback, six completed turns per agent, two requested revisions and two goal changes. Model steps have a 90-second deadline within the mission window. An interrupted worker that already reserved a provider call requires an explicit retry. Verify provider spend before retrying as a lost reply can also lose its local cost estimate. Model failures, refusals and disagreement leave completed evidence available.

Mock mode uses deterministic decisions and labels the result as simulated. For live work the model worker needs `AZOM_USE_MOCK=0`, `AZOM_MISSIONS_LIVE_ENABLED=1` and `AZOM_MISSION_MODELS_ENABLED=1` in its process. Other workers continue handling fixed reviews. The [model router](MODEL_ROUTER.md#mission-teams) resolves each role through existing profiles. Specialists and reviewers use `wp_code_deep` so schema failures can escalate to the remaining coding slots. Reviewers cannot use a specialist's model. A failed ChatGPT or xAI attempt stays in the recorded failure list even when OpenRouter later supplies the decision. Corrections, additional specialists and final synthesis also exclude previous reviewer models. If no eligible route remains the task fails explicitly.

### 1.5 WordPress 4-Stage Staging Mirror Promotion & Change Vault State Machine

```mermaid
stateDiagram-v2
    [*] --> draft: Create wr-* Workspace
    draft --> checks_incomplete: Edit Work Tree
    checks_incomplete --> tests_passed: Stage 1 Checks Pass (Static / PHP Lint / Sandbox)
    tests_passed --> checks_incomplete: Work Files Edited

    tests_passed --> staging_deployed: Stage 2 Oscar deploy-staging (Safety Guard + Hash Pin)
    staging_deployed --> checks_incomplete: Work Hash Drift (Auto-Invalidate)
    staging_deployed --> tests_passed: Stage 3 Human staging-reject (Optional Vault Rollback)

    staging_deployed --> staging_approved: Stage 3 Jonatan/Oscar staging-approve (7-Day TTL, Never Agent)
    staging_approved --> checks_incomplete: Work Hash Changed or TTL Expired
    staging_approved --> tests_passed: Human staging-reject

    staging_approved --> deployed: Stage 4 Oscar promote-prod (Fresh Snapshot + Canary Check)
    deployed --> rolled_back: Canary Fail Auto-Rollback or Oscar Vault Rollback

    note right of staging_deployed
        Requires azom-staging-guard GET /staging/safety
        and Bridge v2.3.0 base_sha256 + work_sha256 pin
    end note
```

### 1.6 Model Router Failover & Web Search PII/SSRF Firewall

#### 1.6a Model Router Failover & Circuit Breaker

```mermaid
flowchart LR
    Call["Domain Caller -> llm.py"] --> Prof["profiles.py (9 Task Profiles + prompts.yaml + AZOM_NATIVE_TOOLS)"]
    Prof --> CB{"circuit_breaker.py (model_router_health.json)"}
    CB --> R1["1. chatgpt_oauth (Azom Refresh)"]
    R1 -- "Auth / RateLimit / Open" --> R2["2. xai_grok_build (Opt-In Delegated)"]
    R2 -- "Fail / Disabled" --> R3["3. xai_api_key (Opt-In Direct)"]
    R3 -- "Fail / Disabled" --> R4["4. openrouter ($100 Cap in limits.yaml)"]
    R4 -- "Exhausted / Open" --> Fallback["Deterministic Template Fallback (Failure Recorded Honestly)"]
    R1 -->|"OK"| Tel["telemetry.jsonl (Tokens + Native Tool Count; Zero Bodies/Args)"]
    R2 -->|"OK"| Tel
    R3 -->|"OK"| Tel
    R4 -->|"OK"| Tel
```

#### 1.6b Web Search & Deep Research PII/SSRF Firewall Pipeline

```mermaid
flowchart LR
    Req["Query or URL (Clarify Scoped)"] --> FW["OutboundQueryFirewall (No PII, Secrets, Internal IDs/Hosts; <=250 / <=2048 Chars)"]
    FW --> Gate{"AZOM_USE_MOCK=0 and Process Live Gate?"}
    Gate -- "Mock" --> MockProv["MockSearchRoute (Offline Fixtures)"]
    Gate -- "Live" --> Cache["web_search_cache.sqlite3 + $25 External Cap"]
    Cache --> SRouter["SearchRouter + search_router_health.json Breaker"]
    SRouter --> Prov["Providers: Parallel, Exa, Brave, Tavily, SearXNG"]
    Prov --> HttpGuard["_http_guard.py (Single-Lookup DNS Pin, No Proxy, Strict TLS, Bounded Decompress)"]
    HttpGuard --> San["sanitizer.py (Nonce-Framed UNTRUSTED_WEB_DATA Boundary)"]
    San --> Pool["ResearchWorkerPool (research_jobs.sqlite3 + research_artifacts/)"]
```

---

## 2. Complete Component Atlas

### 2.1 Core Platform & Governance (`skills/ecom_ops/` root — 40 modules)

| Module Group | Modules | What It Does & How It Works | Why It Exists | Dependencies | Security & HITL Gates |
|--------------|---------|-----------------------------|---------------|--------------|-----------------------|
| **Entry & Config** | `__init__.py`, `__main__.py`, `cli.py`, `launcher.py`, `config.py`, `profile.py`, `prompts.py`, `runtime_env.py`, `runtime_profile.py`, `feature_flags.py` | Exposes `azom-ecom-ops` (`3.0.0`), CLI parser (`135` parser nodes), startup preflight launcher (`--check`, `--init-env`, `--target`), YAML config loaders (`AppConfig`, `profile.yaml`, `prompts.yaml`), and `runtime_env.py` process-vs-overlay resolution. | Separates declarative read-only config (`AZOM_CONFIG_DIR`) from writable runtime toggles (`runtime.env`, `feature_flags.json`) while protecting safety-critical env flags. | `PyYAML`, `config/*.yaml`, `AZOM_DATA_DIR/{runtime.env,secrets.env,feature_flags.json}`, `AZOM_NULL_SEND`. | `runtime_env.py` locks **46** `PROTECTED_OVERLAY_KEYS` against dashboard `runtime.env`/`secrets.env` overrides; `runtime_profile.py` enforces `--null-send` / `AZOM_NULL_SEND`. |
| **RBAC, Security & Audit** | `rbac.py`, `security.py`, `audit.py`, `escalation.py`, `telemetry.py`, `budget.py`, `json_logging.py` | Implements `Permission` (**22** enums) and `ROLE_PERMISSIONS` (`viewer`/`read_only`, `operator`, `full_admin`), input validators & secret redaction (`redact_secrets`), structured JSONL audit/escalation/telemetry streams, and OpenRouter `$100` budget pacing. | Enforces least-privilege separation between Jonatan (`viewer`), automated `agent` (`operator`), and Oscar (`full_admin`), while preventing token/PII leaks into logs or telemetry. | `config/rbac.yaml`, `config/limits.yaml`, `AZOM_DATA_DIR/{audit.jsonl,escalations.jsonl,telemetry.jsonl}`. | Every mutating CLI/dashboard/bot action calls `require_permission`; `security.py` blocks shell metacharacters and scrubs Woo/WP/OAuth/API secrets. |
| **LLM & Loop Governance** | `llm.py`, `agent_loop_controller.py`, `read_scheduler.py`, `skill_loader.py` | `llm.py` facades `ModelRouter`; `agent_loop_controller.py` provides stdlib-only `DynamicLoopController` across **5** profiles (`wp_file`, `wp_file_pre_clarify`, `wp_drift`, `fast_read`, `non_wp_read`) with progress-earned budget extensions, transient retries, chunked-read exemptions, and anti-loop/stagnation breakers; `skill_loader.py` parses **17** `skills/*/SKILL.md` cards. | Prevents runaway LLM tool loops, isolates provider routing from callers, and enforces progressive disclosure of specialized playbooks/skills. | `model_router/*`, `config/loop_controller.yaml`, `skills/*/SKILL.md`. | Zero imports from `bot` or `wp_ops` in `agent_loop_controller.py`; `llm.py` enforces prompt-injection boundaries and never hides route failures. |
| **Health, GC & Eval** | `ops_gc.py`, `ops_status.py`, `runtime_health.py`, `healthcheck.py`, `smoke.py`, `soak_preflight.py`, `order_context.py`, `kpis.py`, `classify_eval.py`, `draft_eval.py`, `drift_check.py`, `trends.py` (+ 3 deprecated V1 shims) | `ops_gc.py` prunes expired `wr-*` workspaces (respecting grace hours), ephemeral `pv-*` dirs, inbound media, expired SQLite proposals/pins, `shop_intel` runs, and gzips oversized JSONL logs. `runtime_health.py` maintains bounded 200-entry `runtime_errors.jsonl` and read-only snapshots (poller lease, queues, breakers, OAuth TTL, disk). Eval tools measure KPIs, classification/draft quality, and preflight readiness. | Keeps single-host CX22/CPX21 disk and SQLite healthy unattended, gives Oscar one-glance ops visibility (`/ops/runtime`, `/ops`), and ensures readiness/soak checks never fabricate green state. | `AZOM_DATA_DIR` DBs & logs, `last_case_poll.json`, `integrations/woocommerce.py` (`order_context`), `cases/store.py`. | `ops_gc` refuses symlinks and enforces strict `data_dir` containment; `runtime_health` redacts URLs, Bearer tokens, and API keys and never returns token values; `soak_preflight` always keeps `soak_complete: false`. |

### 2.2 Domain Actions (`skills/ecom_ops/actions/` — 7 modules)

- **Modules:** `order_status.py`, `product_desc.py`, `support.py`, `mail.py`, `ssh_ops.py`, `marketing.py` (plus `__init__.py`).
- **What it does & How it works:** Implements core operational verbs shared by CLI, Dashboard, and Bot: WooCommerce order status validation/updates (`order_status`), multi-language `sv`/`no`/`dk` product copy generation enriched optionally with `research` briefs and `SHOP_INTEL_CONTEXT` (`product_desc`), support message classification + template-fallback drafting + abuse escalation (`support`), mail send/fetch/reply wrappers (`mail`), exact-allowlist read-only SSH health inspection (`ssh_ops`), and Google Ads/GA4/Merchant digest/suggest/queue flows (`marketing`).
- **Why it exists:** Decouples business logic and input/RBAC validation from UI/transport layers so CLI, Bot, and Dashboard enforce identical rules.
- **Dependencies:** `integrations/{woocommerce,mail*,ssh,ga4,google_ads,merchant}`, `llm.py`, `shop_intel`, `research`, `marketing/*`, `rbac.py`, `security.py`, `audit.py`.
- **Security & HITL gates:** `ssh_ops` rejects shell metacharacters and disables live SSH unless `AZOM_SSH_READ_ENABLED=1` + pinned `known_hosts` + non-root key; `marketing` mutates stay gated behind kill-switches and Oscar `MARKETING_MUTATE`; `mail` respects `AZOM_NULL_SEND`.

### 2.3 Cases 2.0, Path B & Shadow Live Ledger (`skills/ecom_ops/cases/` — 14 modules)

- **Modules:** `service.py`, `store.py`, `ingest.py`, `drafting.py`, `suggest.py`, `approve.py`, `auto_send.py`, `shadow_report.py`, `calibration.py`, `mailbox_probe.py`, `mailboxes.py`, `results.py`, `retention.py` (plus `__init__.py`).
- **What it does & How it works:** `ingest.py` polls enabled mailboxes (`mailboxes.py` / `config/mailboxes.yaml`), threads messages by headers (`In-Reply-To`, `References`, `Message-ID`), resolves WooCommerce context (`order_context.py`), classifies intent, generates LLM/template drafts enriched with `SHOP_INTEL_CONTEXT` (`drafting.py`), evaluates Path B `suggest_approve` (`★` only for `order_status`/`shipping` above threshold with `order_id`, never `return`/`billing`/`abuse`), and stores cases in SQLite WAL `cases.db`. `approve.py` transitions `open -> sending -> replied` and sends threaded replies. `shadow_report.py` and `calibration.py` analyze null-send shadow decisions and redacted classify accuracy; `retention.py` enforces GDPR age purges.
- **Why it exists:** Automates triage and draft preparation to cut support time while guaranteeing zero unapproved customer emails leave the system.
- **Dependencies:** `config/cases_ai.yaml`, `config/mailboxes.yaml`, `integrations/mail*`, `actions/support.py`, `order_context.py`, `shop_intel`, `research`, `AZOM_DATA_DIR/cases.db`, `last_case_poll.json`.
- **Security & HITL gates:** `ingest.py` never calls `approve.py`; `approve.py` enforces `Permission.CASE_REPLY` and refuses when `AZOM_NULL_SEND=1`; `auto_send.py` keeps `auto_send_enabled: false` + `AZOM_AUTO_SEND_KILL` and is **not wired** into poll; `shadow-report` and `retention-purge` require Oscar (`ADMIN`); NO/DK mailboxes remain `enabled: false`.

### 2.4 Dual-Channel Bot Runtime (`skills/ecom_ops/bot/` — 38 modules)

- **Modules:**
  - *Transport & Persistence:* `__main__.py`, `actors.py`, `store.py`, `job_store.py`, `messenger_adapter.py`, `messenger_queue.py`, `telegram_transport.py`, `telegram_oauth.py`.
  - *Conversation Brain & UX:* `handlers.py`, `handlers_callbacks.py`, `mission_handlers.py`, `session_handlers.py`, `handlers_cases_mail.py`, `handlers_clarify_media.py`, `chat_agent.py`, `chat_stream.py`, `dialog_state.py`, `change_clarifier.py`, `quick_replies.py`, `progress_events.py`, `reply.py`, `recovery.py`, `steer_router.py`, `dashboard_links.py`, `openclaw_commands.py`.
  - *Domain Bridges:* `catalog.py`, `site_content.py`, `dialog_actions.py`, `wp_handlers.py`, `wp_intents.py`, `wp_session.py`, `wp_turn.py`, `seo_handlers.py`, `shop_intel_handlers.py`, `page_review_job.py`, `page_review_runtime.py`.
- **What it does & How it works:** `bot/__main__.py` runs Telegram long-polling (`getUpdates`) into a durable `telegram_jobs.sqlite3` inbox, dispatching up to 3 concurrent read tasks per chat (`AZOM_TELEGRAM_WORKERS`, default 2 / max 4) while serializing writes via `bot_resource_locks`, plus periodic `ops_gc`. Messenger events enter `POST /webhooks/messenger` -> `messenger_jobs.sqlite3` (`mid` dedup, async worker, `typing_on`, 1950-char chunking). Both channels share `BotHandler` (`handlers.py`). `dialog_state.py` performs two-stage routing (Stage 0 deterministic escape hatches -> Stage 1A 45-min `ACTIVE_WP_STICKY_TTL_SECONDS` stickiness -> optional Stage 1B subscription-only semantic classifier) and maintains a zero-PII `TaskScratchpad` (`<= 1500 B`, 5 attempts). `change_clarifier.py` extracts `<clarify>` blocks (max 3 rounds, `cl-*` proposals). `chat_agent.py` + `wp_turn.py` execute bounded `DynamicLoopController` tool loops, `chat_stream.py` (`_SafeTextStream`) strips tool JSON/control tags/preambles, `progress_events.py` updates Telegram `LiveStatusBoard` in-place, and `quick_replies.py` attaches 1–2 non-mutating `qr:*` choices when appropriate.
- **Why it exists:** Gives Jonatan and Oscar fast mobile chat operations (Messenger daily driver, Telegram power workspace) without sacrificing concurrency isolation, auditability, or HITL safety.
- **Dependencies:** `telegram_jobs.sqlite3`, `messenger_jobs.sqlite3`, `messenger_proposals.sqlite3`, `{telegram,messenger}_state.json`, `telegram_access.json`, `agent_loop_controller.py`, `llm.py`, `config/prompts.yaml`, all domain services.
- **Security & HITL gates:** Fail-closed allowlists & actor maps in live mode (`TELEGRAM_ALLOWED_CHAT_IDS`, `TELEGRAM_ACTOR_MAP`, `MESSENGER_ALLOWED_PSIDS`, `MESSENGER_ACTOR_MAP`); write proposals stored in `bot_proposals` bound to `(actor, domain/market, target_id, expiry)` for single-use atomic consumption; `quick_replies.py` rejects mutators/slash/PII/secrets and suppresses buttons whenever HITL or `<clarify>` is active; free-text `"godkänn"` never sends mail.

### 2.5 Model Router (`skills/ecom_ops/model_router/` — 15 modules) & OAuth (`skills/ecom_ops/oauth/` — 4 modules)

- **Modules:** `model_router/{router,base,catalog,circuit_breaker,errors,profiles,store,streaming,openai_chatgpt,openrouter,xai_api_key,xai_device_login,xai_grok_build,local_inference}.py` and `oauth/{gmail,google_marketing,gsc}.py`.
- **What it does & How it works:** `ModelRouter` routes across `ROUTE_IDS = ("chatgpt_oauth", "xai_grok_build", "xai_api_key", "openrouter")` using **9** task-scoped profiles (`config/model_profiles.yaml` + mtime-reloaded `model_profiles.override.yaml`) and **7** versioned prompts (`config/prompts.yaml`). Supports opt-in native structured tool calling (`AZOM_NATIVE_TOOLS=1`, default `"0"`) with automatic XML bridge fallback when unsupported, plus `circuit_breaker.py` persisted atomically in `model_router_health.json`. `oauth/*` isolate browser OAuth2 state/token lifecycles for Gmail (`oauth/gmail.json`), Google Marketing (`oauth/google_marketing.json`), and read-only GSC (`oauth/gsc.json`).
- **Why it exists:** Prevents single-provider lock-in or OpenRouter `$100` exhaustion from halting operations, keeps ChatGPT OAuth rotation isolated inside Azom, and reports route failures honestly instead of masking them.
- **Dependencies:** `config/model_profiles.yaml`, `config/prompts.yaml`, `config/limits.yaml`, `AZOM_DATA_DIR/{model_router_health.json,model_router_status.json,oauth/*.json}`, `telemetry.py`.
- **Security & HITL gates:** Never reads/copies Grok Build `auth.json`; never logs tokens, auth codes, tool arguments, or raw provider bodies; Oscar `/oscar/models/test` disables fallback so broken routes fail visibly; `openai_chatgpt.py` enforces Azom-owned refresh without touching unrelated OAuth clients.

### 2.6 Marketing Ledger & Guardrails (`skills/ecom_ops/marketing/` — 4 modules)

- **Modules:** `config.py`, `kill_switch.py`, `suggest_store.py` (plus `__init__.py`).
- **What it does & How it works:** Loads `config/marketing.yaml`, checks kill-switch env flags, and persists marketing waste/pacing/consistency suggestions in `marketing_suggests.jsonl` alongside live-read GA4 `runReport` and Google Ads GAQL digests reconciled with WooCommerce order revenue.
- **Why it exists:** Keeps WooCommerce order revenue separated from Ads-attributed ROAS and modeled GA4 revenue while enabling Jonatan to propose optimizations without exposing live campaign mutation.
- **Dependencies:** `config/marketing.yaml`, `integrations/{ga4,google_ads,marketing_live,merchant,woocommerce}`, `AZOM_DATA_DIR/marketing_suggests.jsonl`, `AZOM_GA4_PROPERTY_IDS`, `AZOM_GADS_CUSTOMER_IDS`.
- **Security & HITL gates:** Empty `AZOM_GA4_PROPERTY_IDS` / `AZOM_GADS_CUSTOMER_IDS` fail closed in live mode; `AZOM_ADS_MUTATE_KILL`, `AZOM_GA_MUTATE_KILL`, and `AZOM_MP_KILL` block mutations/Measurement Protocol; suggestion build/deny requires `MARKETING_SUGGEST`, approve requires Oscar `MARKETING_MUTATE`.

### 2.7 Web Search & Async Deep Research (`skills/ecom_ops/research/` — 13 modules)

- **Modules:** `__init__.py` (`ResearchService`), `config.py`, `models.py`, `profiles.py`, `budget.py`, `firewall.py`, `sanitizer.py`, `clarifier.py`, `evaluator.py`, `engine.py`, `store.py`, `tools.py`, `worker.py`.
- **What it does & How it works:** Implements synchronous web search/fetch (`web_search`, `web_fetch_extract`) and asynchronous deep research jobs (`res-*` via `web_research_start`, `web_research_status`, `web_research_get`) across **13** `SearchProfile` presets and **5** canonical `RESEARCH_TOOL_SCHEMAS`. `OutboundQueryFirewall` validates queries (`<= 250` chars) and URLs (`<= 2048` chars), blocking PII, secrets, internal IDs (`wr-*`, `pr-*`, etc.), and internal hosts. `ResearchWorkerPool` leases SQLite jobs (`research_jobs.sqlite3`), runs planner/search/evaluator/synthesizer stages, caches results (`web_search_cache.sqlite3`), and exports verified source-cited artifacts (`research_artifacts/`).
- **Why it exists:** Enables competitive, regulatory, technical, and SEO vendor research without leaking store/customer PII or burning the OpenRouter support LLM budget.
- **Dependencies:** `config/research.yaml`, `integrations/search/*`, `integrations/_http_guard.py`, `llm.py` (`research_planner`, `research_synthesizer`), `AZOM_DATA_DIR/{research_jobs.sqlite3,web_search_cache.sqlite3,search_router_health.json,research_artifacts/}`.
- **Security & HITL gates:** Live egress requires `AZOM_USE_MOCK=0` + process-env `AZOM_WEB_SEARCH_ENABLED=1` / `AZOM_WEB_FETCH_ENABLED=1` / `AZOM_RESEARCH_ENABLED=1` (protected in `PROTECTED_OVERLAY_KEYS`) and kill-switches unset (`AZOM_WEB_SEARCH_KILL`, `AZOM_RESEARCH_KILL`); isolated `$25` monthly external cap (`cost_usd=0.0`); all fetched content enters prompts inside nonce-framed `<<<UNTRUSTED_WEB_DATA nonce=...>>>`.

### 2.8 WordPress Site Ops, Toolbox, Staging Mirror & Change Vault (`skills/ecom_ops/wp_ops/` — 99 modules)

- **Subsystems:**
  - *Core Service, Registry & Ledger:* `service.py`, `policy.py`, `registry.py`, `config.py`, `connectors.py`, `credentials.py`, `locks.py`, `models.py`, `pii.py`, `store.py`, `ssh_settings.py`, `backup.py`, `health.py`, `change_ledger.py`, `rollback_service.py`, `deploy_orchestrator.py`, `staging_promotion.py`.
  - *File & Plugin Ops:* `files.py`, `file_changes.py`, `file_paths.py`, `file_plans.py`, `file_policy.py`, `file_transport.py`, `plugin_service.py`, `plugin_policy.py`, `plugin_plans.py`, `plugin_exec.py`, `plugin_diagnostics.py`.
  - *Pure-Python Intelligence & Playbooks:* `code_index.py`, `static_checks.py`, `source_scan.py`, `search.py`, `theme_json.py`, `woo_templates.py`, `wporg_intel.py`, `html_sanitize.py`, `playbooks.py` (**23** `PLAYBOOK_TOPICS`), `agent_tools.py`.
  - *Review Workspaces (`wp_ops/review/*`) & Tool Runtime (`wp_ops/tools/*`):* Isolated `wr-*` workspace lifecycle (`base/`, `work/`, `origin/`, `artifacts/`), `wp-review-catalog` v1 checks, local PHP/sandbox/browser preview + `preview_overlay.json` shim + multimodal self-check, and **119** registered tools across eight groups (workspace 44, drift_analysis 30, preview_catalog 14, seo 11, i18n 7, web_research 6, shop_intel 4, fe_plan 3).
- **What it does & How it works:** `registry.py` loads 1:1 paired site definitions (`azom-no <-> azom-no-staging` in `config/wp_sites.yaml`; `mock-shop <-> mock-staging` in `config/wp_sites.mock.yaml`) with isolated `WP_SECRET_*`, `WP_BRIDGE_SECRET_*`, and `WOO_SECRET_*` refs. Chat agents inspect live/mock sites via read-only tools and build/validate code, `page_draft.json`, and `product_edits.json` inside `wr-*` sandboxes. `StagingPromotionService` enforces the mandatory 4-stage pipeline (`tests_passed` -> Oscar `staging_deployed` with Bridge safety check -> Jonatan/Oscar `staging_approved` 7-day TTL -> Oscar `deployed` with Change Vault snapshot & canary rollback). `PluginOpsService` plans canary/policy plugin updates (`plu-*`), autoupdate policies (`pau-*`), and WSOD quarantine/recovery (`plr-*`).
- **Why it exists:** Allows rapid AI-assisted theme, plugin, UI, and WooCommerce work while eliminating direct-to-production breakage, cross-site credential leakage, and unrecoverable WSODs.
- **Dependencies:** `config/wp_sites*.yaml`, `integrations/wp/*`, `integrations/wordpress.py`, `integrations/woocommerce.py`, `AZOM_DATA_DIR/{wp_ops_state.json,wp_review_plans.json,wp_workspaces/,wp_change_ledger.sqlite3,wp_staging_safety.json,wp_plugin_*.json}`.
- **Security & HITL gates:** Zero deploy/promote tools in `TOOL_REGISTRY`; `AZOM_WP_STAGING_FIRST_REQUIRED=1`, `AZOM_WP_STAGING_SAFETY_REQUIRED=1`, `AZOM_WP_STAGING_DEPLOY_ENABLED=0`, `AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=0`, `AZOM_WP_FILES_SSH=0`, `AZOM_WP_SANDBOX=0`, `AZOM_WP_LIVE_PREVIEW=0` all protected in `PROTECTED_OVERLAY_KEYS`; legacy `fe-*` prod deploy returns `BackupNotVerified`; full-site DB restore returns `RestoreNotInMvp`; agent cannot self-approve staging (`actor != "agent"`).

### 2.9 SEO Studio (`skills/ecom_ops/seo/` — 17 modules)

- **Modules:** `service.py` (+ `service_audits.py`, `service_campaigns.py`, `service_proposals.py`), `models.py`, `constants.py`, `policy.py`, `technical.py`, `html_audit.py`, `content_audit.py`, `crawl_audit.py`, `planner.py`, `vendors.py`, `research_bridge.py`, `digest.py`, `store.py`.
- **What it does & How it works:** Audits WordPress/WooCommerce sites (`technical`, `onpage`, `media`, `content`, `parity`, `deep_crawl`) across SE/NO/DK via `azom-ops-bridge` (`/seo/{overview,entities,meta,media}`) and optional read-only GSC (`integrations/gsc.py`). Proposes single (`seof-*` / plan) and batch (`seob-*`) SHA-256 hash-pinned meta/alt changes backed by Change Vault single + batch rollback. Generates strategies, campaigns, autonomous `autopilot` briefs (`research_bridge.py` via `seo_content_radar`/`seo_vendor_vetting`), and white-hat Nordic link packages (`seol-*`) with `vendors.py` vetting rubric (7 anti-PBN hard-rejects, SE/DK/NO SEK floors, cumulative anchor-mix guardrails, MD/JSON/CSV exports).
- **Why it exists:** Centralizes technical SEO, Nordic market parity, and white-hat outreach governance under strict Change Vault rollback and spend/RBAC guardrails.
- **Dependencies:** `integrations/wp/bridge_client.py`, `integrations/gsc.py`, `wp_ops/change_ledger.py`, `research/`, `AZOM_DATA_DIR/seo_studio.sqlite3`.
- **Security & HITL gates:** Live SEO writes require `AZOM_USE_MOCK=0` + `AZOM_SEO_WRITE_ENABLED=1` (`AZOM_SEO_KILL` unset) + Oscar `WP_OPS_ADMIN` SHA-256 approval; GSC requires `AZOM_GSC_ENABLED=1` (`AZOM_GSC_KILL` unset); link package approval (`approved`/`ordered`) requires Oscar `MARKETING_MUTATE` and never executes external purchases.

### 2.10 Webshop Intelligence (`skills/ecom_ops/shop_intel/` — 8 modules)

- **Modules:** `service.py`, `config.py`, `models.py`, `collectors.py`, `analyzer.py`, `context_builder.py`, `store.py` (plus `__init__.py`).
- **What it does & How it works:** Runs `full`, `quick`, or `security` zero-PII store learning passes across **7** domains (`platform_rules`, `catalog_pricing`, `theme_architecture`, `brand_voice_copy`, `policies_legal`, `plugins_ecosystem`, `security_posture`) via read-only WooCommerce, WP REST, and Bridge signals (`collectors.py`). Computes `security_score` (`0–100`), detects cross-run diffs (`sid-*`) and findings (`sif-*`) in `shop_intel.sqlite3`, writes atomic zero-PII `shop_intel_artifacts/<site_id>/latest.{json,md}`, and builds budget-capped nonce-framed `SHOP_INTEL_CONTEXT` blocks (`context_builder.py`) across **6** purposes (`support_draft`, `product_copy`, `wp_coder`, `chat_general`, `seo`, `security_audit`).
- **Why it exists:** Gives drafting, chat, WP coding, and security audits accurate, up-to-date store facts (shipping thresholds, return policies, theme/plugin stack, security drift) with zero LLM cost (`cost_usd=0.0`) and zero customer PII.
- **Dependencies:** `config/shop_intel.yaml`, `integrations/{woocommerce,wordpress,wp/bridge_client}`, `wp_ops/registry.py`, `AZOM_DATA_DIR/{shop_intel.sqlite3,shop_intel_artifacts/}`.
- **Security & HITL gates:** Live collection requires `AZOM_USE_MOCK=0` + process-env `AZOM_SHOP_INTEL_LIVE_ENABLED=1` (`AZOM_SHOP_INTEL_KILL` unset/`0`, both in `PROTECTED_OVERLAY_KEYS`); `AZOM_SHOP_INTEL_INJECT=0` disables prompt injection; schedule updates require Oscar (`WP_OPS_ADMIN`/`RESEARCH_ADMIN`).

### 2.11 External Integrations Layer (`skills/ecom_ops/integrations/` — 59 modules)

- **Subsystems:**
  - *Shared HTTP Guard (`_http_guard.py`, `_http_transport.py`):* Stdlib HTTP/TLS layer performing single-lookup DNS resolution + dual-stack IP pinning, SSRF blocking (loopback, RFC1918, CGNAT, link-local/metadata, NAT64/6to4/Teredo, reserved TLDs), zero ambient proxy inheritance, manual hop-by-hop redirect re-validation, and bounded streaming decompression.
  - *Store, Mail, SSH & Webhooks:* `woocommerce.py`, `wordpress.py`, `webhooks.py` (HMAC-SHA256), `ssh.py`, `mail.py`, `mail_threading.py`, `mail_providers/{models,memory,graph,smtp_imap,pop3}.py`.
  - *Marketing & GSC:* `ga4.py` (`runReport`), `google_ads.py` (GAQL), `gsc.py` (`webmasters.readonly`), `marketing_live.py`, `merchant.py`.
  - *Search Router (`search/*`):* `router.py`, `circuit_breaker.py`, `fetcher.py`, `providers/{mock,parallel,exa,brave,tavily,searxng}.py`.
  - *WordPress Execution & Sandbox (`wp/*` + compat facades):* `bridge_client.py` (HMAC + `BridgeHostMismatch`), `sftp_transport.py` & `sftp_deploy_transport.py` (key-only, host-pinned, `open_batch()`, WSOD quarantine), `local_runtime.py`, `runtime_fetch.py`, `cdp_browser.py`, `preview_capture.py`, `sandbox_smoke.py`, `php_lint.py`, `wporg_client.py`.
- **Why it exists:** Centralizes all outbound network/SSH/filesystem boundaries so domain modules never construct raw HTTP clients or shells directly.
- **Security & HITL gates:** Every live connector honors `AZOM_USE_MOCK`, process-env enable gates, strict timeouts, and secret redaction before returning data to domain callers.

### 2.12 Dashboard Web App & CSP-Strict Frontend (`infrastructure/dashboard/`)

- **Modules:** `app.py`, `auth.py`, `webhooks.py`, `health_routes.py`, `core_routes.py`, `cases_routes.py`, `marketing_routes.py`, `oauth_routes.py`, `google_oauth_routes.py`, `oscar_routes.py`, `research_routes.py`, `mission_routes.py`, `session_routes.py`, `seo/{audit_routes,campaign_routes,proposal_routes,common}.py`, `shop_intel_routes.py`, `wp/{sites_routes,files_routes,ssh_routes,preview_routes,review_routes,plugins_routes,changes_routes,common}.py`, `wp_routes.py`, `frontend/`, `templates/`, `static/`.
- **What it does & How it works:** `app.py` registers **184** Flask routes (**183** non-static) served via Waitress in production (`127.0.0.1:8080`). `frontend/` builds Tailwind CSS v4 and syncs `@alpinejs/csp` + self-hosted WOFF2 fonts (`Sora`, `Source Sans 3`, `JetBrains Mono`) into `static/` at build time — zero Node required at runtime. `templates/base.html` and `_ui.html` provide navigation, command palette, and HITL confirmation modals.
- **Why it exists:** Serves as the human system of record for Jonatan and Oscar while exposing public liveness/readiness probes, token-gated `/metrics`, and HMAC-authenticated webhooks.
- **Security & HITL gates:** Strict CSP (`default-src 'self'; script-src 'self'; object-src 'none'; frame-ancestors 'none'`, no `'unsafe-eval'`, no inline scripts/handlers); Basic Auth + session cookies + CSRF on browser POSTs (`DASHBOARD_SECRET_KEY`); `METRICS_SCRAPE_TOKEN` Bearer on `/metrics`; HMAC on `/webhooks/*`; `/ready` fails closed (`503`) when mail is unconfigured or cases poll is stale.

### 2.13 WordPress Sidecar Plugins (`wordpress-plugin/`)

- **`azom-ops-bridge` v2.3.0 (`schema_version: 2`, 13 PHP files, 55 REST route paths / 59 handlers, 15 hooks):**
  - *Includes (`includes/`):* `class-auth.php` (HMAC-SHA256 + DB nonce anti-replay + intra-request memoization + Redis-resilient rate-limit mirrors), `class-health.php` (`SCHEMA_VERSION=2`, pins `home_host`, `wp_environment_type`, `bridge_env`), `class-snapshots.php` (above-webroot Change Vault preference, 1 MiB snapshot cap, atomic `.apply.lock`), `class-ops.php`, `class-plugins.php` (Woo funnel canary paths `/`, `/shop/`, `/cart/`, `/checkout/`), `class-seo.php` (Yoast/RankMath/AIOSEO 5.x/SEOPress + media alt + Elementor/Term SEO), `class-staging.php` (`GET /staging/safety`, `GET /files/manifest` up to `500` files, `GET /pages/read`, `POST /pages/upsert` with `dry_run`, `403 prod_publish_requires_explicit_flag`, `409 page_drift_detected`, `_azom_page_css` `wp_head` hook, `POST /products/conditional-update` with `409` CAS concurrency + `operation_id` replay, and `POST /staging/order-confirmation-test` staging-only 9-scenario check), `class-translations.php`, `class-diagnostics.php`, `class-jobs.php`, plus `azom-ops-bridge.php` and `uninstall.php`.
  - *Build tooling:* `bin/build-wp-bridge-plugin.py` produces deterministic ZIPs and `manifest.json` after static PHP security checks.
- **`azom-staging-guard` v1.0.0 (`wordpress-plugin/azom-staging-guard/azom-staging-guard.php`, 11 hooks):**
  - *Mechanics:* MU-plugin activating strictly when `WP_ENVIRONMENT_TYPE === 'staging'` (or `AZOM_STAGING_GUARD_FORCE`). Sinks `wp_mail` (`pre_wp_mail`), disables WooCommerce emails & webhooks, strips live payment gateways (`woocommerce_available_payment_gateways`), forces `blog_public = 0` + `Disallow: /` `robots_txt` + `X-Robots-Tag: noindex, nofollow`, and injects the `"STAGING-KOPIA — Ej produktion"` admin bar banner.

### 2.14 Configuration, Scripts, Systemd, Docker & Reverse Proxy

- **`config/` (18 files):** Declarative YAML/JSON policies for sites, RBAC, mailboxes, OpenRouter budget, Cases AI, Marketing, WP live/mock paired sites, Research (`13` profiles), Shop Intel (`7` domains), Model Profiles (`9` profiles), Prompts (`7` prompts), Loop Controller (`5` profiles), Profile, Integrations, Dashboard (reserved), Baseline example, and Customer metadata.
- **`bin/` (23 scripts):** Installers (`install.sh`, `install-ubuntu26.sh`, `bootstrap-ubuntu24.sh`), runtime launchers (`launch.sh`, `launch.ps1`, `dashboard.sh`, `start-dashboard.sh`, `dedicated-bot.sh`, `ecom-automation.sh`, `spinup.sh`), scheduled job runners (`cases-poll.sh`, `daily-brief-azom.sh`, `shop-intel.sh`, `backup-azom-data.sh`), verification/soak (`healthcheck.sh`, `systemcheck.sh`, `mock-soak-azom.sh`, `mock-marketing-azom.sh`), and WP tooling (`build-wp-bridge-plugin.py`, `fetch-wp-runtime.py`, `wp-staging-sync.sh`).
- **`infrastructure/`:** **12** systemd units (`7` `.service`, `5` `.timer`), **3** Docker Compose stacks (`docker-compose.yml`, `docker-compose.prod.yml` `azom-agent:3.0`, `docker-compose.staging-wp.yml` MariaDB 11 + WP 6.7 PHP 8.3 + WP-CLI), **2** Nginx configs (`dashboard.azom.no.conf`, `staging.azom.no.conf`), and **2** Caddy configs (`Caddyfile`, `Caddyfile.staging.example`).

### 2.15 Missions, Agent Sessions & Coding Jobs (`skills/ecom_ops/orchestration/` — 38 modules)

Behavior, limits and recovery rules are in section 1.4, from [Parallel store reviews](#parallel-store-reviews) to [Model teams](#model-teams). This entry is the module map.

- **Modules:**
  - *Scheduler & state:* `__init__.py` (`MissionService`, `GROUPS`, `MissionError`), `service.py`, `store.py`, `state.py`, `worker.py`, `specialists.py`, `cli.py`.
  - *Model teams:* `team.py`, `protocol.py`, `decision_schema.py`, `driver.py`, `turns.py`, `simulation.py`.
  - *Project catalog (15 areas):* `project.py`, `capabilities.py`, `operations.py`, `platforms.py`, `engineering.py`.
  - *Agent sessions & review:* `sessions.py`, `thread_cli.py`, `handoffs.py`, `clarifications.py`, `artifact_review.py`.
  - *Git workspaces & coding jobs:* `workspaces.py`, `repositories.py`, `coding.py`, `code_files.py`, `code_scout.py`, `code_team.py`, `code_pipeline.py`, `code_decisions.py`, `code_review.py`, `command_box.py`, `app_box.py`, `app_runtime.py`, `browser_check.py`, `visual_diff.py`, `visual_review.py`.
- **What it does & How it works:** `service.py` plans and starts actor-scoped missions. `store.py` keeps mission snapshots, per-step claims, sessions, replay keys, private code previews, undo checkpoints and screenshots in `AZOM_DATA_DIR/missions.sqlite3` (SQLite WAL). `worker.py` dispatches ready steps through the shared read pool, in the dashboard and Telegram daemons or in a foreground CLI `wait`. `team.py` and `protocol.py` validate every model decision against the current role, scope and observations. `simulation.py` supplies the deterministic mock team. `sessions.py` chains missions into `ses-*` conversations. `coding.py` verifies an in-memory copy before any write to a session worktree.
- **Why it exists:** Lets Jonatan and Oscar run several bounded reviews in parallel, get an independently reviewed proposal instead of one unchecked model answer, and lets Oscar try a code change in an isolated checkout with mandatory checks.
- **Dependencies:** `read_scheduler.py`, `wp_ops` `READ_ONLY_TOOLS` and `PARALLEL_SAFE_TOOLS`, `model_router` (`complete_profile`, `local_inference.py`), `rbac.py`, local `git`, optional Bubblewrap or a digest-pinned Docker image, optional Playwright (`pip install .[visual]`), `AZOM_DATA_DIR/{missions.sqlite3,agent-workspaces/,agent-repositories/}`.
- **Security & HITL gates:** Mock mode needs no flag. Live work needs `AZOM_USE_MOCK=0` and process-env flags that must be exactly `1`: `AZOM_MISSIONS_LIVE_ENABLED`, `AZOM_MISSION_MODELS_ENABLED` (model calls), `AZOM_AGENT_WORKTREES_ENABLED` and `AZOM_AGENT_CODING_ENABLED`. They are outside the overlay allowlist and ignore `feature_flags.json`. Permissions are rechecked on access, before each model attempt or read, and before a result is accepted. Worktrees and coding need `ADMIN` + `CODE_EDIT` (Oscar). No mission, proposal, operator answer or queued question authorizes a send, publish, spend, deploy or code change. There is no host shell, merge, push or deployment. A missing sandbox returns `unavailable` and never falls back to the host.
- **Operations:** `bin/backup-azom-data.sh` takes an online backup of `missions.sqlite3` and excludes `agent-workspaces/` and `agent-repositories/` from the tarball. Session branches live in the source repositories. After a restore to another host, a session whose checkout is missing needs operator inspection. `ops status` reports mission counts under `queues.missions`. The packaged systemd units run with `ProtectSystem=strict` and mount `/opt/azom-agent` read-only, and `git worktree` must write to the repository's `.git`. Worktree sessions and coding jobs therefore need a worker started from a writable Git clone. Fixed reviews, project missions, model teams and sessions without `--worktree` run under the packaged units.

---

## 3. Actors and RBAC

Auth source of truth: `config/rbac.yaml` + `skills/ecom_ops/rbac.py` (**22** `Permission` enums). `config/limits.yaml` → `jonatan_role` is **display-only** in settings UI and never drives permission checks.

| Actor | Role | Granted Permissions (`rbac.py`) |
|-------|------|---------------------------------|
| **Jonatan** | `viewer` (`read_only` alias) | `READ`, `SSH_READ`, `MAIL_READ`, `CASE_REPLY`, `MARKETING_READ`, `MARKETING_SUGGEST`, `WP_OPS_READ`, `WEB_SEARCH`, `RESEARCH_RUN` (+ human staging sign-off `staging-approve`/`staging-reject` via `_is_human_reviewer`) |
| **agent** | `operator` | `READ`, `ORDER_STATUS_UPDATE`, `PRODUCT_DESC_WRITE`, `SUPPORT_REPLY`, `MAIL_READ`, `MAIL_SEND`, `CASE_REPLY`, `SSH_READ`, `MARKETING_READ`, `WP_OPS_READ`, `WP_OPS_OPERATE`, `WEB_SEARCH`, `RESEARCH_RUN` (never `staging-approve` or `promote-prod`) |
| **Oscar** | `full_admin` | All **22** `Permission` enums (`ADMIN`, `MANAGE`, `CODE_EDIT`, `SSH_WRITE`, `MARKETING_MUTATE`, `WP_OPS_ADMIN`, `WP_OPS_RESTORE`, `RESEARCH_ADMIN`, plus all read/operate permissions). Note: `WP_OPS_RESTORE` still refuses full-site DB restore (`RestoreNotInMvp`). |

- **Channel fail-closed gates:** In live mode (`AZOM_USE_MOCK=0`), empty `TELEGRAM_ALLOWED_CHAT_IDS` / `TELEGRAM_ACTOR_MAP` or `MESSENGER_ALLOWED_PSIDS` / `MESSENGER_ACTOR_MAP` denies **all** access; non-empty maps deny unmapped IDs.
- **Oscar-only CLI:** `cases shadow-report`, `cases calibration-export`, `cases calibration-report`, and `cases retention-purge` require `Permission.ADMIN`.

---

## 4. Complete Dashboard Route Table (184 Routes)

Auth modes: `public` (no login), `HMAC` (webhook signature/verify token), `Bearer` (`METRICS_SCRAPE_TOKEN`), `@_auth_required` (Basic Auth or session cookie + CSRF on POST), `@_oscar_required` (`@_auth_required` + `is_oscar`).

### 4.1 Core, Auth, Health, Webhooks & OAuth (41 Routes)

| Route | Methods | Auth / RBAC Gate | Purpose |
|-------|---------|------------------|---------|
| `/favicon.ico` | `GET` | `public` | Embedded SVG favicon |
| `/login`, `/logout` | `GET, POST` | `public` | Session login / logout |
| `/health`, `/live`, `/ready` | `GET` | `public` | Liveness, poll age, budget ratio; `/ready` 503 when stale/unconfigured |
| `/webhooks/woo` | `POST` | `HMAC` (`WOO_WEBHOOK_SECRET`) | Inbound WooCommerce webhook ingest |
| `/webhooks/messenger` | `GET, POST` | `VERIFY_TOKEN` + `X-Hub-Signature-256` | Meta verify + durable async Messenger queue (`messenger_jobs.sqlite3`) |
| `/metrics` | `GET` | `Bearer` (`METRICS_SCRAPE_TOKEN`) | Prometheus-style telemetry metrics (403 if token unset) |
| `/` | `GET` | `@_auth_required` | Overview, nav badges, cached probes |
| `/onboarding`, `/onboarding/status` | `GET` | `@_auth_required` (`is_oscar` filters sensitive status) | Setup checklist & Alpine status JSON |
| `/settings`, `/secrets` | `GET, POST` | `@_auth_required` (`POST` & secrets `is_oscar`) | Non-secret YAML & present/missing secret keys |
| `/interact` | `GET, POST` | `@_auth_required` | Support draft playground (never sends) |
| `/data/telemetry`, `/data/audit`, `/data/escalations` | `GET` | `@_auth_required` | Telemetry, action audit, escalation JSON views |
| `/logs`, `/telemetry` | `GET` | `@_auth_required` | Log & telemetry UI pages |
| `/escalations`, `/manage` | `GET` | `@_auth_required` + `is_oscar` | Oscar escalation JSON & management view |
| `/oauth/gmail/start`, `/oauth/gmail/status` | `GET` | `@_auth_required` | Gmail OAuth consent start & status |
| `/oauth/gmail/callback`, `/oauth/openai/callback`, `/oauth/google/callback`, `/oauth/gsc/callback` | `GET` | OAuth `state`-verified callback | OAuth2 redirect receivers |
| `/oauth/openai/start` | `GET` | `@_oscar_required` | ChatGPT OAuth flow start |
| `/oauth/openai/complete-manual` | `POST` | `@_oscar_required` | Manual ChatGPT OAuth callback completion |
| `/oauth/google/start`, `/oauth/google/status`, `/oauth/google/disconnect` | `GET` / `POST` | `@_oscar_required` | Marketing Google OAuth control |
| `/oscar/google`, `/oscar/google/ga4/{config,test}`, `/oscar/google/gsc/{config,test}` | `GET` / `POST` | `@_oscar_required` | GA4 & GSC property configuration & live probes |
| `/oauth/gsc/start`, `/oauth/gsc/status`, `/oauth/gsc/disconnect` | `GET` / `POST` | `@_oscar_required` | Read-only GSC OAuth control |

### 4.2 Cases, Marketing, Research & Shop Intel (25 Routes)

| Route | Methods | Auth / RBAC Gate | Purpose |
|-------|---------|------------------|---------|
| `/cases`, `/cases/<case_id>` | `GET` / `GET, POST` | `@_auth_required` (`CASE_REPLY` on mutations) | Case queue, shadow badges, draft edit, approve/send, close |
| `/cases/poll`, `/cases/bulk-close` | `POST` | `@_auth_required` | Manual poll & bulk close (no bulk approve) |
| `/marketing` | `GET` | `@_auth_required` (`MARKETING_READ`) | Ads + GA4 + Woo digest |
| `/marketing/suggests/build`, `/marketing/suggests/<suggest_id>/deny` | `POST` | `@_auth_required` + `MARKETING_SUGGEST` | Build or deny marketing suggests |
| `/marketing/suggests/<suggest_id>/approve` | `POST` | `@_auth_required` + `MARKETING_MUTATE` | Oscar HITL approve (live mutate still gated/off) |
| `/research`, `/research/recommend`, `/research/<res_id>`, `/research/<res_id>/status`, `/research/<res_id>/export` | `GET` | `@_auth_required` + `WEB_SEARCH` | Research Hub, profile recommender, job view, status polling, MD/JSON export |
| `/research/search` | `POST` | `@_auth_required` + `WEB_SEARCH` | Synchronous firewall-checked web search |
| `/research/jobs`, `/research/<res_id>/steer`, `/research/<res_id>/cancel` | `POST` | `@_auth_required` + `RESEARCH_RUN` | Start, steer, or cancel async Deep Research jobs |
| `/research/config/{keys,settings,test}` | `POST` | `@_oscar_required` | Save provider keys/settings & test search providers |
| `/shop-intel`, `/shop-intel/runs/<run_id>`, `/shop-intel/export` | `GET` | `@_auth_required` + `WP_OPS_READ`/`READ` | Store intelligence explorer, `si-*` run detail, MD/JSON dossier export |
| `/shop-intel/run` | `POST` | `@_auth_required` + `WP_OPS_READ` + (`RESEARCH_RUN`\|`WP_OPS_OPERATE`\|`WP_OPS_ADMIN`) | Trigger `full`/`quick`/`security` store learning pass |
| `/shop-intel/schedule` | `POST` | `@_auth_required` + (`WP_OPS_ADMIN`\|`RESEARCH_ADMIN`) | Configure daily per-site Shop Intel schedule |

### 4.3 Oscar Admin & Runtime Console (24 Routes — all `@_oscar_required`)

| Route | Methods | Purpose |
|-------|---------|---------|
| `/oscar` | `GET` | Oscar admin console |
| `/oscar/models/test`, `/oscar/models/settings`, `/oscar/models/breaker/reset`, `/oscar/models/chatgpt/disconnect` | `POST` | Isolated route test (no fallback), route order/settings, breaker reset, ChatGPT disconnect |
| `/oscar/models/xai/login`, `/oscar/models/xai/login/status` | `POST` / `GET` | Delegated xAI login initiation & status |
| `/oscar/models/profiles/{save,test,reset}` | `POST` | Per-profile model mount overrides & no-fallback slot testing |
| `/oscar/behavior` | `GET, POST` | Edit versioned `prompts.yaml` prompts (chat policy prefix stays fixed) |
| `/oscar/telegram`, `/oscar/telegram/{actors,probe}` | `GET` / `POST` | Telegram status, actor inspection, probe |
| `/oscar/secrets`, `/oscar/secrets/test` | `GET, POST` / `POST` | Secrets overlay management & live probes (incl. GA4/Ads/Merchant) |
| `/oscar/escalations` | `GET, POST` | View & resolve escalations |
| `/oscar/gdpr/export`, `/oscar/gdpr/delete` | `GET` / `POST` | GDPR export & erasure |
| `/ops/runtime`, `/oscar/runtime` | `GET` | Runtime health console (poller lease, queues, breakers, OAuth TTL, disk, 200 sanitized errors) |
| `/ops/runtime/gc` | `POST` | Trigger `run_ops_gc()` housekeeping |
| `/oscar/runtime/search-breaker-reset` | `POST` | Reset web search circuit breaker (also checks `RESEARCH_ADMIN`) |
| `/oscar/flags` | `GET, POST` | View/toggle non-protected `feature_flags.json` |

### 4.4 SEO Studio (23 Routes — all `@_auth_required`)

| Route | Methods | RBAC Gate | Purpose |
|-------|---------|-----------|---------|
| `/seo`, `/seo/digest`, `/seo/audit/<audit_id>` | `GET` | `require_seo_read` | SEO Studio hub, weekly digest, audit detail |
| `/seo/parity` | `GET, POST` | `require_seo_read` / `require_seo_propose` | SE/NO/DK cross-market parity audit |
| `/seo/deep-crawl`, `/seo/audit`, `/seo/batches/from-audit`, `/seo/fixes/propose` | `POST` | `require_seo_propose` | Run crawl/audit, create SHA-256 single or `seob-*` batch proposals |
| `/seo/strategies`, `/seo/campaigns`, `/seo/vendors` | `GET, POST` | `require_seo_read` / `require_seo_propose` | SEO strategies, campaigns, Nordic white-hat vendor rubric |
| `/seo/autopilot` | `POST` | `can_run_autopilot` | Autonomous PII-free research + SEO brief + optional batch proposal |
| `/seo/link-packages`, `/seo/link-packages/<pkg_id>`, `/seo/link-packages/<pkg_id>/export.<fmt>` | `GET, POST` | `require_seo_read` / `MARKETING_SUGGEST` | Create/inspect/export (`md`/`json`/`csv`) `seol-*` link packages |
| `/seo/link-packages/<pkg_id>/{vendor,edit,deliver,verify}` | `POST` | `MARKETING_SUGGEST` | Vendor match, draft edit, delivery tracking, read-only verification |
| `/seo/link-packages/<pkg_id>/status` | `POST` | `MARKETING_SUGGEST` (Oscar `MARKETING_MUTATE` to approve/order) | Link package status transitions |
| `/seo/batches/<batch_id>/apply`, `/seo/fixes/<plan_id>/apply` | `POST` | Oscar `WP_OPS_ADMIN` | Hash-pinned Change Vault apply (`AZOM_SEO_WRITE_ENABLED=1` in live) |
| `/seo/batches/<batch_id>/rollback` | `POST` | Oscar `WP_OPS_ADMIN` + `WP_OPS_RESTORE` | Batch Change Vault rollback |

### 4.5 WordPress Ops, Staging Mirror & Bridge (53 Routes — all `@_auth_required`)

| Route | Methods | RBAC Gate | Purpose |
|-------|---------|-----------|---------|
| `/wp`, `/wp/<site_id>` | `GET` | `can_read_wp` | Site registry, Prod <-> Staging pairing, promotion queue |
| `/wp/<site_id>/staging/check` | `POST` | `can_read_wp` | Run staging safety/sync/queue check (`wp_staging_safety.json`) |
| `/wp/<site_id>/check`, `/wp/<site_id>/backup`, `/wp/<site_id>/restore-drill` | `POST` | `WP_OPS_OPERATE` / `WP_OPS_ADMIN` | Mock check, local mock backup manifest, staging drill |
| `/wp/<site_id>/files`, `/wp/<site_id>/files/plan/<plan_id>` | `GET` | `WP_OPS_READ` / `file_admin` | Legacy `fe-*` tree browser & diff view |
| `/wp/<site_id>/files/{propose,apply,deploy}` | `POST` | `file_admin` | Legacy `fe-*` propose/mock-stage/refused prod deploy (`BackupNotVerified`) |
| `/wp/<site_id>/ssh`, `/wp/<site_id>/ssh/deploy` | `GET, POST` / `POST` | `can_read_wp` (GET) / `WP_OPS_ADMIN` (POST) | Site SSH login settings (private key hidden) & deploy config |
| `/wp/<site_id>/reviews/<plan_id>/preview` | `GET, POST` | `can_drill` / service RBAC | Render/view `wr-*` preview |
| `/wp/<site_id>/reviews/<plan_id>`, `/wp/<site_id>/reviews/<plan_id>/artifact/<name>` | `GET` | `file_admin` | `wr-*` review detail & validated sandbox PNG serving |
| `/wp/<site_id>/reviews/<plan_id>/{comment,staging,production,extend}` | `POST` | `file_admin` | Review comments, local mock staging, legacy prod block, TTL extend |
| `/wp/<site_id>/reviews/<plan_id>/checks` | `POST` | `can_drill` | Execute `wp-review-catalog` v1 checks / local sandbox |
| `/wp/<site_id>/reviews/<plan_id>/{push-draft,deploy-live}` | `POST` | `file_admin` + `is_oscar` | Draft-only WP page push / gated live deploy (blocked by staging-first) |
| `/wp/<site_id>/reviews/<plan_id>/deploy-staging` | `POST` | `file_admin` + `is_oscar` | **Stage 2:** hash-pinned deploy to paired staging mirror |
| `/wp/<site_id>/reviews/<plan_id>/staging-approve` | `POST` | `_is_human_reviewer` (Jonatan/Oscar, never `agent`) | **Stage 3:** hash-pinned human staging sign-off (7-day TTL) |
| `/wp/<site_id>/reviews/<plan_id>/staging-reject` | `POST` | `_is_human_reviewer` (`rollback=1` Oscar) | **Stage 3 reject:** return to `tests_passed` + optional staging rollback |
| `/wp/<site_id>/reviews/<plan_id>/promote-prod` | `POST` | `file_admin` + `is_oscar` | **Stage 4:** promote `staging_approved` snapshot to paired production |
| `/wp/<site_id>/plugins` | `GET` | `can_read_wp` | Plugin inventory, autoupdate policies, plans |
| `/wp/<site_id>/plugins/plan-update` | `POST` | `can_drill` (`is_oscar` for critical) | Plan canary/policy plugin update (`plu-*`) |
| `/wp/<site_id>/plugins/{execute-update,autoupdate/plan,autoupdate/execute,diagnostics,recovery/plan,recovery/execute,quarantine,unquarantine,toggle}` | `POST` | `is_oscar` | Execute updates, autoupdate policies, WSOD SFTP quarantine/recovery |
| `/wp/<site_id>/changes`, `/wp/<site_id>/changes/<change_id>`, `/wp/<site_id>/bridge/diagnostics`, `/wp/<site_id>/bridge/jobs/<job_id>`, `/wp/bridge/package-info` | `GET` | `can_read_wp` | Change Vault ledger, Bridge diagnostics, async jobs, package metadata |
| `/wp/<site_id>/changes/<change_id>/verify`, `/wp/<site_id>/bridge/{health,canary}` | `POST` | `can_read_wp` | Verify change, Bridge health, funnel canary check |
| `/wp/<site_id>/changes/<change_id>/rollback`, `/wp/<site_id>/changes/batch/<batch_id>/rollback` | `POST` | `is_oscar` | Single or batch Change Vault rollback |
| `/wp/<site_id>/bridge/{gc,cache-flush,maintenance}`, `/wp/<site_id>/bridge/download-zip`, `/wp/bridge/download-zip` | `POST` / `GET` | `file_admin` + `is_oscar` | Bridge maintenance, cache flush, GC, deterministic ZIP download |

### 4.6 Missions & Agent Sessions (14 Routes — all `@_auth_required` + `READ`)

The services recheck the mission's or session's own scope permissions on every call. Responses are marked private (`no-store`). POST routes use the dashboard CSRF token.

| Route | Methods | RBAC Gate | Purpose |
|-------|---------|-----------|---------|
| `/ops/missions` | `GET` | `READ` (site list needs `WP_OPS_READ`) | The actor's own missions and the plan form (`?project=1` for project teams) |
| `/ops/missions/plan` | `POST` | Scope permissions of the chosen groups | Preview a plan and sign the selection for 30 minutes. Never contacts a model |
| `/ops/missions/start` | `POST` | Signed preview + scope permissions | Start the previewed fixed review, project mission or model team |
| `/ops/missions/<mission_id>` | `GET` | Owner + current scope permissions | Progress, tasks, agents, collaboration and available actions |
| `/ops/missions/<mission_id>/<action>` | `POST` | Owner + current scope permissions | `pause`, `resume`, `cancel`, `retry`, `add`, `steer`, `revise`, `fork` |
| `/ops/missions/<mission_id>/review/<int:version>` | `GET` | Owner + current scope permissions | Interactive review of one reviewed edition with comparison |
| `/ops/missions/<mission_id>/review/<int:version>/<action>` | `POST` | Owner + current scope permissions | `comment`, `reply`, `resolve`, `reopen` on a discussion thread, or `revise` to send one message as targeted rework |
| `/ops/sessions` | `GET` | `READ` | The actor's agent sessions and the start form |
| `/ops/sessions/start` | `POST` | Scope permissions (`ADMIN` + `CODE_EDIT` for a worktree) | Start a `ses-*` session, optionally solo, interactive, with a worktree, extra repositories or local models |
| `/ops/sessions/<session_id>` | `GET` | Owner + current scope permissions | Turns, open questions, follow-up queue, child sessions, workspace and coding state |
| `/ops/sessions/<session_id>/<action>` | `POST` | Owner + session revision (`ADMIN` + `CODE_EDIT` for code and workspace actions) | `send`, `fork`, `answer`, queue actions, `archive`, `reopen`, `export`, `code`, `revise_code`, `apply_code`, `undo_code`, `remove_workspace`, `recover` |
| `/ops/sessions/<session_id>/files` | `POST` | Owner + current worktree access | Private Git index file picker for a coding job (names only, no file contents) |
| `/ops/sessions/<session_id>/diff` | `GET` | Owner + current worktree access | Private preview or saved-change diff. Contains source code |
| `/ops/sessions/images/<mission_id>/<slot>.png` | `GET` | Owner + current worktree access | Coding job screenshots, step thumbnails and changed-pixel overlays |

---

## 5. CLI Command Map

Full flag reference: [`CLI_REFERENCE.md`](CLI_REFERENCE.md).  
Global flags: `--mock`, `--null-send`, `--actor <jonatan|oscar|agent>`, `--site <site_id>`, `--version`, `-h/--help`.

```text
python -m ecom_ops
├── version | status | soak-preflight | smoke [--live]
├── systemcheck | healthcheck
├── order-status | product-desc | support | ssh | ssh-health
├── kpis | classify-eval | draft-eval | drift-check | trends
├── search | fetch-url
├── mail         -> send | fetch | reply
├── cases        -> poll | list | show | reply | close | draft | regenerate
│                   shadow-report | calibration-export | calibration-report
│                   retention-purge | research
├── marketing    -> digest | health | waste | pacing | consistency | mer | snapshot
│                   suggests {build, list, deny, approve} | mp-queue | merchant-queue | research
├── ops          -> gc | status
│                   missions {plan, start, areas, list, status, wait, pause, resume, cancel,
│                             add, retry, steer, artifact, revise, fork, review, session}
│                   missions session {start, list, show, wait, send, answer, spawn, fork,
│                             queue, unqueue, edit-queue, prioritize, resume-queue,
│                             archive, reopen, export, files, code, revise-code, diff,
│                             apply-code, undo-code, remove-workspace, recover}
├── research     -> start | list | show | status | steer | cancel | profiles
├── wp           -> sites | show | status | check | backup | backups | restore-drill
│                   files | file-propose | file-apply
│                   changes | change-show | rollback | rollback-batch
│                   bridge-health | bridge-capabilities | bridge-revisions | bridge-diag
│                   bridge-jobs | cache-flush | bridge-maintenance | bridge-translations
│                   deploy-live | staging-status | staging-deploy | staging-approve
│                   staging-reject | promote
│                   plugins-inventory | plugins-mu | plugins-plans | plugins-plan-update
│                   plugins-update | plugins-autoupdate | plugins-diagnostics
│                   plugins-quarantine | plugins-unquarantine | plugins-recovery
├── seo          -> audit | audits | fixes | batches | batch-propose | batch-apply
│                   diagnostics | redirects | gsc | parity | diff | digest
│                   fix-propose | fix-apply | strategy | campaign
│                   link-pack | link-pack-status | link-packs | link-pack-edit | link-pack-verify
│                   vendors | autopilot
└── shop-intel   -> run | status | query | security | diff | context | export
                    schedule-run | schedule-set

python -m ecom_ops.bot
python -m ecom_ops.launcher --check | --init-env | --target all|dashboard|bot
```

---

## 6. Configuration (`18` Files) and Key Environment Variables

### 6.1 `config/` Inventory (`AZOM_CONFIG_DIR`)

| File | Purpose |
|------|---------|
| `config/sites.yaml` | Customer (`azom`), domains (`no`, `se`, `dk`, `fi`), `budget_cap_llm: 100` |
| `config/profile.yaml` | Extended customer profile (`markets`, `languages`, `domains`, `actors`, `domain_topics`, `niche_terms`) |
| `config/customer.json` | Customer metadata, KPI targets (`revenue`, `support`, `translation_dk`), team, telemetry mode |
| `config/rbac.yaml` | Actor role map (`jonatan: viewer`, `oscar: full_admin`) and escalation targets |
| `config/mailboxes.yaml` | **4** mailboxes (`support_default` SE active; `support_no`, `info_no`, `support_dk` disabled) |
| `config/limits.yaml` | `openrouter_cap: 100`, `openrouter_warn_ratio: 0.8`, `jonatan_role: read_only` (UI display-only) |
| `config/cases_ai.yaml` | Path B (`order_status`, `shipping` suggest-approve; `auto_send_enabled: false`; `AZOM_AUTO_SEND_KILL`) |
| `config/marketing.yaml` | Ads/GA4/Merchant mutate flags (all `false`) and kill env names |
| `config/wp_sites.yaml` | Paired live sites `azom-no <-> azom-no-staging` (`https://staging.azom.no`), secret ref names only |
| `config/wp_sites.mock.yaml` | Paired mock sites `mock-shop <-> mock-staging` |
| `config/model_profiles.yaml` | **9** task-scoped model profiles + `recommended_models` across **4** providers |
| `config/prompts.yaml` | **7** versioned prompts (`classify` v1.1, `draft` v1.2, `chat` v1.9, `product_desc` v1.0, `wp_coder` v1.8, `research_planner` v1.0, `research_synthesizer` v1.1) |
| `config/loop_controller.yaml` | **5** `DynamicLoopController` profiles + **7** per-tool timeouts |
| `config/research.yaml` | Web search/research defaults, **5** providers, `$25.0` external cap, egress/cache rules, **13** profiles |
| `config/shop_intel.yaml` | Webshop Intelligence `live_enabled: false`, **7** domains, **6** `SHOP_INTEL_CONTEXT` char budgets |
| `config/integrations.yaml` | Integration flags + email preset keys (Google flags are non-gating reserved) |
| `config/dashboard.yaml` | Reserved UI feature flags (not loaded by Python runtime) |
| `config/baseline.example.yaml` | Example baseline KPI template (`start_date`, `hours_per_week_or_proxy`, `source`, `notes`) |

### 6.2 `PROTECTED_OVERLAY_KEYS` (**46** Keys — Process Env Only)

Dashboard overlays (`runtime.env`, `secrets.env`) are blocked from setting these `runtime_env.py` keys:
`AZOM_USE_MOCK`, `AZOM_NULL_SEND`, `AZOM_AUTO_SEND_KILL`, `AZOM_ADS_MUTATE_KILL`, `AZOM_GA_MUTATE_KILL`, `AZOM_MP_KILL`, `AZOM_SSH_READ_ENABLED`, `AZOM_WEB_SEARCH_ENABLED`, `AZOM_WEB_FETCH_ENABLED`, `AZOM_RESEARCH_ENABLED`, `AZOM_WEB_SEARCH_KILL`, `AZOM_RESEARCH_KILL`, `AZOM_SEARCH_ALLOWED_DOMAINS`, `SEARXNG_BASE_URL`, `AZOM_GSC_ENABLED`, `AZOM_GSC_KILL`, `AZOM_SEO_WRITE_ENABLED`, `AZOM_SEO_KILL`, `AZOM_SHOP_INTEL_LIVE_ENABLED`, `AZOM_SHOP_INTEL_KILL`, `AZOM_WP_BRIDGE_ENABLED`, `AZOM_WP_DEPLOY_KILL`, `AZOM_WP_DEPLOY_SSH`, `AZOM_WP_FILES_SSH`, `AZOM_WP_SANDBOX`, `AZOM_WP_RUNTIME_DIR`, `AZOM_WP_LIVE_PREVIEW`, `AZOM_WP_LIVE_DEPLOY_ENABLED`, `AZOM_WP_PLUGIN_UPDATES_ENABLED`, `AZOM_WP_AUTOUPDATE_WRITE_ENABLED`, `AZOM_WP_PLUGIN_MUTATE_KILL`, `AZOM_WP_RESTORE_ENABLED`, `AZOM_WP_STAGING_DEPLOY_ENABLED`, `AZOM_WP_STAGING_FIRST_REQUIRED`, `AZOM_WP_STAGING_SAFETY_REQUIRED`, `AZOM_WP_ALLOW_PROD_PAGE_PUBLISH`, `AZOM_WP_I18N_WRITE_ENABLED`, `AZOM_WP_I18N_KILL`, `AZOM_I18N_LIVE_ENABLED`, `AZOM_I18N_KILL`, `AZOM_TELEGRAM_BOT_DISABLED`, `DASHBOARD_SECRET_KEY`, `TELEGRAM_ALLOWED_CHAT_IDS`, `TELEGRAM_ACTOR_MAP`, `MESSENGER_ALLOWED_PSIDS`, `MESSENGER_ACTOR_MAP`.

### 6.3 Other Key Environment Variables

| Env Var | Purpose |
|---------|---------|
| `AZOM_CONFIG_DIR` / `AZOM_DATA_DIR` | Config (`config/`) and writable data root (`/var/lib/azom` systemd vs `/app/.azom-data` Docker) |
| `AZOM_MODEL_ROUTE_ORDER` / `AZOM_NATIVE_TOOLS` / `AZOM_TELEGRAM_MODEL_ROUTE` | Model router chain, opt-in native structured tool calls (default `"0"`), Telegram route pin |
| `OPENAI_SIWC_*` / `OPENAI_MODEL` / `AZOM_XAI_GROK_BUILD` / `XAI_API_KEY` / `OPENROUTER_*` | LLM route credentials and models |
| `WP_SECRET_*` / `WP_BRIDGE_SECRET_*` / `WOO_SECRET_*` | Isolated per-site WP, Bridge, and Woo credentials (`azom-no-staging` never falls back to prod) |
| `DASHBOARD_PASSWORD*` / `DASHBOARD_OSCAR_PASSWORD*` / `METRICS_SCRAPE_TOKEN` | Dashboard Basic Auth hashes and Prometheus scrape token |
| `PARALLEL_API_KEY` / `EXA_API_KEY` / `BRAVE_SEARCH_API_KEY` / `TAVILY_API_KEY` | Search provider keys (Oscar-owned) |
| `AZOM_MISSIONS_LIVE_ENABLED` / `AZOM_MISSION_MODELS_ENABLED` / `AZOM_AGENT_WORKTREES_ENABLED` / `AZOM_AGENT_CODING_ENABLED` | Live opt-ins for missions, model teams, Git worktrees and coding jobs. Each must be exactly `1` in the worker's process environment. Not in `PROTECTED_OVERLAY_KEYS`; they are refused by the overlay allowlist instead and ignore `feature_flags.json` |
| `AZOM_DISABLE_BACKGROUND_WORKERS` | `1` stops the daemons from executing queued missions and research jobs and from resuming a stored Messenger queue at startup |
| `AZOM_AGENT_BWRAP` / `AZOM_AGENT_COMMAND_IMAGE` / `AZOM_AGENT_DOCKER_SOCKET` | Offline command sandbox for coding jobs: trusted Bubblewrap path (takes precedence), or a preloaded Docker image pinned by SHA-256 digest and an optional private daemon socket |
| `AZOM_AGENT_REPOSITORIES` / `AZOM_AGENT_LOCAL_MODELS` | JSON alias map of extra trusted local Git roots, and a JSON list of local Unix-socket models for synthetic sessions (no cloud fallback) |
| `AZOM_SHOP_INTEL_INJECT` / `AZOM_SEMANTIC_ROUTER_ENABLED` / `AZOM_WPORG_INTEL` | Feature toggles for prompt injection (default `1`), semantic stage 1B, and WP.org lookup |

---

## 7. Services (Systemd), Scripts (`bin/`) & `AZOM_DATA_DIR` Artifacts

### 7.1 Systemd Units (`infrastructure/systemd/` — 12 Units)

| Unit | Kind | Purpose |
|------|------|---------|
| `azom-dashboard.service` | Service | Flask + Waitress on `127.0.0.1:8080` (includes Messenger & Woo webhooks) |
| `azom-bot.service` | Service | Telegram long-poll + bounded worker pool + periodic `ops_gc` |
| `azom-cases-poll.service` / `.timer` | Timer (5m) | `bin/cases-poll.sh` (`--skip-if-unconfigured` unless strict) |
| `azom-daily-brief.service` / `.timer` | Timer (daily) | `bin/daily-brief-azom.sh` daily KPI summary |
| `azom-backup.service` / `.timer` | Timer (daily) | `bin/backup-azom-data.sh` (WAL checkpoint before copy) |
| `azom-retention-purge.service` / `.timer` | Timer (periodic) | GDPR `cases retention-purge` |
| `azom-shop-intel.service` / `.timer` | Timer (daily) | `bin/shop-intel.sh` due Webshop Intelligence learning & drift check |

### 7.2 `bin/` Scripts (**23** Scripts)

| Category | Scripts |
|----------|---------|
| **Install & Deploy** | `install.sh`, `install-ubuntu26.sh`, `bootstrap-ubuntu24.sh` |
| **Launch & Services** | `launch.sh`, `launch.ps1`, `dashboard.sh`, `start-dashboard.sh`, `dedicated-bot.sh`, `ecom-automation.sh`, `spinup.sh` |
| **Scheduled Ops & Maintenance** | `cases-poll.sh`, `daily-brief-azom.sh`, `shop-intel.sh`, `backup-azom-data.sh` |
| **Health, Smoke & Soak** | `healthcheck.sh`, `systemcheck.sh`, `mock-soak-azom.sh`, `mock-marketing-azom.sh` |
| **WordPress Tooling** | `build-wp-bridge-plugin.py`, `fetch-wp-runtime.py`, `wp-staging-sync.sh` |

### 7.3 `AZOM_DATA_DIR` Runtime Artifacts

| Artifact | Contents |
|----------|----------|
| `cases.db` | Cases, threaded messages, FU9 shadow columns (SQLite WAL) |
| `telegram_jobs.sqlite3`, `messenger_jobs.sqlite3`, `messenger_proposals.sqlite3` | Durable bot job queues, `bot_proposals`, `bot_resource_locks`, `mid` dedup |
| `research_jobs.sqlite3`, `web_search_cache.sqlite3`, `research_artifacts/` | Deep Research `res-*` jobs, cached searches, exported source briefs |
| `missions.sqlite3` | Missions (`mis-*`), per-step claims, agent sessions (`ses-*`), replay keys, reviewed proposals and discussions, private code previews and undo checkpoints (30 minutes), coding screenshots (7 days, 128 MiB cache). SQLite WAL, included in the online backup |
| `agent-workspaces/<session-id>/`, `agent-repositories/<alias>/agent-workspaces/<session-id>/` | Real Git worktrees for Oscar's engineering sessions on branch `azom/agents/<session-id>`. Never removed on a timer. Excluded from the backup tarball |
| `seo_studio.sqlite3` | SEO audits, SHA-256 fix plans, `seob-*` batches, strategies, campaigns, `seol-*` link packages |
| `shop_intel.sqlite3`, `shop_intel_artifacts/<site_id>/latest.{json,md}` | Store intelligence runs (`si-*`), diffs (`sid-*`), findings (`sif-*`), schedules, zero-PII dossiers |
| `wp_change_ledger.sqlite3`, `wp_review_plans.json`, `wp_workspaces/`, `wp_staging_safety.json`, `wp_ops_state.json`, `wp_plugin_*.json` | WordPress Change Vault, `wr-*` workspaces/artifacts, staging safety cache, plugin policies/plans |
| `oauth/{gmail,google_marketing,gsc}.json`, `secrets.env`, `runtime.env`, `feature_flags.json` | OAuth tokens (`0600`) and non-protected runtime overlays |
| `model_router_health.json`, `model_router_status.json`, `search_router_health.json` | Cross-process circuit breaker states (`0600`) |
| `audit.jsonl`, `telemetry.jsonl`, `escalations.jsonl`, `marketing_suggests.jsonl`, `runtime_errors.jsonl`, `last_case_poll.json`, `probe_last.json` | Audit/cost/escalation/suggest ledgers, bounded 200-entry error ring, poll/probe readiness |

---

## 8. Security Model & Defense-in-Depth

1. **Process-env isolation (`PROTECTED_OVERLAY_KEYS`):** **46** live-enable, kill-switch, allowlist, and secret-key flags cannot be altered via dashboard overlays.
2. **RBAC + Human-Only Gates:** **22** permissions across `viewer`/`operator`/`full_admin`; staging sign-off refuses `agent`; production promotion & mail send require explicit human approval.
3. **Fail-Closed Channel Access:** Empty live allowlists or actor maps on Telegram and Messenger deny all peers.
4. **Outbound PII/SSRF Firewalls:** `OutboundQueryFirewall` blocks PII/secrets/internal IDs/hosts; `_http_guard.py` pins resolved DNS IPs, blocks private/NAT64/metadata ranges, drops ambient proxies, and limits decompression.
5. **Untrusted Data Framing:** External web pages, quoted Telegram replies, and `TaskScratchpad` enter prompts inside nonce-tagged `<<<UNTRUSTED_... nonce=...>>>` boundaries.
6. **Strict CSP & Secret Redaction:** Zero external CDNs or inline JS in Dashboard; `security.py` + `runtime_health.py` + `progress_events.py` scrub tokens, OAuth codes, and PII before storage or display.
7. **Staging Mirror Isolation:** `azom-staging-guard` sinks mail/webhooks, strips payment gateways, forces `noindex`, and requires `home_host`/`wp_environment_type` pinning (`BridgeHostMismatch` check) plus isolated `*_AZOM_NO_STAGING` secrets.
8. **Advisory Orchestration:** Missions run only registered read-only tools and closed project readers. Model output is validated against the current role and scope and never selects a tool argument, host path or runtime. Live missions, model teams, worktrees and coding each need their own process-env opt-in. Coding jobs run commands and web apps only in a disposable sandbox with no network, and publish only an exact verified digest to an isolated checkout. Nothing is merged, pushed or deployed.

---

## 9. Testing and CI Gates

```bash
# cwd: repository root
# env: AZOM_USE_MOCK=1
pytest
# expect: full suite passes; CI enforces ruff lint + pytest coverage >= 70% (pyproject.toml)

bash tests/test_spinup.sh
# expect: container/spinup smoke passes
```

Key regression suites verify tool-registry/skill parity (`tests/wp/test_wp_skill_drift.py`, `tests/test_toolchain_release_gates.py`), staging mirror invariants (`tests/test_wp_staging_infra.py`), Bridge PHP & v2 contracts (`tests/php/run_tests.php`, `tests/wp/test_wp_bridge_v2_contracts.py`), and research firewall/cap isolation (`tests/test_research_hardening_regressions.py`).

---

## 10. Status Snapshot (Code vs Human Ops Gates)

Authoritative tracking: [`CURRENT_STATE.md`](CURRENT_STATE.md) · Scores: [`MATURITY.md`](MATURITY.md).

| Track | Repository Status | Human Ops Gate (Open) |
|-------|-------------------|-----------------------|
| V1 core + V2.x + V3.0.0 foundation | **Shipped in code** | Baseline KPI & live classify calibration (Oscar + Jonatan) |
| Cases 2.0 + Path B / B2 + Shadow Live Ledger | **Shipped in code** | **Oscar A1 live soak** ([`PILOT_OPS.md`](PILOT_OPS.md)); **FU9 auto-send NOT wired**; NO/DK disabled |
| Marketing Google (Ads + GA4 live reads) | **Shipped in code** | Mutate / MP / Merchant writes remain refused |
| Model Router (ChatGPT OAuth, Grok Build, xAI key, OpenRouter) | **Shipped in code** | Live SIWC ChatGPT connect is Oscar's step ([`runbooks/model-oauth.md`](runbooks/model-oauth.md)) |
| WordPress Ops + Staging Mirror 4-Stage Pipeline + Bridge v2.3.0 | **Shipped in code** | Live `staging.azom.no` provisioning, isolated secrets & `bin/wp-staging-sync.sh --execute` (Oscar); DB restore stays refused |
| SEO Studio (SE/NO/DK) + Webshop Intelligence (`shop_intel`) + Web Research | **Shipped in code** | Live egress/write flags + provider keys remain Oscar-gated |
| Missions, model teams, agent sessions & coding jobs (`orchestration`) | **In the working tree, mock-first** | Live flags (`AZOM_MISSIONS_LIVE_ENABLED`, `AZOM_MISSION_MODELS_ENABLED`, `AZOM_AGENT_WORKTREES_ENABLED`, `AZOM_AGENT_CODING_ENABLED`) and any production use are Oscar's; local runs are not soak evidence |
| Telegram Jobs & Messenger Queue + Dashboard CSP UX | **Shipped in code** | Production acceptance & allowlist configuration (Oscar + Jonatan) |

---

## Related Living Docs

| Topic | Doc |
|-------|-----|
| Product story (Swedish) | [`FUNKTIONER.md`](FUNKTIONER.md) |
| Current state & blockers | [`CURRENT_STATE.md`](CURRENT_STATE.md) |
| Maturity scores | [`MATURITY.md`](MATURITY.md) |
| Pilot operations (Swedish) | [`PILOT_OPS.md`](PILOT_OPS.md) |
| Cases & FU9 (Swedish) | [`CASES.md`](CASES.md) |
| Mail providers (Swedish) | [`MAIL_PROVIDERS.md`](MAIL_PROVIDERS.md) · Gmail [`V2_OAUTH_GMAIL.md`](V2_OAUTH_GMAIL.md) |
| Marketing Google (Ads + GA4) | [`MARKETING_GOOGLE.md`](MARKETING_GOOGLE.md) |
| Woo / WordPress content API | [`WOO_WORDPRESS.md`](WOO_WORDPRESS.md) |
| WordPress site ops, Bridge & Staging | [`WORDPRESS_OPS.md`](WORDPRESS_OPS.md) · [`WP_LIVE_BRIDGE_ARCHITECTURE.md`](WP_LIVE_BRIDGE_ARCHITECTURE.md) · [`WP_SKILL_GUARDRAILS.md`](WP_SKILL_GUARDRAILS.md) · [`runbooks/wp-ops-staging-mirror.md`](runbooks/wp-ops-staging-mirror.md) |
| SEO Studio (SE / NO / DK) | [`SEO_STUDIO.md`](SEO_STUDIO.md) |
| Webshop Intelligence (`shop_intel`) | [`SHOP_INTEL.md`](SHOP_INTEL.md) |
| Web search & Deep Research | [`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md) |
| Model router | [`MODEL_ROUTER.md`](MODEL_ROUTER.md) · [`runbooks/model-oauth.md`](runbooks/model-oauth.md) |
| Messenger & Telegram (Swedish) | [`MESSENGER_OPENCLAW.md`](MESSENGER_OPENCLAW.md) · [`TELEGRAM_OPENCLAW.md`](TELEGRAM_OPENCLAW.md) |
| Install, deploy & Docker | [`AUTO_INSTALL.md`](AUTO_INSTALL.md) · [`DEPLOY_UBUNTU24_HETZNER.md`](DEPLOY_UBUNTU24_HETZNER.md) · [`DOCKER_CONFIG_OVERLAY.md`](DOCKER_CONFIG_OVERLAY.md) |
| CLI, dev & runbooks | [`CLI_REFERENCE.md`](CLI_REFERENCE.md) · [`DEVELOPER_GUIDE.md`](DEVELOPER_GUIDE.md) · [`runbooks/README.md`](runbooks/README.md) |
