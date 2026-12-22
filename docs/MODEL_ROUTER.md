# Model router

**Purpose:** Architecture and safety contract for Azom model calls: ChatGPT OAuth, xAI Grok Build, xAI API key, and OpenRouter.  
**Audience:** Coding agents and developers. Oscar operates the live connect steps in [`runbooks/model-oauth.md`](runbooks/model-oauth.md).  
**Read this first:** [`CURRENT_STATE.md`](CURRENT_STATE.md), [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md).

**What you get:** One front door for every draft and chat reply. ChatGPT on Azom's own OAuth session, optional Grok Build, optional xAI API key, then OpenRouter inside a 100 USD cap. A failed route stays failed. Order lookups and case tools keep working when the language model does not.

## Glossary

| Term | Meaning |
|------|---------|
| **Route order token** | Value in `AZOM_MODEL_ROUTE_ORDER`: `chatgpt_oauth`, `xai_grok_build`, `xai_api_key`, `openrouter`. |
| **route_id** | Stable id on the result. OpenRouter's id is `openrouter_api_key`. The order token stays `openrouter`. |
| **Azom-owned refresh** | Azom stores the refresh token and rotates it. Only ChatGPT OAuth does this. |
| **Delegated refresh** | Another program owns the session. Grok Build does this. Azom does not read that file. |
| **Plan usage** | ChatGPT scope `chatgpt.tokens.use.direct`. Subscription use, not a metered API bill. |
| **Issued client id** | Client id OpenAI returns on the first Sign in with ChatGPT callback. It is not `dynamic_agent_client`. |

## Do / Do not

**Do:**

- Call models only through `ecom_ops.llm` or `ecom_ops.model_router`.
- Keep customer mail, order writes, and SSH on their existing HITL and allowlist paths.
- Store ChatGPT sessions only under `AZOM_DATA_DIR/model_oauth/`.
- Treat a failed isolated model test as a failure. The test does not fall through to another route.

**Do not:**

- Require `OPENROUTER_API_KEY` before another configured route may run.
- Log access tokens, refresh tokens, id tokens, authorization codes, PKCE verifiers, or raw provider bodies.
- Read, copy, or rotate Grok Build `auth.json`.
- Reuse the Gmail, Google Marketing, or Codex OAuth client.
- Claim direct app-owned xAI OAuth. It is not implemented.
- Mark a route successful when its call failed.
- Wire this router to send mail or change orders.

## Package

| Module | Role |
|--------|------|
| `skills/ecom_ops/llm.py` | Facade. `chat_completion`, `classify_support_with_llm`, `draft_support_with_llm`, `generate_product_desc_with_llm` keep their signatures and expose `get_last_result()`. |
| `skills/ecom_ops/model_router/profiles.py` | Loads `config/model_profiles.yaml` + mtime-reloaded `AZOM_DATA_DIR/model_profiles.override.yaml` + `runtime.env` reload. |
| `skills/ecom_ops/model_router/circuit_breaker.py` | Cross-process circuit breaker persisted in `AZOM_DATA_DIR/model_router_health.json` (`0600`, lock). |
| `skills/ecom_ops/model_router/router.py` | `complete_profile`, `complete_slot`, `complete_route`, `complete`, capabilities, telemetry. |
| `skills/ecom_ops/model_router/store.py` | Atomic session/file helpers (`atomic_write_text`, `file_lock`), mode `0600`. |
| `skills/ecom_ops/model_router/openai_chatgpt.py` | Sign in with ChatGPT + Responses API (`reasoning.effort`, `text.format`, static-prefix `instructions`). |
| `skills/ecom_ops/model_router/xai_grok_build.py` | Delegated Grok Build CLI. |
| `skills/ecom_ops/model_router/xai_api_key.py` | `https://api.x.ai/v1/chat/completions` (opt-in fallback; `estimated_external` cost). |
| `skills/ecom_ops/model_router/openrouter.py` | Per-model USD estimate + `usage.cost` fallback against the USD cap. |

`ModelRouteError` is a `RuntimeError`. Subclasses: `ModelConfigError`, `ModelAuthError`, `ModelRateLimitError`, `ModelUnavailableError`. Each has a short `.code`.

## Route order

Default:

```text
chatgpt_oauth,xai_grok_build,xai_api_key,openrouter
```

The router skips a route whose `is_configured()` is false. It tries the rest in order. It tries each route once, except ChatGPT inference may refresh and replay once after HTTP 401. If every attempted route fails, it raises `ModelRouteError`. It never returns a failed route as success.

Grok Build is configured only when `AZOM_XAI_GROK_BUILD` is `1`/`true`/`yes`/`on`, or when `XAI_GROK_BIN` is set to a non-empty path. A `grok` binary on `PATH` does not turn the route on.

Until Oscar has completed a live ChatGPT test **without fallback**, set:

```text
AZOM_MODEL_ROUTE_ORDER=xai_grok_build,xai_api_key,openrouter
```

Unconfigured ChatGPT is already skipped, so the default order is safe when the SIWC env is empty.

## Model profiles, capabilities, and circuit breaker

- **Profiles (`config/model_profiles.yaml`, `schema_version: 1`):** **9** task-scoped profiles bind a `prompt_ref`, fixed `runtime_policy_mode`, generation parameters, timeouts, context budgets, schema escalation policy, and ordered mount slots across 4 providers (`chatgpt_oauth`, `xai_grok_build`, `openrouter`, `xai_api_key` — subscription routes first, surgical OpenRouter models, opt-in `xai_api_key` fallback). `research_planner` handles strict JSON query decomposition and gap analysis; `research_synthesizer` produces `[S#]`-cited Swedish/Nordic research briefs (`on_all_failed: template_fallback`).

| Profile ID | Workload | `prompt_ref` (version) | `max_output_tokens` | Timeouts (`idle`/`hard`/`phase` s) | `on_all_failed` | Primary → Fallbacks |
|------------|----------|------------------------|---------------------|------------------------------------|-----------------|---------------------|
| `cases_classify` | `batch_classify` | `classify` (`v1.1`) | `512` | `15` / `35` / `45` | `template_fallback` | `chatgpt_oauth` (`gpt-6-luna`) → `openrouter` → `xai_grok_build` → `xai_api_key` |
| `cases_draft` | `batch_prose` | `draft` (`v1.2`) | `450` | `20` / `60` / `75` | `template_fallback` | `chatgpt_oauth` (`gpt-6.2-sol`) → `openrouter` → `xai_grok_build` → `xai_api_key` |
| `product_copy` | `interactive_copy` | `product_desc` (`v1.0`) | `650` | `25` / `60` / `75` | `template_fallback` | `chatgpt_oauth` (`gpt-6.2-sol`) → `openrouter` → `xai_grok_build` → `xai_api_key` |
| `chat_fast_tools` | `interactive_tools` | `chat` (`v1.9`) | `500` | `20` / `45` / `90` | `tool_data_fallback` | `chatgpt_oauth` (`gpt-6-luna`) → `xai_grok_build` → `openrouter` → `xai_api_key` |
| `chat_general` | `interactive_chat` | `chat` (`v1.9`) | `900` | `25` / `90` / `110` | `tool_data_fallback` | `chatgpt_oauth` (`gpt-6.2-sol`) → `xai_grok_build` → `openrouter` → `xai_api_key` |
| `wp_tool_router` | `interactive_tools` | `chat` (`v1.9`) | `800` | `18` / `40` / `90` | `tool_data_fallback` | `chatgpt_oauth` (`gpt-6-luna`) → `xai_grok_build` → `openrouter` → `xai_api_key` |
| `wp_code_deep` | `deep_coding` | `wp_coder` (`v1.8`) | `4096` | `35` / `120` / `180` | `tool_data_fallback` | `chatgpt_oauth` (`gpt-6.2-astra`) → `xai_grok_build` → `openrouter` → `xai_api_key` |
| `research_planner` | `batch_classify` | `research_planner` (`v1.0`) | `1200` | `25` / `60` / `90` | `template_fallback` | `chatgpt_oauth` (`gpt-6-luna`) → `openrouter` → `xai_grok_build` → `xai_api_key` |
| `research_synthesizer` | `deep_prose` | `research_synthesizer` (`v1.1`) | `4096` | `35` / `120` / `180` | `template_fallback` | `chatgpt_oauth` (`gpt-6.2-sol`) → `xai_grok_build` → `openrouter` → `xai_api_key` |

- **Overrides (`AZOM_DATA_DIR/model_profiles.override.yaml`):** Oscar edits profile mounts/params on `/oscar`. Writes are atomic (`0600`), strictly allowlisted (never tokens, secrets, `PROTECTED_OVERLAY_KEYS`, or `isolated_test`), and hot-reloaded across `azom-dashboard`, `azom-bot`, and `azom-cases-poll` via file mtime.
- **Capabilities & static prefix:** Adapters declare `RouteCapabilities` so unsupported parameters (`temperature` on ChatGPT/Grok Build, `reasoning_effort` on `xai_api_key`, `tools` on `xai_grok_build`) are omitted cleanly and per-slot model IDs never leak across providers on fallback. `openai_chatgpt.py` hoists only the contiguous leading `system` block into `instructions` so prompt caching survives multi-turn tool loops.
- **Opt-in native structured tool calling (`AZOM_NATIVE_TOOLS`, default `"0"`):** When `AZOM_NATIVE_TOOLS=0` (default) or `ModelRequest.tools is None`, OpenAI Responses, OpenRouter, and xAI API payloads remain byte-for-byte identical to plain completion requests. When `AZOM_NATIVE_TOOLS=1`, `llm.py` threads `tools`/`tool_choice` into `ModelRequest`, `router.py` strips them for routes with `supports_tools=False` (`xai_grok_build`), `openai_chatgpt.py` sends Responses-format `tools` (retrying cleanly without `tools`/`tool_choice` on HTTP 400 `unsupported_parameter`) and parses `function_call` SSE items into `ModelResult.tool_calls`, `openrouter.py` / `xai_api_key.py` normalize definitions to Chat Completions `tools` and parse both non-streaming and streamed `message.tool_calls` into `ModelResult.tool_calls`, and `bot/wp_turn.py` + `bot/chat_agent.py` wire native schemas and `merge_native_tool_calls()` across WP, fast-read (`_FAST_READ_TOOL_SCHEMAS`), and `_run_non_wp_read_loop` (`web_*`) turns.
- **Live flag override:** `native_tools_enabled()` honors the Oscar dashboard override in `feature_flags.json` (mtime-cached) before process env `AZOM_NATIVE_TOOLS`, so a `/oscar/flags` toggle takes effect in `azom-bot` without a restart.
- **Channel isolation:** `AZOM_TELEGRAM_MODEL_ROUTE` applies only to `channel="telegram"` (optional `AZOM_MESSENGER_MODEL_ROUTE` for Messenger). `/model` session pins override `openrouter` slots only.
- **Circuit breaker (`AZOM_DATA_DIR/model_router_health.json`):** Cross-process cooldowns prevent batch stampedes on dead/rate-limited/auth-failing routes, auto-clear `OPEN_AUTH` on integer epoch or OAuth `generation` bumps (zero secret hashes stored), use single-flight `HALF_OPEN` probes, and are always bypassed by isolated `/oscar/models/test` and `/oscar/models/profiles/test` (`complete_slot` / `allow_fallback=False`, no fallback).

## Mission teams

[`orchestration/driver.py`](../skills/ecom_ops/orchestration/driver.py) calls `ModelRouter.complete_profile` for one decision at a time. Live decisions require all three process settings, `AZOM_USE_MOCK=0`, `AZOM_MISSIONS_LIVE_ENABLED=1` and `AZOM_MISSION_MODELS_ENABLED=1`. Mock missions use an offline simulation. A disabled live driver raises `disabled` before dispatch.

| Role | Existing profile used for mounts, limits and generation |
|---|---|
| Planner | `research_planner` |
| Specialist | `wp_code_deep` |
| Reviewer | `wp_code_deep` |
| Coding agent | `wp_code_deep` |
| Synthesizer | `research_synthesizer` |

[Project teams](SYSTEM_OVERVIEW.md#project-missions) use the same role profiles. A specialist can use `ask` once per assignment. A reply is a separate, evidence-bound `wp_code_deep` turn under the recipient's objective. Its model need not match earlier turns. The router excludes all specialist models, including those used for replies, from independent review. A reviewer may also share a single peer report with a specialist to resolve a conflict. A proposed alternative starts with a fresh budget, and its earlier reference material is kept separate from new observations. Ordinary project teams exclude local ledger contents, file paths and source text from model context.

In an [independent agent session](SYSTEM_OVERVIEW.md#independent-agent-sessions), the lead uses the planner profile. In `--solo` mode it can request scoped reads, issue a labelled direct answer or assign work to the team. A valid direct answer needs every required observation and must cite all observed checks. This path consumes the same attempt budget. It never sets an independent-review marker or produces an artifact. Prior answers stay in the lead's untrusted context, labelled as unreviewed. A delegated review still requires a distinct reviewer model. Conversation context carries no checkout paths or Git content. Private discussion messages are not model input unless the operator submits a specific message for revision.

Interactive sessions add a `clarify` decision for the planner and primary specialists while they still have turn and call capacity. Each can ask once per planning round. The model supplies one question with either no suggestions or two or three distinct suggestions. The planner's reply becomes team context. A specialist's reply goes to that specialist and the review and synthesis stages. Consultation requests receive neither. Replies are untrusted preferences. They cannot change the permissions, supply evidence or count as approval.

The mission supplies its own prompt and decision validator. Profile overrides still control model selection. Only text messages are sent. The driver suppresses unrelated profile schemas, supplies no tools and rejects native tool calls. Grok Build stays in its one-turn, tools-disabled mode with a pinned model and no internal model switch. The validator accepts one JSON object, including a single surrounding markdown fence, and still rejects prose around that object. Evidence arrays must contain exact check IDs, not observation summaries. When the operator required specific groups, a planner `blocked` response is invalid.

The router resolves `inherit_env` before checking excluded models. It compares identifiers across provider prefixes, case, routing suffixes, `-latest` and dated snapshots. HTTP adapters must return a matching model identifier. For Grok Build, the identifier is the model passed to the CLI. Missing or conflicting identities cannot validate a decision. A reviewer needs a configured model distinct from the specialists. A different route to the same model cannot satisfy that requirement.

Each allowed attempt, including fallback and ChatGPT request replays, reserves a mission call and checks the deadline. Cancellation or reservation denial stops the turn. The router skips routes in cooldown even if every route is unavailable. Successful fallback retains the safe failure classes of earlier attempts. Raw responses and provider error bodies stay out of the mission record. Specialist and coding profiles can escalate a schema failure to another eligible slot. Ordinary project roles get one repair attempt that restates the JSON, length and check-ID limits without echoing the rejected body.

### Coding turns

The [coding action](SYSTEM_OVERVIEW.md#coding-jobs) is an explicit exception to the ordinary team's source restrictions. The CLI or dashboard must submit an Oscar-authorized worktree, file list or bounded directory scope, goal and mandatory checks. Live execution requires the three mission settings above plus `AZOM_AGENT_WORKTREES_ENABLED=1` and `AZOM_AGENT_CODING_ENABLED=1` in the process. Any configured fallback in the coding profile may receive the selected text. Never include customer data or secrets. Verification without writable files uses no model unless Oscar requests a [local image assessment](#local-image-assessment).

With `--edit-under` or `--read-under`, a separate coding-profile task chooses up to twelve additional existing files. The model receives candidate names, up to three declaration names per file and the exact fixed inputs and checks. It may make two literal searches in the approved candidates and select a subset. Common test and fixture paths are read-only during automatic selection. Keep required acceptance files explicitly read-only. Source text, search queries and excerpts from this step stay out of the mission record. The selected filenames and action types remain visible.

`code_decisions.py` sends the operator goal and nonce-delimited JSON containing untrusted text windows, requested checks, file lengths and bounded diagnostic facts. A model can request another character window, search the selected text with a literal query, make up to eight exact replacements in one batch, stop or request an extra sandbox command if Oscar allowed it. Search returns at most 20 short excerpts across the inputs, with at most five per file. The search results stay in that editing loop. The model never chooses the checkout, required tests, browser actions or publication policy. Browser images and comparison overlays stay out of text model prompts. HTTP bodies and raw command output are excluded. The coding model sees the step list, failed step number, document and API counts, and per-viewport change measurements including the bounding rectangle. It cannot change the approved route sequence or pixel budget. The editor sees its previous action types. An identical inspection repeated twice closes that action on the next step. The final decision cannot request another inspection. A single editor gets up to eight decisions and four edit batches within the shared 24-attempt budget. Failed routes and model spend remain visible even if a fallback supplied the decision. Single-editor mode has no independent review.

With `--team`, the coding profile first partitions all writable paths into up to three disjoint assignments. Each author gets up to four decisions against the same snapshot. The integration step repeats all mandatory checks before a different model can accept the exact digest or request a correction at a named file and line. The reviewer must differ from every model that contributed changes, including changes retained from earlier rounds. It sees complete replacement ranges and bounded surrounding context. An oversized change requires a smaller job. A rejected integration can trigger a new wave, up to four waves total, within the original attempt budget. A mock reviewer is a simulation.

Use `--team --authors 2 --distinct-authors` or choose three authors when the first round needs a different model per assignment. Under the active task lease, each editor claims a normalized model identity in the mission transaction. Siblings skip claimed identities, including equivalent aliases and fallback choices. A skipped slot consumes no provider call. Integration checks actual identities against those claims. A later correction may reuse an editor. The independent review still covers the whole change.

For a local job, add `--local-models`. The pool needs a separate `reviewer` identity in addition to the requested number of `coder` identities. The worker sets one reviewer aside before dispatch. The two-entry example below supports two-model review and needs another coder for two distinct authors. Live jobs use the configured profile and fail if eligible slots run out. Simulated teams cannot satisfy the flag.

### Local inference for synthetic sessions

On Linux, Oscar can select real local inference from the CLI or dashboard in mock mode. The service never starts a model server or downloads weights. Use synthetic data, trusted servers running offline, separate model weights and no request logging. Configure the process running the CLI, dashboard and workers alike. For example, with two operator-managed [llama.cpp servers](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) using the matching aliases and Unix sockets, set the following variables.

```bash
export AZOM_USE_MOCK=1
export AZOM_AGENT_LOCAL_MODELS='[{"id":"qwen2.5-coder-1.5b","socket":"/run/azom-models/coder.sock","roles":["coder","specialist","synthesizer"]},{"id":"qwen3-1.7b","socket":"/run/azom-models/review.sock","roles":["planner","reviewer"]}]'
```

- Select `--local-models` on `session start`, `spawn` or `code`. Starting a session with this flag binds subsequent turns and forks to that configuration. Selecting the flag for an individual coding job binds that job and its corrections. Without opt-in, mock mode simulates model decisions.
- Configure one to four unique aliases and socket paths. Omit `roles` to allow all text roles. The team planner for edits uses `coder`. The project planner uses `planner`. The router tries entries in order within an eligible role. Keep a distinct reviewer available. Aliases identify configured servers. Checking an alias cannot prove the identity of the weights loaded by an operator.
- Use private directories and sockets owned by the worker user or root. The router checks parent directories, file type, ownership, Unix peer credentials, a single matching model at `/v1/models` and the identity returned by `/v1/chat/completions`. It sends no API credentials and opens no TCP connection. An explicitly local job has no cloud or simulated fallback.
- `decision_schema.py` derives a decoding schema from the actions, evidence IDs and file scope available to the current role. The same validators still run after generation. Each inference attempt is reserved against the existing deadline and call budget. A local editor can repair one invalid decision within the original 75-second deadline. It starts again from the same input without access to the rejected text. For one writable file the repair schema permits just one replacement. The reported external inference cost is zero. Compute and local operating costs are outside this metric.
- Removing or changing the pool stops workers from picking up bound turns. Restore the original configuration to continue. A saved checkout can still be rolled back through an unexpired checkpoint when the local models are offline. Workspace permissions and version checks still apply.

### Local image assessment

Add an explicit visual-only entry to the same `AZOM_AGENT_LOCAL_MODELS` array before starting the session. A text model never inherits image access. For example, start a separate offline [Qwen3-VL server](https://huggingface.co/Qwen/Qwen3-VL-2B-Instruct-GGUF) with its matching multimodal projector and use the following entry.

```json
{"id":"qwen3-vl-2b","socket":"/run/azom-models/visual.sock","roles":["visual"]}
```

Oscar must opt in with `--visual-check` and a local model binding. The worker first runs the required commands, browser assertions and pixel limit. If these pass, the router checks the local model identity and requires `/props` to report `modalities.vision=true`. Each call receives a fixed instruction, the operator's question and one freshly encoded final PNG with metadata removed, scaled to fit 768 × 768. No image path, remote URL, source, overlay or previous image goes to the image model. Local images cannot enter cloud routing.

Each screen consumes a separate attempt within the same 24-call ceiling. The per-view decision is `yes`, `no` or `uncertain`. Both screens must return `yes`. A malformed reply or an unavailable model fails the job. A negative decision can prompt the editor to try again. Screens are untrusted and models can misinterpret them. Keep semantic assertions and independent code review for important behavior.

## Refresh ownership

| Order token | route_id | Who refreshes | `app_owned_refresh` | `cost_usd` |
|-------------|----------|---------------|---------------------|------------|
| `chatgpt_oauth` | `chatgpt_oauth` | Azom | true | `0.0` (subscription) |
| `xai_grok_build` | `xai_grok_build` | Grok Build | false | `0.0`, `usage_known=false` unless the CLI reports usage (it does not today) |
| `xai_api_key` | `xai_api_key` | Operator rotates `XAI_API_KEY` | false | `0.0` against OpenRouter cap; `cost_kind="estimated_external"` + `estimated_cost_usd` in meta |
| `openrouter` | `openrouter_api_key` | Operator rotates `OPENROUTER_API_KEY` | false | Estimated per model (or actual `usage.cost` when returned). Callers record that estimate once against the cap. |

## ChatGPT OAuth

Azom is its own public OAuth client. Endpoints come from env:

| Env | Role |
|-----|------|
| `OPENAI_SIWC_CLIENT_ID` | `dynamic_agent_client` for the first registration, or a saved issued id |
| `OPENAI_SIWC_REDIRECT_URI` | Dashboard callback, exact match. Default `http://127.0.0.1:<DASHBOARD_PORT>/oauth/openai/callback` |
| `OPENAI_SIWC_AUTHORIZATION_URL` | Authorize endpoint. Default `https://auth.openai.com/api/accounts/authorize` |
| `OPENAI_SIWC_TOKEN_URL` | Token endpoint. Default `https://auth.openai.com/api/accounts/oauth/token` |
| `OPENAI_SIWC_HOST_ID` | Stable host URI (`urn:uuid:...`, `urn:ietf:params:oauth:jwk-thumbprint:...`, or `did:key:...`). Default generates `urn:uuid:<uuid4>` once in `AZOM_DATA_DIR/openai_siwc_host_id` |
| `OPENAI_MODEL` | Responses model. Default `gpt-5.2` when unset. |
| `OPENAI_SIWC_SCOPE` | Optional. Default includes `openid profile email offline_access resource.invoke chatgpt.tokens.use.direct`. |
| `OPENAI_SIWC_RESOURCE` | Optional. Default `https://api.openai.com/v1`. |
| `OPENAI_SIWC_AGENT_NAME` | Optional. Default `Azom`. Sent only on first dynamic registration. |

Flow:

When none of those five variables is set, Azom uses the defaults above. If any one of them is set, the others are not filled in.

1. Oscar opens `/oauth/openai/start` (Oscar role, existing Basic Auth).
2. Azom creates random `state` (10 minutes), PKCE S256, and `nonce`.
3. The browser goes to the configured authorize URL. `offline_access` is always in the default scope.
4. `/oauth/openai/callback` checks `state` with `hmac.compare_digest`. A mismatch does not clear the pending session. Expiry does.
5. First registration must receive an issued `client_id` on the callback. That id is what the token request uses. `dynamic_agent_client` is never stored as the issued id. A callback client id that disagrees with an already issued id is rejected.
6. The token request is form-encoded and includes `resource`. The whole token set is saved atomically with `generation=1`.
7. Inference uses `POST https://api.openai.com/v1/responses` with `stream=true`, `store=false`, `input` as an array, and `max_output_tokens`. System text goes to `instructions`. Developer text stays `developer`. `temperature` and `max_tokens` are not sent.
8. SSE is read until `response.completed` or `[DONE]`. Visible text is the joined `response.output_text.delta` values. If a later `response.output_text.done` `text`, or `response.completed` `output_text` / `output[].content[].text`, is non-empty and the deltas are empty or that full text starts with the delta text, the full text is used. Deltas and the full text are not concatenated. Usage comes from `response.completed`. Classify (`cases_classify`) and Oscar's isolated test ask for 512 output tokens, because a reasoning model can spend a small budget before any visible text. `cases_draft` uses 450 profile tokens (400 non-profile fallback) and `product_copy` passes 600 (650 in `config/model_profiles.yaml`). `temperature` is still not sent.

Refresh:

- Runs under the provider+account lock (15s timeout). `fcntl.flock` on Ubuntu. `msvcrt` on Windows so local tests can serialize threads.
- After the lock, the session is read again. A newer fresh generation is used and is not rotated again.
- Refresh is not done before `earliest_refresh_at`. The token field is treated as seconds from now.
- HTTP 401 on inference refreshes at most once, even if the access token has not expired, then replays the request once. A second 401 stops.
- HTTP 403 and 429 do not refresh. 403 is `ModelAuthError` code `forbidden`. 429 is `ModelRateLimitError`.
- `invalid_grant`: if another process already saved a newer fresh generation, that generation is used. Otherwise `needs_reauth=true` and automatic refresh stops.
- If the provider rotated the token and Azom cannot save the new file, the session is marked `needs_reauth` with code `persist_failed`. Reconnect. Do not keep refreshing.

`id_token` is stored and is not signature-verified. `status()` sets `id_token_verified` to false. Do not treat email or `sub` inside that token as checked.

The authorize redirect does not include `id_token_hint`, so the id token is not placed in a `Location` header.

## xAI

**Grok Build** runs `XAI_GROK_BIN` (default `grok` once the route is enabled) as one headless turn: `--model`, `--prompt-file`, `--max-turns 1`, `--no-subagents`, `--disable-web-search`, `--no-memory`, `--verbatim`, `--tools` with an empty list. The prompt is written to a temp file mode `0600` inside an empty temp directory that is removed afterwards. It is not placed on argv and it is not written to stdin. `--single` is not used: this CLI rejects `--single` together with `--prompt-file`. `--permission-mode plan` is not used: a probe of that mode waited without printing a completion. `--print` does not exist on this build. A missing binary is `ModelConfigError`. The call's idle timeout is `ModelRequest.timeout` (30 seconds for Telegram). Each new Grok session phase `streaming_reasoning` or `streaming_text` resets that idle window. `waiting_for_model` does not. `AZOM_XAI_GROK_HARD_TIMEOUT` (default 180, maximum 600) still stops a stream that never finishes. A timeout is `ModelUnavailableError`. A non-zero exit whose stderr looks like a login failure is `ModelAuthError` with code `exit_N`. Every other non-zero exit is `ModelUnavailableError` with code `exit_N`. The error string does not copy stderr. `status()` reports `connected=false` and `auth_checked=false` even when the route is enabled, because checking login would spawn the CLI or read `auth.json`. `refresh_owner` is `grok_build`. An empty tool list is the restriction Azom can set without guessing tool names. It is not a separate sandbox proof. The router still tries the next configured route after a Grok failure. Telegram read-tool rounds pass `grok-4.3` and `--reasoning-effort low`, with a 20 second idle timeout and a 45 second hard cap inside a 90 second tool phase; `grok --model grok-4.3 models` does not reject that id, so a later model-not-found failure retries once with `grok-4.7-build-fast` and the same effort, while other Telegram prose keeps `XAI_MODEL`.

**API key** sends `model`, `messages`, `max_tokens`, and `temperature` to `https://api.x.ai/v1/chat/completions`. 401 is auth, 429 is rate limit, other 4xx/5xx are unavailable.

Oscar can start `grok login --device-auth` from `/oscar`. The page shows the verification URL and the short user code, then polls `GET /oscar/models/xai/login/status` every two seconds while the status is `pending`. The poll stops on `finished` or `failed` and replaces the paragraph in place. The child is started with stdin closed so it cannot wait on the dashboard console. Grok Build stores the session. Azom does not read `auth.json` and does not store an xAI access or refresh token. A zero exit sets `AZOM_XAI_GROK_BUILD=1`.

Telegram free text uses `AZOM_TELEGRAM_MODEL_ROUTE` when it is one of `chatgpt_oauth`, `xai_grok_build`, `xai_api_key`, or `openrouter`. That call does not fall through to the next route. For the two xAI routes the model id is `XAI_MODEL`. A `/model` session pin is sent only when the Telegram route, or the first configured route, is OpenRouter. Other callers keep `AZOM_MODEL_ROUTE_ORDER`.

**TODO / blocker:** direct app-owned xAI OAuth refresh is not implemented. Do not add an Azom-owned xAI client or token file. The note lives in `skills/ecom_ops/model_router/xai_grok_build.py`.

## OpenRouter and budget

OpenRouter stays a fallback. When `OPENROUTER_MODEL` is unset the model id is `deepseek/deepseek-v4.1-flash-1017`. The chat-completions URL, `HTTP-Referer: https://azom.se`, and `X-Title: AzomOps-Agent` are unchanged. Oscar searches ids from `/oscar?model_q=&catalog=openrouter` (or `catalog=xai` when `XAI_API_KEY` is set). The search calls the provider model list, not a completion. Estimated cost is `0.15` USD / 1M input tokens + `0.60` USD / 1M output tokens, minimum `0.0001` when usage exists.

The USD cap in `config/limits.yaml` applies to that estimate only. By default, route telemetry stores `cost_usd=0` and puts `estimated_cost_usd` in meta. Classify, draft, product description, and chat record that estimate once on success. An unparseable classify or product body still records it. Oscar's isolated OpenRouter test records `llm_model_test` with the same estimate. The estimate is at least `0.0001` for any returned completion, including when the provider omits token counts.

Guarded mission calls use the lower of the configured cap and USD 100. The OpenRouter adapter records the charge once on `model_openrouter` before it releases the reservation. A rejected identity or invalid decision still consumes budget. The driver returns cumulative `cost_usd` for the turn on success or `DriverError`. Use that value for the mission's own total without charging telemetry again.

If the cap is exhausted and no other route is configured, classify, draft, and product description return `None` and telemetry records `llm_budget_skip` without an HTTP call. If another route is configured, those flows may still call it.

External web search and Deep Research calls (`SearchRouter` / `SafePublicHttpClient`) are strictly isolated from this `$100` OpenRouter cap: they log `cost_usd=0.0` and track external provider spend separately via `meta.estimated_search_usd` against `monthly_external_usd_cap` (`25.0` USD) in `config/research.yaml` (see [`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md)).

## Session files

```text
$AZOM_DATA_DIR/model_oauth/<provider>_<account_id>.json
$AZOM_DATA_DIR/model_oauth/<provider>_<account_id>.lock
```

Writes use a temp file in the same directory, `fsync`, `os.replace`, and `chmod 0600`. `public_view()` whitelists status fields. It does not include `access_token`, `refresh_token`, `id_token`, `code_verifier`, `oauth_state`, or `nonce`.

`model_oauth/` is gitignored. `bin/backup-azom-data.sh` excludes it, and the same script excludes `ssh-keys/`. A normal backup cannot restore ChatGPT or the per-site private SSH keys. Oscar keeps a separate encrypted copy only if off-box restore is required.

Last isolated test result is `AZOM_DATA_DIR/model_router_status.json` (route id, ok, error class, error code, model, provider, time). It is outside `model_oauth/` so ordinary backups may keep it.

## Dashboard

Oscar only, existing CSRF on POST:

| Action | Path |
|--------|------|
| Status on `/oscar` | Preferred route, `model_all_routes` (all routes + circuit breaker state: `CLOSED` / `OPEN_TRANSIENT` / `OPEN_RATE` / `OPEN_AUTH` / `HALF_OPEN`), connected & plan-usage flags, model id, last test, needs_reauth, generation, readable UTC expires (`expires_at_iso`), refresh owner, host id |
| Save model ids | `POST /oscar/models/settings` writes `OPENAI_MODEL`, `XAI_MODEL`, `OPENROUTER_MODEL`, and `AZOM_XAI_GROK_BUILD` to `runtime.env`. Empty model fields stay unchanged. |
| Profile mounts & breaker | `POST /oscar/models/profiles/save`, `/oscar/models/profiles/test` (isolated, no fallback), `/oscar/models/profiles/reset`, and `POST /oscar/models/breaker/reset` (manual circuit reset; `OPEN_AUTH` also auto-clears on connect/login/save). |
| Anslut / Återanslut | `GET /oauth/openai/start` |
| Callback & manuell fallback | `GET /oauth/openai/callback` (state check; code is not copied into the next redirect) and `POST /oauth/openai/complete-manual` (Oscar-only paste of full `127.0.0.1` loopback callback URL for remote VPS) |
| Telegram `/oauth` (Oscar-only) | `/oauth`, `/oauth chatgpt`, `/oauth xai`, `/oauth test <route>` and natural Swedish (`"länka chatgpt/x.ai oauth"`) with inline buttons. Pasted callback URLs are deleted (`deleteMessage`) and exchanged ephemerally without writing `code`/`state` to SQLite or chat history. |
| Testa modell | `POST /oscar/models/test` with one `route_id`. Prompt: `Reply with the single word PONG. Do not call tools.` `max_output_tokens` is 512. The page does not call it on load. |
| Koppla från | `POST /oscar/models/chatgpt/disconnect` |
| xAI login | `POST /oscar/models/xai/login` runs `grok login --device-auth` and shows the code. `GET /oscar/models/xai/login/status` is Oscar-only and returns status, URL, code, and detail. The page polls it while status is `pending`. Azom does not read `auth.json`. |
| Model search | `GET /oscar?model_q=&catalog=openrouter`, `catalog=openai`, or `catalog=xai`. Choosing a row fills the matching model field (`OPENROUTER_MODEL`, `OPENAI_MODEL`, or `XAI_MODEL`). Save still writes `runtime.env`. |
| xAI | Grok Build enable flag and model id. `XAI_API_KEY` is an Oscar secret (opt-in fallback; logs `cost_kind="estimated_external"` with `cost_usd=0.0` so OpenRouter cap is untouched). Direct app-owned xAI OAuth stays unavailable. |
| Behavior | `GET/POST /oscar/behavior` edits the 7 versioned prompts in `config/prompts.yaml`: `classify` (`v1.1`), `draft` (`v1.2`), `chat` (`v1.9`), `product_desc` (`v1.0`), `wp_coder` (`v1.8`), `research_planner` (`v1.0`), and `research_synthesizer` (`v1.1`). The bot reads current prompt text from disk; chat appends fixed runtime policy and attaches the WordPress tool guide conditionally (`wp` / `wp_drift` turns only). Changed prompt text gets a new version. |
| Usage | `GET /data/telemetry` filters action, route, and errors. Meta is shown without secret-like keys. |
| History | `GET /data/audit` reads `audit.jsonl`. Jonatan can read it. A `cases` target links to the case. |

## Telemetry

A successful route records provider, `route_id`, model, token counts when known, `usage_known`, and `cost_kind` (`subscription`, `unmetered`, or `estimated`). When `ModelRequest.tools` is supplied, `router.py` also records token-free `native_tools_used` (boolean) and `tool_call_count` (integer) without logging tool arguments, tokens, or raw provider text. Failures record `route_id`, `error_class`, and `error_code` only. `llm_support_classify`, `llm_support_draft`, and `llm_product_desc` store the model id from the result that served the call. They do not store the OpenRouter default when another route answered. An unparseable classify or product body stores that same model id. `redact_secrets` still runs. Keys containing `TOKEN`, `CODE_VERIFIER`, `AUTHORIZATION_CODE`, or `OAUTH_STATE` are redacted. Do not put raw provider text in meta.

## Tests

`tests/test_model_router.py`, `tests/test_model_session_store.py`, `tests/test_openai_chatgpt_oauth.py`, `tests/test_xai_routes.py`, `tests/test_llm_router_integration.py`, `tests/test_model_dashboard.py`, `tests/test_wave3_router_and_bot.py`, `tests/test_wave4_bot_native_and_sqlite.py`.

`tests/test_team_driver.py` exercises reservations, model identity, schema failures, cost accounting and routing with synthetic adapters. `tests/conftest.py` clears provider and route-order environment variables for each test and resets the router singleton.

## Related

- Architecture & dependency atlas: [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md)
- Live OAuth connect runbook: [`runbooks/model-oauth.md`](runbooks/model-oauth.md)
- Web Search & Research profiles: [`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md)
- Channel bot routing: [`TELEGRAM_OPENCLAW.md`](TELEGRAM_OPENCLAW.md) · [`MESSENGER_OPENCLAW.md`](MESSENGER_OPENCLAW.md)
