# Granskningsrapport: Verktygskedjor, Verktyg & Skills (`AzomOps-Agent`)

**Purpose:** Historisk teknisk granskning av AzomOps-Agents verktygskedjor (toolchains), ursprunglig granskningsbaslinje (commit `7462fe2`: 81 WP-verktyg, 17 chatt-/fast-read-verktyg, 16 `SKILL.md`-filer, 22 `PLAYBOOK_TOPICS`) samt efterföljande Våg 0–4-åtgärder (som stängde alla `P0`-fynd) inför nuvarande v3.0.0-baslinje (`TOOL_REGISTRY=80`, `PLAYBOOK_TOPICS=23`, `16` skills).  
**Audience:** Kodningsagenter, granskare, arkitekter och operatörer (Oscar / Jonatan) som jämför historisk åtgärdsevidens med dagens produktionskontrakt.  
**Read this first:** [`CURRENT_STATE.md`](CURRENT_STATE.md) (aktuell v3.0.0-status och sanningskälla), [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md), [`TOOLCHAIN_REVIEW_FRAMEWORK.md`](TOOLCHAIN_REVIEW_FRAMEWORK.md) (metodik, `P1`–`P8`, skala `1–5`, `P0`–`P3`, anti-patterns och Release Gates).

> **Baslinjenotis (Historisk ögonblicksbild vs. nuvarande `3.0.0`):** Avsnitt 1–5 nedan bevarar den oförändrade baslinjegranskningen från commit `7462fe2` (`81` verktyg / `22` playbooks), och Avsnitt 6.1 dokumenterar Wave 0–4-stängningen (`79` verktyg / `22` playbooks). Efter tillägget av Staging Mirror & 4-Stage Promotion Pipeline (`wp_staging_status` + `staging_mirror_and_promotion`) gäller i nuvarande **v3.0.0**: `TOOL_REGISTRY=80` (`ALL_FILE_TOOLS=73`, `WP_TOOL_NAMES=17`, `READ_ONLY_TOOLS=48`, `PARALLEL_SAFE_TOOLS=48`, `0` dolda/legacy `fe-*`), `_FAST_READ_TOOL_SCHEMAS=4` (`0` skuggverktyg), `RESEARCH_TOOL_SCHEMAS=5`, `PLAYBOOK_TOPICS=23`, `16` `SKILL.md`-filer, `9` modellprofiler och `13` research-profiler.

## Glossary

| Term | Betydelse |
|------|-----------|
| **Toolchain A–D** | De fyra huvudsakliga verktygskedjorna: **A** kärnchatt & `_run_fast_read_loop`, **B** `_run_non_wp_read_loop` (webb/research + fast-read), **C** `run_bounded_wp_tool_loop` (WP drift) + `run_bounded_page_review_loop`, **D** `run_bounded_file_tool_loop` (WP fil/arbetsyta). |
| **`TOOL_REGISTRY`** | Den deklarativa sanningskällan i `skills/ecom_ops/wp_ops/tools/registry.py` (**80** `ToolSpec`-registreringar i nuvarande v3.0.0; historiskt `81` vid baslinjegranskningen `7462fe2` och `79` efter Wave 4-svans). |
| **`_READ_LOOP_TOOLS`** | Lättviktsläsverktygen i `skills/ecom_ops/bot/chat_agent.py` (`_FAST_READ_TOOL_SCHEMAS` i `wp_turn.py`): historiskt `11` st (varav `7` skuggade `TOOL_REGISTRY`), i nuvarande v3.0.0 bantade till **4** (`lookup_order`, `list_recent_orders`, `list_posts`, `show_post`; **0** skuggverktyg). |
| **Skuggverktyg** | Verktyg som nämns i guide men saknas i loopens faktiska schema/whitelist, eller verktyg som dubblerar ett `TOOL_REGISTRY`-verktyg i en annan loop med annat kontrakt. |
| **3-vägsdrift** | Att promptguide (`guides.py`), schema-export (`registry.py` / `wp_turn.py`) och runtime-whitelist (`loops.py`) tillåter olika uppsättningar verktyg. |
| **Release Gate** | Beslutsregel från [`TOOLCHAIN_REVIEW_FRAMEWORK.md`](TOOLCHAIN_REVIEW_FRAMEWORK.md): `GO` (`0` P0, `0` P1, lägst `>= 3`), `CONDITIONAL GO` (`0` P0, lägst `>= 3`), `NO-GO` (minst ett `P0` eller `<= 2` i `P4`/`P5`). |

---

## 1. Executive Summary & Helhetsbetyg

Helhetsbedömningen för hela ekosystemet landar på **`NO-GO` för bredare mall-instansiering och full `AZOM_NATIVE_TOOLS=1`-utrullning utan föregående åtgärd**, drivet av **4 distinkta `P0`-blockerare**, utbredd **3-vägsdrift mellan guider/scheman/loopar**, **0/325 parameterbeskrivningar**, **7 skuggverktyg**, **0/16 `SKILL.md`-filer kopplade till Python-runtime** och tung **Azom-/CarPlay-/SE-NO-DK-hårdkodning**.

Samtidigt finns mycket starka byggstenar som bör bevaras och återanvändas som referensmönster: den deklarativa kärnan i `TOOL_REGISTRY` (`registry.py`), SSRF-/brandväggsskyddet i `integrations/_http_guard.py` + `research/firewall.py`, SHA-256-bundna HITL-planer och Change Vault, den deterministiska 4-stegsloopen i `review/page/loop.py`, samt `ProgressEvent`/`LiveStatusBoard` i Telegram.

### 1.1 Verifierade baslinjesiffror

| Mätpunkt | Verifierat värde | Evidens / Notering |
|---|---:|---|
| **`TOOL_REGISTRY` totalt** | **81** | `drift`: 10 · `file`: 53 · `workspace`: 18 (`WP_TOOL_NAMES`: 11 · `ALL_FILE_TOOLS`: 74 · `FILE_TOOL_SCHEMAS`: 73 · delade: 4 · `parallel_safe`: 45 · `untrusted_output`: 38 · `mutates_workspace`: 10 · `deep_phase`: 35) |
| **Parameterbeskrivningar i `TOOL_REGISTRY`** | **0 / 325** (0 %) | **80 / 81** verktyg saknar `"description"` på samtliga parametrar (`wp_list_sites` har 0 params); **81 / 81** sätter `"additionalProperties": False` |
| **Native schema-payload (`export_openai_tools`)** | **34 404** tecken / **34 498 B** | ~**8 601–8 625** tokens för 81 verktyg (`read_only_only=True`, 45 verktyg: **16 612** tecken / **16 657 B**, ~**4 153–4 164** tok) |
| **Systemprompt `chat_wp_file` (`web=True`)** | **12 839** tecken / **13 099 B** | ~**3 275** tokens; endast **147 tecken** kvar under testtaket `< 12986` i `tests/wp/test_wp_tool_guide.py:82` |
| **Kombination `chat_wp_file` + 81 native tools** | **~11 900** tokens | 3 275 prompt-tokens + 8 625 schema-tokens på varje tur när `AZOM_NATIVE_TOOLS=1` |
| **`_READ_LOOP_TOOLS` + chattfunktioner** | **11** + **6** | **7 / 11** `_READ_LOOP_TOOLS` skuggar `wp_*`-verktyg i `TOOL_REGISTRY`; `RESEARCH_TOOL_SCHEMAS` (5) driver mot `TOOL_REGISTRY` på **3 / 5** verktyg |
| **`skills/*/SKILL.md` i Python-runtime** | **0 / 16** läses i runtime | Totalt **145 095 B** / **144 654** tecken över 16 `SKILL.md`-filer (+ **0** anrop till `skills/ecom-ops/integrations.py`) |
| **`PLAYBOOK_TOPICS` (`playbooks.py`)** | **22 / 22** | 100 % synkade med `WP_TOOL_GUIDE` och `wp_playbook`; 61 av 81 `TOOL_REGISTRY`-verktyg nämns i minst en playbook |
| **Kontraktstester (4 baslinjefiler)** | **20 / 20** gröna | Passerar trots `0/325` param-beskrivningar, driftloop-glapp och saknade `wp_shop_intel_*` i `WP_TOOL_GUIDE` |
| **Riktade Tier 3-tester (12 sviter)** | **11 / 12** gröna | `tests/wp/test_wp_research_integration.py` gav 3 fel (2× saknad `paramiko` lokalt på Windows + 1× `active_review_meta=None`) |

### 1.2 Scorecard per Toolchain (`Toolchain A`–`D`)

| Toolchain | Kärnmoduler | `P1` | `P2` | `P3` | `P4` | `P5` | `P6` | `P7` | `P8` | Medel | Lägst | Utfall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **Toolchain A:** Core E-com & Fast-Read Loop + Routing/Clarifier/Model Router | `bot/{chat_agent,handlers,wp_turn,wp_intents,change_clarifier,steer_router}.py`, `model_router/` | 2 | 2 | 2 | 3 | 3 | 3 | 4 | 2 | **2.6** | **2** | **CONDITIONAL GO** (`NO-GO` för ny mall) |
| **Toolchain B:** Non-WP Web Research & Read Loop | `chat_agent.py:_run_non_wp_read_loop`, `research/tools.py`, `wp_turn.py` | 3 | 2 | 3 | 3 | 3 | 2 | 4 | 2 | **2.8** | **2** | **CONDITIONAL GO** (`NO-GO` p.g.a. schema-/taint-drift) |
| **Toolchain C:** WP Drift Loop & Page Review Loop | `wp_ops/tools/loops.py:run_bounded_wp_tool_loop`, `review/page/loop.py` | 3 | 2 | 2 | 3 | 2 | 3 | 4 | 3 | **2.8** | **2** | **NO-GO** (`P0` i `parallel_safe` + drift-split) |
| **Toolchain D:** WP File / Workspace Mega-Loop | `wp_ops/tools/{loops,loop_state,guides,registry}.py`, `wp_turn.py` | 2 | 2 | 2 | 3 | 2 | 2 | 4 | 3 | **2.5** | **2** | **NO-GO** (`P0` `untrusted_output` + 81-schema dump) |

*(Notering: Inom Toolchain C håller delkedjan `run_bounded_page_review_loop` enskilt hög nivå i `P4`/`P5`/`P7`, men helhetsbetyget för Toolchain C dras ned av `run_bounded_wp_tool_loop` och dess 3-vägsdrift + `P0`-felklassning av `wp_seo_audit`.)*

### 1.3 Scorecard per Tier (`Tier 1`–`Tier 4`)

| Tier & Omfattning | `P1` | `P2` | `P3` | `P4` | `P5` | `P6` | `P7` | `P8` | Medel | Fynd (`P0`/`P1`/`P2`/`P3`) | Utfall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| **Tier 1:** Kärnchatt, Routing, Model Router, 11 `_READ_LOOP_TOOLS` + 6 chattverktyg, 6 Core/Ops Skills | 2 | 2 | 2 | 3 | 3 | 3 | 4 | 2 | **2.6** | `0 / 9 / 11 / 3` (+13 verktygsfynd, 20 skillfynd) | **CONDITIONAL GO** (`NO-GO` för verktyg & `openclaw-upgrade`) |
| **Tier 2:** WP-loopar (`C`+`D`), 54 WP-kärnverktyg, `WP_SKILL_GUARDRAILS.md`, 5 WP Skills, 12 Playbooks | 2 | 2 | 2 | 3 | 2 | 2 | 4 | 3 | **2.5** | `2 / 9 / 10 / 4` | **NO-GO** |
| **Tier 3:** Web Search, Deep Research (`research/`), `shop_intel/` (10+5 verktyg), 3 Skills, 2 Playbooks | 2 | 2 | 3 | 3 | 4 | 2 | 4 | 3 | **2.9** | `1 / 7 / 8 / 3` | **NO-GO** |
| **Tier 4:** SEO Studio (8), Plugin Lifecycle (6), Bridge (3), Yt-paritet, 2 Skills, 8 Playbooks | 2 | 2 | 2 | 2 | 3 | 3 | 3 | 3 | **2.5** | `3 / 4 / 3 / 0` (toppfynd) | **NO-GO** |

---

## 2. Systemiska grundorsaker (Cross-Cutting Root Causes)

Granskningen tvärs alla fyra tiers visar att de enskilda buggarna faller tillbaka på **åtta tvärgående rotorsaker (`RC-1`–`RC-8`)**:

### `RC-1` — Splittrad sanningskälla och 3-vägsdrift i loop- och schema-kontrakt (`AP-03`, `AP-04`)
Trots att `TOOL_REGISTRY` (`registry.py:23-380`) byggdes som en enda deklarativ sanningskälla har flera manuella sidolistor lagts ovanpå den:
- **Driftloopen (`Toolchain C`):** `WP_TOOL_NAMES` (`registry.py:292`) har **11** verktyg, `_WP_DRIFT_ALLOWED_TOOLS` (`loops.py:87-104,166`) lägger till `_BRIDGE_READ_TOOLS` (6 st) + `_DRIFT_EXTRA_TOOLS` (`wp_shop_intel_run` + 3 redan i `WP_TOOL_NAMES`) = **18** verktyg, och `WP_DRIFT_TOOL_GUIDE` (`guides.py:21-41`) listar **19** verktyg (inkl. 2 filverktyg på rad 37). Resultatet blir att **7 tillåtna driftverktyg** saknar native JSON-scheman i `chat_wp_drift` (`wp_turn.py:404-408`), medan `wp_read_theme_plugin_file` ligger i `WP_TOOL_NAMES` men saknas i `WP_DRIFT_TOOL_GUIDE` och avvisas av `loops.py:992`!
- **`AUTOUPDATE_PRESETS`-krasch (`P0`):** `tools/plugins.py:575`, `cli.py:635` och `plugins_routes.py:367` exponerar `{"disable_all", "non_critical_only", "security_only", "custom"}`, medan `plugin_policy.py:32-34` godkänner `{"all_off", "non_critical_only", "allowlist_only"}` → 3 av 4 presets kraschar i `PluginOpsService.plan_plugin_autoupdate` (`plugin_service.py:1210`).
- **Research-schemadrift:** `RESEARCH_TOOL_SCHEMAS` (`research/tools.py:35-142`) driver mot `TOOL_REGISTRY` (`wp_ops/tools/research.py:214-312`) på **3 av 5** delade verktyg (`profile.default` `"auto"` vs `"deep_general"`, `depth.enum` med/utan `"auto"`).
- **`WP_SKILL_GUARDRAILS.md`:** Anger `45 tools` för fil-loopen (`rad 15`, bara `40` i `ALL_FILE_TOOLS`), utelämnar `3` SEO-verktyg (`rad 18`) + `seob-*` (`rad 46`) och utelämnar `wp_shop_intel_run` i drift-tabellen (`rad 16`).

### `RC-2` — `0/325` parameterbeskrivningar & kontextbudget-explosion (`AP-08`)
- **Zero field descriptions:** Samtliga **325** schemaparametrar över **80** parameterbärande verktyg i `TOOL_REGISTRY` (plus **19/19** i `RESEARCH_TOOL_SCHEMAS` och samtliga i `_FAST_READ_TOOL_SCHEMAS`) saknar JSON-schemafältet `"description"`. Modellen får gissa semantiken bakom `start_line` vs `offset`, `base_plan_id` vs `plan_id`, `goal`, `purpose` eller `focus_question`.
- **Ignorerad `focus_capabilities` i native tools:** `wp_turn.py:369-391` beräknar smala `focus_capabilities`, men `resolve_native_tools()` (`wp_turn.py:407-424`) ignorerar `focus_capabilities` helt och exporterar alla **81** verktyg (**34 498 B / ~8 625 tokens**). Dessutom söker `wp_turn.py:184` efter `read_only_only` i `render_wp_tool_guide`, som saknar den parametern — varpå muterande verktyg läcker in i read-only-guiden samtidigt som `_GUIDE_SEC_1` helt utelämnar alla 4 `wp_shop_intel_*`-verktyg!
- **Dubbelinjektion & ovillkorlig kontext:** `chat_agent.py:3976-3977` appendar `WEB_RESEARCH_TOOL_GUIDE` även i `chat_wp_file` där `WP_TOOL_GUIDE` redan har `_WEBRESEARCH_GUIDE_LINE`, och `chat_agent.py:3789-3808` injicerar ~1,9 KiB `SHOP_INTEL_CONTEXT` i *varje* icke-WP-tur.

### `RC-3` — Skuggverktyg & parallella loop-implementationer (`AP-04`, `AP-10`)
- **7 av 11 `_READ_LOOP_TOOLS`** (`list_products`, `show_product`, `list_pages`, `show_page`, `list_themes`, `list_plugins`, `show_site`) duplicerar `wp_*`-verktyg i `TOOL_REGISTRY` med svagare validering, utan RBAC och med annat returformat.
- **Toolchain B vs Toolchain D:** Webbsök/research har två skilda exekveringsloopar (`_run_non_wp_read_loop` i `chat_agent.py` vs `run_bounded_file_tool_loop` i `loops.py`) med olika budgetar, cache-nycklar, `taint`-kontexter och native-tool-regler (`chat_agent.py:2953` tappar `include_fast_reads=True` på varv 2+).
- **`fe-*` (8 st) vs `wr-*` (20 st):** Legacy-enfilsverktygen (inkl. permanent spärrade `wp_deploy_production` och `wp_rollback_file` samt vilseledande `wp_apply_staging`) ligger kvar i `FILE_TOOL_NAMES` ("core"), medan moderna `wr-*`-arbetsyteverktyg ligger i `EXTRA_FILE_TOOLS`.

### `RC-4` — Regex-fängelse & tidig deterministisk kortslutning (`AP-01`)
- `gather_tool_results()` (`chat_agent.py:1865-2285`) + `direct_catalog` (`L3642-3669`) och över 60 svenska regex-regler i `wp_intents.py`, `catalog.py`, `site_content.py`, `steer_router.py` och `review/page/intent.py` styr routing före LLM.
- Sammansatta frågor (*"lista teman och jämför..."*, *"lista produkter och föreslå SEO-titlar"*) kortsluts utan att nå LLM/WP-loop; `WP_OPS_INTENT_RE` missar `"tillägg"`, `plu-*`, `wp_plugin_*`, `wp_bridge_*` (vilket strippar Sektion 1 och 6 i guiden); `steer_router.py:345-357` fångar ny fristående uppgift under aktiv `page_review`.

### `RC-5` — Passiva `SKILL.md`-filer & 5-lagers instruktionssplit (`AP-05`, `AP-03`)
- **0 / 16 `skills/*/SKILL.md`** läses eller injiceras i Python-runtime (totalt 145 KiB). Endast statiska sökvägssträngar förekommer (`openclaw_commands.py:469,476`, `research/profiles.py:466`).
- Samtidigt sprids instruktionerna över 5 olika ställen (`SKILL.md`, `WP_SKILL_GUARDRAILS.md`, `config/prompts.yaml`, `guides.py`, `playbooks.py`), vilket skapat konkreta motsägelser kring tillåtna e-postdomäner, max query-längd (`200` vs `250`), `web_research_start`-användning och export-RBAC för `seol-*`.

### `RC-6` — Säkerhets-, RBAC-, `untrusted_output`- & taint-luckor (`AP-11`)
- **`P0` `wp_seo_audit` (`registry.py:277,369-370` vs `seo/service.py:1038`):** Märkt `parallel_safe=True` → exporteras i `read_only_only=True` och kan köras i `ThreadPoolExecutor` trots att `run_audit()` skriver `seoa-*` till `seo_studio.sqlite3`.
- **`P0` saknad `untrusted_output=True`:** `wp_plugin_overview` (`components.py:927`), `wp_workspace_static_checks` (`workspace.py:1506`) och `wp_workspace_run_checks` (`workspace.py:1583`) skickar råa kodutdrag/lint-svar i `"role": "system"` utan nonce-framing. Samma `role="system"`-problem gäller alla 11 `_READ_LOOP_TOOLS` i `_run_fast_read_loop` (`chat_agent.py:2666,2820`), medan `chat_general` och `chat_fast_tools` har `untrusted_data_isolation: false` i `config/model_profiles.yaml`.
- **`P0`/`P1` RBAC-inkonsekvens mellan ytor:** `tools/seo.py` och `/seo batch` nekar Jonatan (`WP_OPS_OPERATE`/`ADMIN`), medan `SeoStudioService`, CLI och `/seo`-dashboarden tillåter Jonatan (`MARKETING_SUGGEST`) även på prod; `wp_plugin_diagnostics` blockerar non-admin trots redakterat läge; `plugins_routes.py:297` blockerar `WP_OPS_OPERATE` på staging; `_READ_LOOP_TOOLS` saknar RBAC och `tool_marketing_snapshot` hårdkodar `actor="agent"`.
- **Cross-site- & taint-luckor:** `actions/support.py:71-76` (`resolve_shop_intel_context`) faller tillbaka till *alla* registrerade sajter + `"mock-shop"`; `wp_seo_link_package(mode="verify")` saknar `site_id`-koll; `research/engine.py:274-296` saknar taint-uppslag för `wp:`/`wp_site:`.

### `RC-7` — Mega-verktyg, tysta parametrar & bruten trunkering (`AP-02`, `AP-06`)
- **Mega-verktyg:** `wp_seo_audit` (10 scopes, 4 returstrukturer, tappar `market` i `gsc`/`deep_crawl`), `wp_seo_link_package` (4 lägen där `create` blockerar 3 läslägen från `parallel_safe` + `read_only_only`), `wp_seo_autopilot` (7 synkrona steg i 60s-loopen).
- **Tyst ignorerade parametrar:** `list_products.limit`, `list_posts.search`, `web_fetch_extract.focus_question` (`objective` saknas i `ResearchService.fetch_extract`), `wp_shop_intel_query.max_chars` (utan `purpose`), `wp_plan_plugin_autoupdate.preset` (när `changes` anges), samt 5–7 schema-fält per scope i `wp_seo_audit`.
- **Död komprimering & tyst trunkering:** `compact_older_file_messages` (`loop_state.py:142`) söker efter `"Untrusted file-tool data."` som aldrig emitteras, `_compact_oversized_payload` (`L189`) saknar `html_excerpt`, `hits`, `content`, `files`, `unified_diff`, och `_scrub_obj`/`_scrub_nested`/`wp_plugin_inventory`/`wp_shop_intel_query` trunkerar listor tyst utan `truncated: true`.

### `RC-8` — Kund-/marknadshårdkodning & monolitiska moduler (`AP-07`, `AP-10`)
- Nordisk bilmultimedia (`azom.se/.no/.dk`, `CarPlay`, `Volvo/BMW/VW`, `DAB+`, `SE/NO/DK`, `SEK`, `/butikk/`, `AZ-TEST-1042`, `Oslo/Stockholm`) ligger hårdkodad i `config/prompts.yaml`, `catalog.py`, `pages.py`, `types.py` (`PRODUCT_LINK_PATH_RE`), `research/{engine,evaluator,profiles,clarifier}.py`, `shop_intel/{collectors,analyzer}.py` och `seo/{planner,policy,research_bridge,vendors,models}.py`.
- Extrem filstorlek skapar hög ändringsrisk: `chat_agent.py` (4 444 rader), `handlers.py` (4 172 rader), `seo/service.py` (3 777 rader), `seo/technical.py` (2 373 rader), `seo_routes.py` (2 331 rader), `loops.py` (2 294 rader), `plugin_service.py` (2 262 rader).

---

## 3. Djupanalys per Tier (`Tier 1` → `Tier 4`)

### 3.1 Tier 1 — Kärnchatt, Routing, Clarifier, Model Router & 6 Core/Ops Skills

**Scope:** `Toolchain A`, `chat_agent.py` (4 444 LOC), `handlers.py` (4 172 LOC), `wp_turn.py` (1 826 LOC), `change_clarifier.py` (1 687 LOC), `catalog.py`, `site_content.py`, `wp_intents.py`, `steer_router.py`, `dialog_actions.py`, `openclaw_commands.py`, `progress_events.py`, `config/prompts.yaml`, `skills/ecom_ops/model_router/` (14 moduler) + 6 Core/Ops Skills (`ecom-ops`, `change-verification`, `azom-safe-ops`, `model-router-health`, `oauth-incident`, `openclaw-upgrade`).

- **Poäng (`Toolchain A` / `Tier 1`):** `P1=2`, `P2=2`, `P3=2`, `P4=3`, `P5=3`, `P6=3`, `P7=4`, `P8=2` · **Medel: `2.6 / 5`** · **Utfall: `CONDITIONAL GO` (`NO-GO` för verktygen & ny mall-instansiering)**.
- **Styrkor:**
  - `ProgressEvent` + `LiveStatusBoard` (`progress_events.py:83-725`) ger utmärkt UX med PII-/hemlighetsskrubbning (`L20-67`), batch-gruppering och ärlig `provenance`.
  - `_SafeTextStream` (`chat_agent.py:323-595`) skyddar användaren mot råa `<tool_call>`/`<clarify>`-taggar vid strömning.
  - `change_clarifier.py` + `skills/change-verification/SKILL.md` (`3.9/5`, `GO`) är väl integrerade med single-use `cl-*`-förslag och aldrig-bypass av HITL-knappar.
  - `model_router/` har stark circuit breaker (`model_router_health.json`), tokenskrubbning (`store.py`) och stöd för ChatGPT OAuth / xAI / OpenRouter.
- **Svagheter & failure modes i nya situationer (`file:line`):**
  1. **Regex-fängelse & `direct_catalog` (`F-01`, `P1`):** `gather_tool_results()` (`chat_agent.py:1865-2285`) + `direct_catalog` (`L3642-3669`) fångar breda frågor (*"lista teman och föreslå förbättringar"*) via 60+ svenska regex i `wp_intents.py`/`catalog.py`/`site_content.py` och returnerar en statisk lista utan att LLM får resonera.
  2. **Tyst ignorerade parametrar (`F-03`, `P1`):** `list_products.limit` (`wp_turn.py:257` vs `catalog.py:242-248`) och `list_posts.search` (`wp_turn.py:304` vs `site_content.py:227-229`) ignoreras helt; `market_from_text()` (`chat_agent.py:1158-1166`) matchar bara `azom.(se|no|dk|fi)`, så `domain="no"` eller `"nybutik.de"` faller tyst till fel marknad.
  3. **Död `_FAST_TOOL_MODEL = "grok-4.3"` (`F-04`, `P1`):** `chat_agent.py:936,4002,4048` skrivs över av `router.complete_profile()` (`router.py:530-555`), men läcker in i fallback-telemetrin om `last_res` saknas (`L4360,4411`).
  4. **Halvmigrerad native tool calling (`F-05`, `F-08`, `P1`):** `AZOM_NATIVE_TOOLS=0` default lämnar produktion på text-XML; med `AZOM_NATIVE_TOOLS=1` skickas alla **81** WP-verktyg (**34 874 tecken**) utan `focus_capabilities`-filtrering (`wp_turn.py:407-424`), samtidigt som `XaiGrokBuildRoute` (`xai_grok_build.py:333-340`) har `supports_tools=False` så `router.py:564` strippar `tools=None` tyst, och `openrouter.py:231`/`xai_api_key.py:180` klassar alla HTTP 400 som `unknown_model` (600s breaker).
  5. **Opålitlig data i `"role": "system"` & saknad RBAC (`F-06`, `F-07`, `P1`):** `_run_fast_read_loop` injicerar produkt-/siddata som `"role": "system"` (`chat_agent.py:2666,2820`), `chat_general` & `chat_fast_tools` har `untrusted_data_isolation: false` (`config/model_profiles.yaml:276,334`), `_READ_LOOP_TOOLS` saknar per-verktyg RBAC, och `tool_marketing_snapshot` hårdkodar `actor="agent"` (`chat_agent.py:1733`).
  6. **Monolit & slash-patchning (`F-09`, `P1`):** `handlers.py:1004-1013` sträng-patchar `/help`/`/commands` efter `dispatch_openclaw_command`; `/wp`, `/seo`, `/shop-intel` förbigår den centrala kommandotabellen; `openclaw-upgrade/SKILL.md` (`1.9/5`, `NO-GO`) hårdkodar `C:\Users\Django\clawd` och `openclaw@2026.11.6`.

### 3.2 Tier 2 — WP-loopar (`Toolchain C` + `D`), 54 WP-kärnverktyg, Guardrails & WP Skills

**Scope:** `run_bounded_wp_tool_loop`, `run_bounded_page_review_loop`, `run_bounded_file_tool_loop`, `registry.py`, `types.py`, `guides.py`, `loops.py` (2 294 LOC), `loop_state.py` (934 LOC), `validation.py`, `html_parse.py`, `drift.py` (7), `components.py` (12), `workspace.py` (25), `preview.py` (3), `catalog.py` (2), `pages.py` (3), `sandbox_edits.py` (2), `WP_SKILL_GUARDRAILS.md`, 5 WP `SKILL.md` och 12 kärn-playbooks.

- **Poäng (`Tier 2`):** `P1=2`, `P2=2`, `P3=2`, `P4=3`, `P5=2`, `P6=2`, `P7=4`, `P8=3` · **Medel: `2.5 / 5`** · **Utfall: `NO-GO` (`2 P0 / 9 P1 / 10 P2 / 4 P3`)**.
- **Styrkor:**
  - `TOOL_REGISTRY` (`registry.py:23-380`) driver labels, `outcome`-formaterare, `TOOL_CAPABILITIES` och `export_openai_tools` från en deklaration.
  - `run_bounded_page_review_loop` (`review/page/loop.py`) separerar strikt `database`, `source_file` och `rendered_dom` med ärlig `not_run`/`unavailable`-rapportering (`formatters.py:164-217`).
  - `validation.py` (`utf8_window`, `payload_digest`, `valid_plan` med `_scope_digest`), `scrub.py`, `sandbox_edits.py` (noll-PII) och `loop_controller.py` ger hög säkerhetsmognad i arbetsytor.
- **Svagheter & failure modes i nya situationer (`file:line`):**
  1. **`P0` `parallel_safe=True` på SQLite-skrivande `wp_seo_audit` (`registry.py:277,369-370` vs `seo/service.py:1038`):** `export_openai_tools(read_only_only=True)` filtrerar på `spec.parallel_safe`, vilket släpper igenom `wp_seo_audit` i `read_only_only`-varv och parallella batchar trots att den skriver `seoa-*` till `seo_studio.sqlite3`.
  2. **`P0` saknad `untrusted_output=True` (`components.py:927,1050`, `workspace.py:1506,1583`, `loops.py:449,505`):** `wp_plugin_overview`, `wp_workspace_static_checks` och `wp_workspace_run_checks` returnerar kodutdrag/callbacks i `"role": "system"` utan nonce-framing.
  3. **`P1` 3-vägsdrift i driftloopen (`guides.py:21-41`, `registry.py:292`, `loops.py:87-104,992`, `wp_turn.py:404-408`):** 7 driftverktyg tillåts i `loops.py` och listas i `WP_DRIFT_TOOL_GUIDE` men saknas i `WP_TOOL_NAMES` (brister vid `AZOM_NATIVE_TOOLS=1`); 2 filverktyg nämns i driftguiden men nekas i driftloopen; `wp_read_theme_plugin_file` exporteras i `WP_TOOL_NAMES` men saknas i driftguiden och nekas av `loops.py:992`.
  4. **`P1` trasig `focus_capabilities` & `read_only_only` (`guides.py:134-182`, `wp_turn.py:184-187,407`):** `resolve_native_tools` ignorerar `focus_capabilities` helt (81 scheman); `render_wp_tool_guide` saknar `read_only_only` och dumpar muterande verktyg + alla 22 playbook-namn i read-only-läge, men missar 11 av 28 `drift_analysis`-verktyg och alla 4 `wp_shop_intel_*`.
  5. **`P1` död komprimering & budgetergonomi (`loop_state.py:142,189-254`, `loops.py:1151-1163,1656-1703`):** `compact_older_file_messages` söker efter `"Untrusted file-tool data."` (finns ej; `loops.py:442` skriver `"Untrusted source-file data..."`); `_compact_oversized_payload` saknar `html_excerpt`, `hits`, `content`, `files`, `unified_diff` → `wp_read_theme_plugin_file` i driftloopen (4 KiB cap) faller till `ToolResultTooLarge`; `reads >= 10` avbryter loopen direkt i stället för att returnera `ReadBudgetExceeded` så modellen hinner patcha; `require_action=True` hoppar över slutsyntes vid budgetstopp.
  6. **`P1` `fe-*` vs `wr-*` proliferation (`workspace.py:325-531`):** 8 legacy `fe-*`-verktyg (inkl. spärrade `wp_deploy_production`, `wp_rollback_file`, `wp_apply_staging`) ligger i `FILE_TOOL_NAMES` ("core") medan moderna `wr-*`-verktyg ligger i `EXTRA_FILE_TOOLS`; `agent_tools.py:455` refererar spökverktyget `wp_list_theme_plugin_files`.
  7. **`P2` ny WooCommerce-butik (`types.py:84-87`, `catalog.py:81-91,274-311,704,893`, `pages.py:518,685-705`, `html_parse.py:180,345`):** `PRODUCT_LINK_PATH_RE` missar `/shop/`, `/p/`, `/artikel/`; `infer_site_currency` sätter `.com`/`.de`/`.fi` till `"SEK"`; `wp_build_sample_data` hårdkodar `AZ-TEST-1042`, Oslo/Stockholm och `1000.0` fri frakt; `extract_html_by_selector` kastar bort föräldrakombinatorer.
  8. **`P1` passiva WP `SKILL.md` + drift:** 0/5 laddas i runtime; motsägelser om tillåtna e-postdomäner (`wordpress-page-builder/SKILL.md:40` vs `WP_SKILL_GUARDRAILS.md:36`), `web_research_start` (`playbooks.py:315` vs `SKILL.md`), trigger för namngivna sidor och gamla modulsökvägar (`WP_SKILL_GUARDRAILS.md:9`).

### 3.3 Tier 3 — Web Search, Deep Research (`Toolchain B` vs `D`) & Webshop Intelligence (`shop_intel`)

**Scope:** `_run_non_wp_read_loop`, `wp_ops/tools/research.py` (6), `research/` (13 moduler inkl. `tools.py` 5 verktyg), `integrations/search/` + `_http_guard.py`, `wp_ops/tools/shop_intel.py` (4), `shop_intel/` (8 moduler), 5 `SHOP_INTEL_CONTEXT`-konsumenter (`wp_turn.py`, `chat_agent.py`, `cases/drafting.py`, `actions/support.py`, `actions/product_desc.py`), 3 `SKILL.md` (`web-research`, `research-profiles`, `webshop-intelligence`) och 2 playbooks (`shop_intel_learning`, `shop_intel_security_drift`).

- **Poäng (`Tier 3`):** `P1=2`, `P2=2`, `P3=3`, `P4=3`, `P5=4`, `P6=2`, `P7=4`, `P8=3` · **Medel: `2.9 / 5`** · **Utfall: `NO-GO` (`1 P0 / 7 P1 / 8 P2 / 3 P3`)**.
- **Styrkor:**
  - `integrations/_http_guard.py` + `fetcher.py` håller referensnivå (`P5`): enkel DNS-uppslagning, blockering av privata/CGNAT/NAT64/Teredo/metadata-IP, TCP-pinning, TLS SNI, manuell hopp-för-hopp-redirect och avstängd proxy.
  - `OutboundQueryFirewall` (`firewall.py`) + `PROTECTED_OVERLAY_KEYS` + `$100` OpenRouter-isolering (`cost_usd=0.0`) ger fail-closed-ekonomi och säkerhet.
  - `SearchRouter.search_multi` (RRF-fusion + citatverifiering i `evaluator.py`) och noll-PII `ShopIntelStore` (`latest.json`/`latest.md`).
- **Svagheter & failure modes i nya situationer (`file:line`):**
  1. **`P0` `wp_shop_intel_run` drift/file-split & utelämning ur `_GUIDE_SEC_1` (`shop_intel.py:185`, `loops.py:99`, `guides.py:34,47-53`):** `in_wp_schemas=False` men tillåten i `_DRIFT_EXTRA_TOOLS` och listad i `WP_DRIFT_TOOL_GUIDE` (skuggverktyg vid `AZOM_NATIVE_TOOLS=1`); alla 4 `wp_shop_intel_*` saknas helt i `_GUIDE_SEC_1` när `focus_capabilities=["shop_intel"]` väljs.
  2. **`P1` tyst ignorerad `web_fetch_extract.focus_question` (`research/tools.py:406-416` vs `research/__init__.py:396-405`):** `tools.py` letar efter `objective` på `ResearchService.fetch_extract`, men metoden saknar parametern → skickas aldrig till Parallel/Exa. Samma mönster i `wp_shop_intel_query`: `max_chars` ignoreras utan `purpose`, och `facts[:25]` trunkeras tyst (`shop_intel.py:345-432`).
  3. **`P1` cross-site-läcka i `resolve_shop_intel_context` (`actions/support.py:71-76`):** Om en sajt saknar snapshot testar fallbacken *alla* registrerade sajter + `"mock-shop"` — riskerar att injicera fel butiks retur-/fraktvillkor i kundutkast eller produkttext!
  4. **`P1` paritetsbrott Toolchain B vs D (`chat_agent.py:2902-3260`, `research/tools.py:90-95`, `wp_ops/tools/research.py:225,298`):** Schema-drift (`"auto"` vs `"deep_general"`), `chat_agent.py:2953` tappar `include_fast_reads=True` på varv 2+ (krymper native tools från 16 till 5), Toolchain B blandar `_READ_LOOP_TOOLS` i `max_web_calls=3` och saknar intraturn `web_cache`, samt saknar `site_bound_secrets`/kund-PII i `QueryTaintContext` (`chat_agent.py:4252-4260`, `engine.py:274-296`).
  5. **`P1` ovillkorlig `SHOP_INTEL_CONTEXT` + saknad TTL (`chat_agent.py:3789-3808`, `context_builder.py:182-228`):** Injicerar ~1,9 KiB i varje icke-WP-tur; saknar ålders-/TTL-varning på `observed_at`; `prompts.yaml` `draft`/`product_desc` saknar untrusted-notis; `cases/drafting.py:291-312` injicerar bara när `framed_brief is not None`.
  6. **`P1` Azom/nordisk hårdkodning & döda `SKILL.md`:** `engine.py` hårdkodar `site="azom"`, `prompts.yaml:130-156` + `profiles.py` + `evaluator.py` + `clarifier.py` + `shop_intel/{collectors,analyzer}.py` hårdkodar CarPlay/Volvo/BMW/SE-NO-DK; alla 3 Tier 3 `SKILL.md` saknas i runtime och i `test_wp_skill_drift.py:41-51`.

### 3.4 Tier 4 — SEO Studio, Plugin Lifecycle, Bridge & Paritet mellan ytor

**Scope:** `seo.py` (8), `plugins.py` (6), `bridge.py` (3), `skills/ecom_ops/seo/*`, `plugin_service.py`, `plugin_policy.py`, `bot/{seo_handlers,wp_handlers}.py`, `cli.py`, `infrastructure/dashboard/{seo_routes.py,wp/plugins_routes.py,wp/changes_routes.py}`, `actions/*.py`, 2 `SKILL.md` (`wordpress-seo`, `wordpress-plugin-ops`) och 8 playbooks.

- **Poäng (`Tier 4`):** `P1=2`, `P2=2`, `P3=2`, `P4=2`, `P5=3`, `P6=3`, `P7=3`, `P8=3` · **Medel: `2.5 / 5`** · **Utfall: `NO-GO` (flera `P0`-buggar)**.
- **Styrkor:**
  - Hög tjänsteåteranvändning (`P8`): chattverktyg, bot, CLI och dashboard delegerar till `SeoStudioService`, `PluginOpsService`, `WpOpsService` och `build_seo_plugin_drift_digest` (0 duplicerad SEO-/plugin-kod i `actions/*.py`).
  - `plugins.py` och `bridge.py` är väl avgränsade primitiver med starkt `azom-ops-bridge`-skydd, kanariebatchar och Change Vault-rollback (`plu-*`, `pau-*`, `plr-*`, `seom-*`, `seob-*`).
- **Svagheter & failure modes i nya situationer (`file:line`):**
  1. **`P0` kraschande `AUTOUPDATE_PRESETS`-drift (`plugin_policy.py:32-34` vs `tools/plugins.py:575`, `cli.py:635`, `plugins_routes.py:367`):** Alla 3 ytor exponerar `{"disable_all", "non_critical_only", "security_only", "custom"}`, men `plugin_policy.py` tillåter bara `{"all_off", "non_critical_only", "allowlist_only"}` → 3 av 4 presets kraschar i `plugin_service.py:1210` (`InvalidPlanArguments`)!
  2. **`P0` driftloop split-brain (`guides.py:31-33`, `loops.py:87-96`, `registry.py:292`, `wp_turn.py:404-408`):** Alla 6 `_BRIDGE_READ_TOOLS` (`wp_bridge_health`, `wp_list_translations`, `wp_change_history`, `wp_plugin_inventory`, `wp_mu_plugins_and_dropins`, `wp_seo_audit`) saknar `in_wp_schemas=True` trots att de listas i `WP_DRIFT_TOOL_GUIDE` och tillåts av `loops.py`.
  3. **`P0` RBAC-glapp för `seom-*`/`seob-*` & plugin-diagnostik (`tools/seo.py:499-508,613-622,1360-1367` vs `seo/policy.py:239-249`, `seo_routes.py:113-118,1581`, `tools/plugins.py:388` vs `plugin_service.py:509`, `plugins_routes.py:297`):** Chattverktyg och `/seo batch` nekar Jonatan (`WP_OPS_OPERATE`/`ADMIN`), medan tjänsten, CLI och dashboard `/seo` tillåter Jonatan (`MARKETING_SUGGEST`) även i prod; `wp_plugin_diagnostics` blockerar non-admin trots redakterat `WP_OPS_READ`-läge; `/wp/<site>/plugins` blockerar `WP_OPS_OPERATE` på staging.
  4. **`P1` mega-verktygen i `seo.py`:** `wp_seo_audit` (10 scopes) kringgår `run_audit()` för `gsc`/`parity`/`deep_crawl`, tappar `market` i `gsc` (`seo.py:299`) och `deep_crawl` (`L361`) men ekar callerns `market`; `wp_seo_link_package` (4 lägen) blockerar 3 läslägen i `read_only_only`-varv och saknar `site_id`-koll i `verify` (`seo.py:1127`); `wp_seo_autopilot` kedjar 7 synkrona steg inom 60s.
  5. **`P1` opaka fel & tyst trunkering:** `seo.py` fångar `except Exception:` på 14 ställen till naket `Seo*Failed` utan `hint`; `_scrub_obj` (`seo.py:117-134`) och `_scrub_nested` (`plugins.py:127-147`) trunkerar tyst (`[:25]`/`[:40]`) och strippar `"path"`; `wp_plugin_inventory` klipper `[:120]`/`[:50]`/`[:30]` tyst.
  6. **`P1` Azom/CarPlay/SE-NO-DK-hårdkodning & monoliter:** `VALID_MARKETS = {"no", "se", "dk"}`, `azom.no/se/dk`, CarPlay/Volvo/BMW och SEK-golv hårdkodas i `seo/*`; `seo/service.py` (3 777 LOC), `seo/technical.py` (2 373 LOC), `seo_routes.py` (2 331 LOC) och `plugin_service.py` (2 262 LOC) duplicerar enum-konstanter.
  7. **`P2` `SKILL.md` / `WP_SKILL_GUARDRAILS.md`-drift & intent-lucka:** `wordpress-seo/SKILL.md:92` påstår endast Oscar kan exportera `seol-*` (vs `_can_read` i `seo_routes.py:2296`); `WP_OPS_INTENT_RE` saknar `"tillägg"` / `wp_plugin_*` / `wp_bridge_*`; `wp_change_history` saknar `batch_id`-filter som finns i `cli.py:1722`.

---

## 4. Fullständig täckningsmatris (100 % täckning)

### 4.1 Alla 4 Toolchains

| ID | Toolchain | Loop / Orkestrator | Verktygsomfång | `P1–P8` (Medel) | Nyckelbrist | Disposition |
|---|---|---|---|---:|---|---|
| **TC-A** | **Toolchain A:** Core E-com & Fast-Read | `chat_agent.py:_run_fast_read_loop`, `gather_tool_results`, `wp_turn.py`, `change_clarifier.py`, `model_router/` | 11 `_READ_LOOP_TOOLS` + 6 chattfunktioner + `direct_catalog` | **2.6** | Regex-fängelse (`60+`), `role="system"` utan nonce, saknad RBAC, 7 skuggverktyg | **Förbättra** (ta bort `direct_catalog`-kortslutning, inför RBAC + `role="user"`, konsolidera skuggverktyg) |
| **TC-B** | **Toolchain B:** Non-WP Web Research & Read | `chat_agent.py:_run_non_wp_read_loop`, `research/tools.py`, `wp_turn.py` | 5 `RESEARCH_TOOL_NAMES` + 11 `_READ_LOOP_TOOLS` | **2.8** | Tappar `include_fast_reads` på varv 2+, schema-drift mot `TOOL_REGISTRY`, delad 3-anropsbudget | **Slå ihop / Synka** med Toolchain D-kontrakt & dela web-cache |
| **TC-C** | **Toolchain C:** WP Drift & Page Review | `loops.py:run_bounded_wp_tool_loop` + `review/page/loop.py:run_bounded_page_review_loop` | 11 `WP_TOOL_NAMES` (+7 dolda i loop) + 4 `wp_page_review_*` | **2.8** | 3-vägsdrift (`11` vs `18` vs `19`), `P0` `wp_seo_audit` `parallel_safe=True`; `page_review_loop` stark | **Förbättra** (`page_review_loop` **Behåll**; synka drift-whitelist med `in_wp_schemas`) |
| **TC-D** | **Toolchain D:** WP File / Workspace Mega-Loop | `loops.py:run_bounded_file_tool_loop`, `loop_state.py`, `guides.py`, `wp_turn.py` | 74 `ALL_FILE_TOOLS` (81 exporterade i native mode) | **2.5** | 81-verktygs kontextexplosion (~8.6k tok), ignorerad `focus_capabilities`, död komprimering, `untrusted_output`-luckor | **Förbättra** (filtrera native tools på `focus_capabilities`, rensa döda `fe-*`, laga komprimering) |

### 4.2 Alla 11 `_READ_LOOP_TOOLS` + 6 chattfunktioner (`17` verktyg/funktioner)

| # | Namn | Källa | `P1–P8` (Snitt) | Nyckelbrist / Skuggmotsvarighet | Disposition |
|---:|---|---|---:|---|---|
| 1 | `lookup_order` | `chat_agent.py:1138-1155`, `wp_turn.py:221` | **3.4** | Saknar RBAC; `domain` bunden till `azom.*`; `role="system"` i loop | **Förbättra** (RBAC + `role="user"` + nonce + generisk `domain`) |
| 2 | `list_recent_orders` | `chat_agent.py:1494-1553`, `wp_turn.py:235` | **3.1** | Tyst stopp vid 500; svensk hårdkodad följdfråga; saknar RBAC | **Förbättra** |
| 3 | `list_products` | `catalog.py:242-248`, `wp_turn.py:249` | **2.4** | `limit` ignoreras tyst; tyst klippning vid 20; skuggar `wp_list_products` | **Slå ihop/Förenkla** (eller avveckla till förmån för `wp_list_products`-adapter) |
| 4 | `show_product` | `catalog.py:249-253`, `wp_turn.py:263` | **2.6** | Osaniterad text i `role="system"`; saknar RBAC; skuggar `wp_get_product` | **Slå ihop/Förenkla** |
| 5 | `list_pages` | `catalog.py:254-256`, `wp_turn.py:277` | **2.5** | Tyst klippning 10/20 rader; saknar `WP_OPS_READ`; skuggar `wp_list_pages` | **Slå ihop/Förenkla** |
| 6 | `show_page` | `catalog.py:257-263`, `wp_turn.py:287` | **2.6** | `search`/`title` saknas i schema; `role="system"`; skuggar `wp_get_page` | **Slå ihop/Förenkla** |
| 7 | `list_posts` | `site_content.py:227-229`, `wp_turn.py:298` | **2.6** | `search` i schema ignoreras helt; tyst klippning vid 20; saknar RBAC | **Förbättra** (implementera `search`, lägg till `truncated`) |
| 8 | `show_post` | `site_content.py:230-234`, `wp_turn.py:308` | **2.9** | Osaniterat inlägg i `role="system"`; saknar `WP_OPS_READ` | **Förbättra** |
| 9 | `show_site` | `site_content.py:235-236`, `wp_turn.py:319` | **3.1** | Saknar `WP_OPS_READ`; skuggar `wp_site_status`/`wp_list_sites` | **Slå ihop/Förenkla** |
| 10 | `list_themes` | `site_content.py:237-238`, `wp_turn.py:329` | **2.5** | Tyst klippning vid 40; saknar `WP_OPS_READ`; skuggar `wp_theme_overview` | **Avveckla/Dölj** (peka mot `wp_list_components`/`wp_theme_overview`) |
| 11 | `list_plugins` | `site_content.py:239-240`, `wp_turn.py:339` | **2.6** | Saknar paginering och `WP_OPS_READ`; skuggar `wp_plugin_inventory` | **Avveckla/Dölj** (peka mot `wp_plugin_inventory`) |
| 12 | `tool_list_cases` | `chat_agent.py:1623-1653` | **3.3** | Saknar `actor`/RBAC och marknadsfilter; fast `limit=8` | **Förbättra** |
| 13 | `tool_show_case` | `chat_agent.py:1656-1673` | **3.6** | Återanvänder `_format_case_show`, men saknar `actor`/RBAC | **Förbättra** |
| 14 | `tool_ops_snapshot` | `chat_agent.py:1694-1725` | **2.9** | Duplicerar `cmd_status`/`cmd_brief`; visar bara OpenRouter-budget | **Slå ihop/Förenkla** (dela tjänst med `openclaw_commands.py`) |
| 15 | `tool_marketing_snapshot` | `chat_agent.py:1728-1750` | **2.9** | Hårdkodar `actor="agent"` (`L1733`); råa `None`-värden | **Förbättra** (propagera verklig `actor` + RBAC) |
| 16 | `tool_capabilities` | `chat_agent.py:1753-1777` | **3.1** | Duplicerar `cmd_tools`; missar `/search`, `/research`, `/shop-intel` i lista | **Slå ihop/Förenkla** (generera från central registry) |
| 17 | `gather_tool_results` | `chat_agent.py:1865-2285` | **2.5** | Regex-vattenfall (`AP-01`); förslag skapas före RBAC; tyst max 3 resultat | **Avveckla/Dölj** (behåll endast strikt envägs-fast-path, flytta läsning till tool-loop) |

### 4.3 Alla 81 `TOOL_REGISTRY`-verktyg

*Förkortningar: Grupp `D`=drift, `F`=file, `W`=workspace. Samtliga 80 parameterbärande verktyg har `0` parameter-`description` (drar ned `P2`).*

#### 4.3.1 Tier 2 — `drift.py` (7 verktyg)

| # | Verktyg | `P1–P8` (Snitt) | Nyckelbrist / Evidens | Disposition |
|---:|---|---:|---|---|
| 1 | `wp_list_sites` | **3.9** | Ren listning, 0 params; saknar tydlig miljöindikator i vissa lägen (`drift.py`) | **Behåll** |
| 2 | `wp_site_status` | **3.6** | 0 param-desc; ok `parallel_safe=True` | **Förbättra** (lägg till param-desc) |
| 3 | `wp_backup_status` | **3.6** | 0 param-desc; mock-manifest (`offsite=False`) kräver tydlig ärlighet i guide | **Förbättra** |
| 4 | `wp_security_findings` | **3.6** | 0 param-desc; ok `parallel_safe=True` | **Förbättra** |
| 5 | `wp_prepare_update_plan` | **3.4** | 0 param-desc; korrekt `parallel_safe=False`; saknas i `PLAYBOOKS` | **Förbättra** |
| 6 | `wp_prepare_restore_plan` | **3.3** | 0 param-desc; permanent preview-only (`RestoreNotInMvp`); saknas i `PLAYBOOKS` | **Förbättra** (överväg dölja om restore ej används) |
| 7 | `wp_list_open_operations` | **3.6** | 0 param-desc; ok `parallel_safe=True` | **Förbättra** |

#### 4.3.2 Tier 2 — `components.py` (12 verktyg)

| # | Verktyg | `P1–P8` (Snitt) | Nyckelbrist / Evidens | Disposition |
|---:|---|---:|---|---|
| 8 | `wp_read_theme_plugin_file` | **2.5** | `in_wp_schemas=True` & `in_core_file_tools=True` men `in_file_schemas=False`; saknas i `WP_DRIFT_TOOL_GUIDE` & blockeras i `loops.py:992`; slår i 4 KiB-tak utan `_compact_oversized_payload`-stöd | **Förbättra** (flytta bort från drift eller tillåt + stöd `content` i compactor) |
| 9 | `wp_component_context` | **3.3** | 0 param-desc; tappas vid `focus_capabilities=["drift_analysis"]` (`guides.py:136`) | **Förbättra** |
| 10 | `wp_list_components` | **3.5** | 0 param-desc; tappas vid `focus_capabilities=["drift_analysis"]` | **Förbättra** |
| 11 | `wp_theme_overview` | **3.5** | 0 param-desc; stora output saknar komprimering i `compact_older_file_messages` | **Förbättra** |
| 12 | `wp_plugin_overview` | **2.4** | **`P0`: saknar `untrusted_output=True`** (`components.py:927,1050`); läser upp till 10 filer med `read_budget=False` | **Förbättra** (sätt `untrusted_output=True` + `read_budget=True` omg.) |
| 13 | `wp_list_component_tree` | **3.0** | Missas av `_is_empty_or_failed_result` (`loops.py:210`) trots specialgren i `_strategy_shift_hint` | **Förbättra** |
| 14 | `wp_search_component` | **3.1** | `hits` saknas i `_compact_oversized_payload`; `plan_kind=None` trots `plan_id` (`components.py:1169`) | **Förbättra** |
| 15 | `wp_code_index` | **3.1** | Missas av `_is_empty_or_failed_result`; `plan_kind=None` trots `plan_id` (`components.py:1265`) | **Förbättra** |
| 16 | `wp_template_hierarchy` | **3.6** | 0 param-desc; tappas vid `focus_capabilities=["drift_analysis"]` | **Förbättra** |
| 17 | `wc_template_overrides_audit` | **3.5** | 0 param-desc; inkonsekvent `wc_`-prefix vs `wp_*`; tappas vid `drift_analysis` | **Förbättra** |
| 18 | `wp_component_intel` | **3.1** | `untrusted_output=True` hot-patchad i `registry.py:229-233` i stället för i dekoratorn (`components.py:1640`) | **Förbättra** |
| 19 | `wp_playbook` | **3.5** | 683 B schema med hårdkodad 22-objekts enum; laddar inte `SKILL.md`, bara `playbooks.py` | **Behåll / Förbättra** (kan utökas till att även hämta skill-sektioner) |

#### 4.3.3 Tier 2 — `workspace.py` (25 verktyg: 8 `fe-*` + 17 `wr-*`)

| # | Verktyg | `P1–P8` (Snitt) | Nyckelbrist / Evidens | Disposition |
|---:|---|---:|---|---|
| 20 | `wp_propose_file_diff` | **2.8** | Legacy `fe-*` i `FILE_TOOL_NAMES`; överlappar `wr-*`; 0 param-desc | **Slå ihop/Förenkla** (migrera till `wr-*` på sikt) |
| 21 | `wp_propose_new_file` | **2.8** | Legacy `fe-*` i `FILE_TOOL_NAMES`; överlappar `wr-*`; 0 param-desc | **Slå ihop/Förenkla** |
| 22 | `wp_validate_plan` | **2.9** | Legacy `fe-*`; saknar motsvarighet i modern `wr-*`-flöde | **Förbättra / Avveckla** med `fe-*` |
| 23 | `wp_apply_staging` | **2.0** | **Vilseledande namn:** exekverar inget (`executed=False`), kallas `wp_apply_staging(wpfile:stage:fe-...)` i `guides.py:83` trots param `plan_id` | **Avveckla/Dölj** (ur LLM-defaultscheman; ersätt med tydligt preview/button) |
| 24 | `wp_request_production` | **1.9** | Döda/admin-only `fe-*`-steg i `FILE_TOOL_NAMES` | **Avveckla/Dölj** (ur LLM-scheman) |
| 25 | `wp_deploy_production` | **1.6** | Permanent spärrat (`(spärrad)` / `BackupNotVerified`) men tar schema-tokens i varje `chat_wp_file`-tur | **Avveckla/Dölj** (ta bort ur `FILE_TOOL_SCHEMAS` & `WP_TOOL_GUIDE`) |
| 26 | `wp_verify_change` | **1.9** | Legacy `fe-*` som inte används i modern `wr-*`/Change Vault-kedja | **Avveckla/Dölj** (ur LLM-scheman) |
| 27 | `wp_rollback_file` | **1.6** | Permanent spärrat (`(spärrad)`) men skickas ändå i `FILE_TOOL_SCHEMAS` & `WP_TOOL_GUIDE` | **Avveckla/Dölj** (ta bort ur `FILE_TOOL_SCHEMAS` & `WP_TOOL_GUIDE`) |
| 28 | `wp_open_review_workspace` | **3.3** | `base_plan_id` överlappar `wp_workspace_fork`; läcker in i read-only-guiden (`guides.py`) | **Förbättra** (ta bort `base_plan_id`-överlapp) |
| 29 | `wp_list_workspaces` | **3.8** | Rent läsverktyg; 0 param-desc | **Behåll** |
| 30 | `wp_workspace_fork` | **3.6** | 0 param-desc; tydlig variant-grening | **Behåll / Förbättra** |
| 31 | `wp_workspace_list_files` | **3.4** | `files` saknas i `_compact_oversized_payload` (`loop_state.py:189`) | **Förbättra** |
| 32 | `wp_workspace_read_file` | **3.3** | `content` saknas i `_compact_oversized_payload`; 0 param-desc | **Förbättra** |
| 33 | `wp_workspace_diff` | **3.3** | `unified_diff` saknas i `_compact_oversized_payload` | **Förbättra** |
| 34 | `wp_workspace_patch_file` | **3.1** | Strikt delmängd av `wp_workspace_apply_changes`; skapar verktygsproliferation | **Slå ihop/Förenkla** (behåll alias eller konsolidera till `apply_changes`) |
| 35 | `wp_workspace_create_file` | **3.0** | Strikt delmängd av `wp_workspace_apply_changes` | **Slå ihop/Förenkla** (konsolidera in i `apply_changes`) |
| 36 | `wp_workspace_apply_changes` | **3.8** | 842 B schema; bra atomisk multi-op (`edit`/`create`/`delete`/`revert`), 0 param-desc | **Behåll / Förbättra** (lägg till param-desc; gör till primärt edit-verktyg) |
| 37 | `wp_workspace_bulk_replace` | **3.5** | Bra `dry_run`-stöd; 0 param-desc | **Behåll / Förbättra** |
| 38 | `wp_workspace_scaffold` | **3.8** | Tydliga 7 mallar (`child_theme_basics`, `mu_plugin_*` m.fl.); 0 param-desc | **Behåll / Förbättra** |
| 39 | `wp_workspace_theme_json` | **3.8** | Bra strukturerad JSON-pointer-design; 0 param-desc | **Behåll / Förbättra** |
| 40 | `wp_workspace_copy_from_parent` | **3.4** | `read_budget=False` trots filkopiering (`workspace.py:1355`) | **Förbättra** (sätt `read_budget=True` eller dokumentera undantag) |
| 41 | `wp_workspace_copy_woo_template` | **3.5** | Har `read_budget=True` (inkonsistent mot `copy_from_parent`); 0 param-desc | **Förbättra** |
| 42 | `wp_workspace_status` | **3.8** | Rent statusverktyg; 0 param-desc | **Behåll** |
| 43 | `wp_workspace_static_checks` | **2.6** | **`P0`: saknar `untrusted_output=True`** (`workspace.py:1506,1556`) trots råa kodutdrag | **Förbättra** (sätt `untrusted_output=True` omg.) |
| 44 | `wp_workspace_run_checks` | **2.6** | **`P0`: saknar `untrusted_output=True`** (`workspace.py:1583,1621`); överlappar delvis `static_checks` | **Förbättra** (sätt `untrusted_output=True` omg.) |

#### 4.3.4 Tier 2 — `preview.py` (3), `catalog.py` (2), `pages.py` (3), `sandbox_edits.py` (2)

| # | Verktyg | `P1–P8` (Snitt) | Nyckelbrist / Evidens | Disposition |
|---:|---|---:|---|---|
| 45 | `wp_fetch_page_html` | **3.1** | `html_excerpt` saknas i `_compact_oversized_payload`; nämns i `WP_DRIFT_TOOL_GUIDE:37` trots förbjuden i driftloop; föräldrakombinatorer ignoreras i `html_parse.py:180` | **Förbättra** |
| 46 | `wp_inspect_element` | **3.4** | `plan_kind=None` trots `plan_id` (`preview.py:160`); föräldrakombinatorer tappas i `html_parse.py:180` | **Förbättra** |
| 47 | `wp_preview_page` | **3.5** | `plan_kind=None` trots `plan_id`; nämns i `WP_DRIFT_TOOL_GUIDE:37` | **Behåll / Förbättra** |
| 48 | `wp_list_products` | **2.8** | `_GENERIC_PRODUCT_SEARCH_TOKENS` hårdkodar `"azom"`/`"carplay"`/`"dab+"`; skuggas av `list_products` | **Förbättra** (flytta tokens/URL till per-site-konfig) |
| 49 | `wp_get_product` | **2.8** | `PRODUCT_LINK_PATH_RE` & fallback `["/produkt/", "/product/"]` hårdkodade (`catalog.py:893`); missar Woo Block Themes (`html_parse.py:345`) | **Förbättra** |
| 50 | `wp_list_pages` | **3.1** | Filtrerar med snäv `PRODUCT_LINK_PATH_RE` (`pages.py:220`); skuggas av `list_pages` | **Förbättra** |
| 51 | `wp_get_page` | **3.4** | Bra; 0 param-desc; skuggas av `show_page` | **Förbättra** |
| 52 | `wp_build_sample_data` | **2.6** | Hårdkodar `AZ-TEST-1042`, Oslo/Stockholm, `1000.0` fri frakt, `kundebestilling`, `SEK`-default (`pages.py:518,676-705`); ~17 interna anrop på 1 budgetsteg | **Förbättra** (parameterisera per `Site`/valuta) |
| 53 | `wp_workspace_product_edit` | **3.3** | 889 B schema (13 params, 0 param-desc); icke-WP-kund kan ej använda om ej Woo | **Behåll / Förbättra** |
| 54 | `wp_workspace_page_draft` | **3.6** | Stark noll-PII/XSS-sanitering; 11 params utan `description` | **Behåll / Förbättra** |

#### 4.3.5 Tier 3 — `research.py` (6) & `shop_intel.py` (4)

| # | Verktyg | `P1–P8` (Snitt) | Nyckelbrist / Evidens | Disposition |
|---:|---|---:|---|---|
| 55 | `web_search` | **3.4** | Schema-drift mot `research/tools.py` (`profile.default` `"deep_general"` vs `"auto"`); 0 param-desc | **Förbättra** (synka schema + param-desc) |
| 56 | `web_fetch_extract` | **2.6** | **Tyst ignorerad `focus_question`** (`objective` saknas i `ResearchService.fetch_extract`, `research/__init__.py:396-405`); schema-drift | **Förbättra** (koppla `objective` till Parallel/Exa) |
| 57 | `web_research_start` | **3.0** | `depth.enum` saknar `"auto"` (`research.py:298`); mock-jobb stannar `queued`; saknar `on_job_complete` utanför daemon-poller | **Förbättra** |
| 58 | `web_research_status` | **3.6** | Skrivs ihop som `/status/` i `WP_TOOL_GUIDE:107`; 0 param-desc | **Behåll / Förbättra** |
| 59 | `web_research_get` | **3.6** | Skrivs ihop som `/get` i `WP_TOOL_GUIDE:107`; bra sektionering & nonce-framing | **Behåll / Förbättra** |
| 60 | `wp_workspace_attach_research` | **3.8** | Välavgränsad brygga mellan `res-*` och `wr-*`; 0 param-desc | **Behåll / Förbättra** |
| 61 | `wp_shop_intel_run` | **2.1** | **`P0`: drift/file-split** (`in_wp_schemas=False` men i `_DRIFT_EXTRA_TOOLS` & `WP_DRIFT_TOOL_GUIDE`); saknas i `_GUIDE_SEC_1`; tyst listklippning | **Förbättra** (bestäm loop + lägg till i `_GUIDE_SEC_1`) |
| 62 | `wp_shop_intel_status` | **3.1** | Saknas helt i `_GUIDE_SEC_1` trots `focus_capabilities=["shop_intel"]`; 0 param-desc | **Förbättra** |
| 63 | `wp_shop_intel_query` | **2.4** | Tyst trunkering `facts[:25]` (`shop_intel.py:426`); `max_chars` ignoreras utan `purpose`; saknas i `_GUIDE_SEC_1` | **Förbättra** (lägg till `truncated`/`total_facts`, respektera `max_chars`) |
| 64 | `wp_shop_intel_security_audit` | **3.0** | Tyst trunkering på `findings`/`diffs`; saknas i `_GUIDE_SEC_1`; bra noll-PII/score | **Förbättra** |

#### 4.3.6 Tier 4 — `bridge.py` (3), `plugins.py` (6) & `seo.py` (8)

| # | Verktyg | `P1–P8` (Snitt) | Nyckelbrist / Evidens | Disposition |
|---:|---|---:|---|---|
| 65 | `wp_bridge_health` | **3.9** | **`P0`-loop-split:** `in_wp_schemas=False` trots `WP_DRIFT_TOOL_GUIDE` & `_BRIDGE_READ_TOOLS`; onödig `deep_phase=True` | **Förbättra** (sätt `in_wp_schemas=True`, `deep_phase=False`) |
| 66 | `wp_list_translations` | **3.6** | `in_wp_schemas=False` i drift; tyst trunkering `languages[:20]`/`tr_map[:20]` | **Förbättra** (sätt `in_wp_schemas=True` + `truncated`) |
| 67 | `wp_change_history` | **3.6** | `in_wp_schemas=False` i drift; saknar `batch_id`-filter som finns i `cli.py:1722` | **Förbättra** (sätt `in_wp_schemas=True` + `batch_id`) |
| 68 | `wp_plugin_inventory` | **3.6** | `in_wp_schemas=False` i drift; tyst klippning `[:120]`/`[:50]`/`[:30]` (`plugins.py:260-270`) | **Förbättra** (sätt `in_wp_schemas=True` + `truncated`/`total`) |
| 69 | `wp_mu_plugins_and_dropins` | **4.0** | `in_wp_schemas=False` i drift; tyst klippning `[:50]`/`[:30]`; i övrigt referensnivå | **Förbättra** (sätt `in_wp_schemas=True` + `truncated`) |
| 70 | `wp_plugin_diagnostics` | **3.6** | RBAC-drift: kräver `WP_OPS_ADMIN` (`plugins.py:388`) trots redakterat `WP_OPS_READ`-stöd i `plugin_service.py:509`; `log_lines` max 150 vs 200 | **Förbättra** (synka RBAC & maxgräns) |
| 71 | `wp_plan_plugin_updates` | **4.0** | Tyst ignorerad `policy` i `single`/`selected`; dashboard nekar `WP_OPS_OPERATE` trots att verktyg/service tillåter det | **Behåll / Förbättra** |
| 72 | `wp_plan_plugin_autoupdate` | **3.1** | **`P0`: kraschar på 3 av 4 presets** (`disable_all`/`security_only`/`custom`) p.g.a. `AUTOUPDATE_PRESETS`-drift (`plugin_policy.py:32-34`); ignorerar `preset` vid `changes` | **Förbättra** (fixa `AUTOUPDATE_PRESETS` omg.) |
| 73 | `wp_plan_plugin_recovery` | **3.9** | `INTEL_SLUG_RE` nekar `dir/file.php` som service stöder; saknar hint när `change_id` krävs | **Behåll / Förbättra** |
| 74 | `wp_seo_audit` | **2.5** | **`P0`: `parallel_safe=True` trots SQLite-skrivning** (`seo/service.py:1038`); 10-scope mega-verktyg som tappar `market` i `gsc`/`deep_crawl`; `in_wp_schemas=False` | **Slå ihop/Förenkla** (bryt ut `gsc`/`parity`/`deep_crawl`, separera `read_only` från `parallel_safe`, fixa `market`) |
| 75 | `wp_seo_plan_meta` | **3.1** | RBAC-drift mot CLI/dashboard (`WP_OPS_*` vs `MARKETING_SUGGEST`); saknar `category`/`site` i `target_type` | **Förbättra** |
| 76 | `wp_seo_batch_plan` | **2.9** | RBAC-drift mot CLI/dashboard; saknas i `WP_SKILL_GUARDRAILS.md:18,46` | **Förbättra** |
| 77 | `wp_seo_drift_digest` | **3.5** | Stark yt-paritet (`seo/digest.py`), men saknas i `WP_SKILL_GUARDRAILS.md:18` och kör tunga prober synkront | **Behåll / Förbättra** |
| 78 | `wp_seo_strategy` | **3.1** | Kollar `WP_OPS_READ` i verktyget men kraschar på `require_seo_propose` i service; Azom/SE-NO-DK-hårdkodning | **Förbättra** |
| 79 | `wp_seo_campaign` | **3.0** | `campaign_type` fri sträng i stället för enum; samma RBAC-kollision; Azom-URL:er | **Förbättra** |
| 80 | `wp_seo_link_package` | **2.4** | **4-läges mega-verktyg (`946 B`)**: `create` blockerar 3 läslägen i `read_only_only`; tysta params; **cross-site-läcka i `verify`** (`seo.py:1127`) | **Slå ihop/Förenkla** (splitta till `vendors`, `verify`, `anchor_mix`, `create`) |
| 81 | `wp_seo_autopilot` | **2.5** | **7-stegs synkron mega-pipeline** i 60s-loop; tyst `_scrub_obj`-klippning; RBAC-drift mot dashboard/CLI | **Slå ihop/Förenkla** (komponerbara steg eller asynkron fasning) |

### 4.4 Alla 16 `SKILL.md`-skills

*Samtliga 16 filer (totalt 145 095 B) har **0 % runtime-laddning** i Python-kodbasen.*

| # | Skill (`skills/<namn>/SKILL.md`) | Tier | Runtime-status | `P1–P8` (Snitt) | Nyckelbrist / Drift | Disposition |
|---:|---|---|---|---:|---|---|
| 1 | `azom-safe-ops` | 1 | Passiv | **2.9** | Azom-/Oscar-/FU9-bunden; missar `proposal:yes:pr-...` | **Förbättra & Koppla in** (generalisera namn/regler) |
| 2 | `change-verification` | 1 | Passiv fil (dock speglad i `change_clarifier.py`) | **3.9** | Lätt maxlängdsdrift (`20` vs `18` i `research`); svenska triggers | **Behåll / Koppla in** |
| 3 | `ecom-ops` | 1 | Passiv (statisk länk i `/skill`) | **2.6** | Upprepar stycket på rad `79` & `103` med gamla `3/30s`-gränser; `integrations.py` död shim med `azom-vps` | **Förbättra** (ta bort dubblett, avveckla `integrations.py`) |
| 4 | `model-router-health` | 1 | Passiv | **3.1** | Missar `config/model_profiles.yaml` och `circuit_breaker` | **Förbättra** |
| 5 | `oauth-incident` | 1 | Passiv | **3.0** | Missar `/oauth`, `/model oauth` och `open_auth`/`auth_epoch`; typo rad `34` | **Förbättra** |
| 6 | `openclaw-upgrade` | 1 | Passiv | **1.9** | **`NO-GO`:** hårdkodar `C:\Users\Django\clawd`, `openclaw@2026.11.6`, `2026.6.10` | **Förbättra / Flytta** (gör OS-/versionsoberoende eller behåll enbart som personlig runbook) |
| 7 | `research-profiles` | 3 | Passiv (`models.py:93` statisk sträng) | **2.8** | Ingen runtime-laddning; ej i `test_wp_skill_drift.py`; profilerna i kod hårdkodar Azom | **Koppla in i runtime** + lägg till i `WP_SKILL_CARDS` |
| 8 | `web-research` | 3 | Passiv | **2.8** | `250` tecken vs `200` i `prompts.yaml:144`; `profile="auto"` vs `wp_ops` `"deep_general"` | **Koppla in i runtime** + synka gränser & `WP_SKILL_CARDS` |
| 9 | `webshop-intelligence` | 3 | Passiv | **2.9** | Ingen runtime-laddning; ej i `WP_SKILL_CARDS`; krockar med saknade verktyg i `_GUIDE_SEC_1` | **Koppla in i runtime** + lägg till i `WP_SKILL_CARDS` |
| 10 | `wordpress-page-builder` | 2 | Passiv | **2.8** | Motsäger `WP_SKILL_GUARDRAILS.md:36` om e-postdomäner och `pages.py:689` om Oslo/Stockholm | **Förbättra & Synka** (mot `playbooks.py`) |
| 11 | `wordpress-plugin-dev` | 2 | Passiv | **3.0** | Motsäger `playbooks.py:315` om `web_research_start`; duplicerar `prompts.yaml` | **Förbättra & Synka** |
| 12 | `wordpress-plugin-ops` | 2/4 | Passiv | **3.1** | Dokumenterar kraschande `AUTOUPDATE_PRESETS` (`rad 52`) & driftloop som brister i native mode | **Förbättra & Synka** |
| 13 | `wordpress-review` | 2 | Passiv | **3.2** | Stale sökväg `review_knowledge` (`L16,69`); missar `granska sidan <slug> källkod` | **Förbättra & Synka** |
| 14 | `wordpress-seo` | 4 | Passiv (statisk länk i `/skill`) | **3.0** | Rad `92` säger endast Oscar kan exportera `seol-*` (vs `_can_read` i `seo_routes.py:2296`); Azom/SE-NO-DK | **Förbättra & Synka** |
| 15 | `wordpress-theme-dev` | 2 | Passiv | **3.0** | Överlappar `wp_coder` och `playbooks.py` utan runtime-koppling | **Förbättra & Synka** |
| 16 | `wordpress-ui-iteration` | 2 | Passiv | **3.1** | Överlappar `wordpress-page-builder` & `playbooks.py` utan runtime-koppling | **Förbättra & Synka** |

### 4.5 Alla 22 `PLAYBOOK_TOPICS` (`skills/ecom_ops/wp_ops/playbooks.py`)

*Alla 22 `topic`-namn är 100 % synkade mellan `PLAYBOOK_TOPICS`, `PLAYBOOKS` och `wp_playbook`-schemat (`components.py:1702`), men väljs med 40+ svenska/engelska regex-regler i `select_playbooks()` (`playbooks.py:777-790`) och dumpas alltid som hel 22-objektslista i `_GUIDE_SEC_8_PLAYBOOKS` (`guides.py:100-105`).*

| # | `PLAYBOOK_TOPICS` | Tier | Status & Drift / Brist | Disposition |
|---:|---|---|---|---|
| 1 | `child_theme_edit` | 2 | Bra flöde; vänder sig till enbart svenska regex-triggers | **Behåll / Förbättra** |
| 2 | `theme_json_design` | 2 | Ren koppling till `wp_workspace_theme_json` | **Behåll** |
| 3 | `template_hierarchy_debug` | 2 | Nämner `granska sidan <slug|id> källkod`, vilket saknas i `wordpress-review/SKILL.md` | **Behåll** (synka `SKILL.md`) |
| 4 | `woo_template_overrides` | 2 | Bra; `wc_template_overrides_audit` nämns korrekt | **Behåll** |
| 5 | `plugin_hooks_and_compat` | 2 | Bra; `wp_code_index` + `azom-site-<site_id>` (kundnamnprefix hårdkodat) | **Förbättra** (gör site-plugin-prefix konfigurerbart) |
| 6 | `site_plugin_scaffold` | 2 | Bra; 7 mallar stämmer mot `wp_workspace_scaffold` | **Behåll** |
| 7 | `bulk_refactor` | 2 | Bra `dry_run`-regel | **Behåll** |
| 8 | `static_and_sandbox_qa` | 2 | Bra ärlighetskrav (`not_run`/`unavailable`) | **Behåll** |
| 9 | `staging_and_hitl` | 2 | Listar `wp_apply_staging` och `wp_deploy_production` (`L268-276`) trots att prod-deploy alltid är spärrad | **Förbättra** (ta bort spärrade/legacy `fe-*`) |
| 10 | `component_intel_and_audit` | 2 | Bra `AZOM_WPORG_INTEL`-grind | **Behåll** |
| 11 | `new_page_and_sample_data` | 2 | Säger `"aldrig asynk web_research_start"` (`L315`), vilket motsäger `wordpress-theme-dev`/`plugin-dev` `SKILL.md` | **Förbättra** (synka med `SKILL.md`) |
| 12 | `live_overlay_ui_iteration` | 2 | Bra; `wp_inspect_element` + `wp_preview_page` | **Behåll** |
| 13 | `plugin_safe_updates` | 4 | Bra; `wp_plugin_inventory` saknar dock native-schema i driftloopen | **Behåll** (fixa driftloop) |
| 14 | `plugin_autoupdate_policy` | 4 | Drabbas indirekt av `AUTOUPDATE_PRESETS`-kraschen i `plugin_policy.py` | **Förbättra** (synka med fixad preset) |
| 15 | `plugin_emergency_recovery` | 4 | Bra `azom-ops-bridge`-skydd | **Behåll** |
| 16 | `mu_plugins_and_dropins` | 4 | Bra; `drop-ins` strikt läsbara | **Behåll** |
| 17 | `seo_technical_and_onpage` | 4 | Överlappar `wp_seo_audit`-triggers mot `seo_strategy_and_campaigns`; saknar `wp_seo_autopilot` | **Förbättra** |
| 18 | `seo_product_and_media` | 4 | Bra; batch-stöd (`seob-*`) | **Behåll** |
| 19 | `seo_strategy_and_campaigns` | 4 | Bra; underliggande planner hårdkodar Azom/CarPlay | **Behåll** (av-hårdkoda tjänsten) |
| 20 | `seo_link_packages` | 4 | Bra `MARKETING_MUTATE`-varning; påverkas av split av `wp_seo_link_package` | **Förbättra** (uppdatera vid split) |
| 21 | `shop_intel_learning` | 3 | Bra steg, men hänvisar till `wp_shop_intel_*` som saknas i `_GUIDE_SEC_1` (`guides.py`) | **Förbättra** (synka med `guides.py`) |
| 22 | `shop_intel_security_drift` | 3 | Bra; samma gap i `_GUIDE_SEC_1` | **Förbättra** |

---

## 5. Prioriterad åtgärdsplan inför nästa steg (`P0` → `P3`)

Åtgärdsplanen är uppdelad i fem exekveringsvågor med tydliga beroenden och verifieringsgrindar.

### Våg 0 — Omedelbara `P0`-blockerare (Säkerhet, krascher & split-brain)

| Paket | Problem & Referens | Berörda filer / symboler | Förväntad hävstång | Insats | Risk | Beroenden | Acceptanskriterier & Testgrind |
|---|---|---|---|---|---|---|---|
| **V0-1** | **Fixa `AUTOUPDATE_PRESETS`-krasch** (`T4-01`, `P0`) | `wp_ops/plugin_policy.py` (`AUTOUPDATE_PRESETS`), `wp_ops/plugin_service.py`, `wp_ops/tools/plugins.py`, `cli.py`, `plugins_routes.py` | Stoppar 75 % kraschfrekvens i autoupdate-planering på alla 3 ytor (Hävstång **9**) | **S** | Låg | Inga | Alla 4 presets (`disable_all`, `non_critical_only`, `security_only`, `custom` + legacy alias) fungerar i chatt, CLI och dashboard. Nytt kontraktstest för alla 4 presets passerar. |
| **V0-2** | **Separera `read_only` från `parallel_safe` & fixa `wp_seo_audit` + `untrusted_output`** (`T2 F-01/F-02`, `P0`) | `wp_ops/tools/registry.py` (`ToolSpec`, `_PARALLEL_SAFE_TOOL_NAMES`, `export_openai_tools`), `components.py` (`wp_plugin_overview`, `wp_component_intel`), `workspace.py` (`wp_workspace_static_checks`, `wp_workspace_run_checks`) | Eliminerar oskyddad SQLite-skrivning i `read_only_only`/parallellbatch och stänger prompt-injektion i `role="system"` (Hävstång **9**) | **S** | Låg | Inga | `wp_seo_audit` är `parallel_safe=False` (eller `persist=False` i read-only); `wp_plugin_overview`, `wp_workspace_static_checks`, `wp_workspace_run_checks` har `untrusted_output=True`. Invarianttest: `PARALLEL_SAFE_TOOLS & (WORKSPACE_MUTATING_TOOLS \| DB_WRITING_TOOLS) == ∅`. |
| **V0-3** | **Stäng driftloopens 3-vägsdrift & `wp_shop_intel_run`-split** (`T2 F-03`, `T3 F-01`, `T4-02`, `P0`) | `wp_ops/tools/registry.py`, `loops.py` (`_BRIDGE_READ_TOOLS`, `_DRIFT_EXTRA_TOOLS`, `loops.py:992`), `guides.py` (`WP_DRIFT_TOOL_GUIDE`, `_GUIDE_SEC_1`), `wp_turn.py` | Gör `TOOL_REGISTRY` till enda sanningskälla för `chat_wp_drift` och `AZOM_NATIVE_TOOLS=1` (Hävstång **9**) | **S** | Låg | Inga | Deklarativ `in_wp_schemas` / `in_drift_loop` matchar `WP_DRIFT_TOOL_GUIDE` 1:1; `wp_shop_intel_*` finns i `_GUIDE_SEC_1`; inga verktyg i driftguiden blockeras av `loops.py`. Nytt paritetstest i `test_wp_tools_registry.py`. |
| **V0-4** | **Ena RBAC för `seom-*`/`seob-*` & `wp_plugin_diagnostics` + täpp till cross-site-läckor** (`T4-03`, `T4-07`, `T3 F-03`, `P0`/`P1`) | `wp_ops/tools/seo.py`, `bot/seo_handlers.py`, `seo/policy.py`, `seo_routes.py`, `tools/plugins.py`, `plugins_routes.py`, `actions/support.py` (`resolve_shop_intel_context`) | Säkrar enhetlig RBAC över chatt/bot/CLI/dashboard och stoppar cross-site-läckage i kundutkast & `verify` (Hävstång **8**) | **M** | Medel | Inga | Samma RBAC-policy gäller för Jonatan/Oscar i alla 4 ytor; `resolve_shop_intel_context` matchar strikt utan annan sajts fallback; `wp_seo_link_package(verify)` kontrollerar `pkg.site_id == ctx.site_id`. |

### Våg 1 — Kontrakt, paritet & schema-hygien (`P1`)

| Paket | Problem & Referens | Berörda filer / symboler | Förväntad hävstång | Insats | Risk | Beroenden | Acceptanskriterier & Testgrind |
|---|---|---|---|---|---|---|---|
| **V1-1** | **Lägg till parameter-`description` på alla verktyg & rensa tysta parametrar** (`0/325` params, `T1 F-03`, `T3 F-02/F-09`, `T4-04`) | `wp_ops/tools/*.py`, `wp_turn.py` (`_FAST_READ_TOOL_SCHEMAS`), `catalog.py`, `site_content.py`, `research/__init__.py` (`fetch_extract(..., objective=...)`), `wp_ops/tools/shop_intel.py` | Kraftigt förbättrad precision vid `AZOM_NATIVE_TOOLS=1` och inga ignorerade filter/parametrar (Hävstång **8**) | **M** | Låg | V0-3 | 100 % av parametrar har koncis `description`; `list_products.limit`, `list_posts.search`, `web_fetch_extract.focus_question`, `wp_shop_intel_query.max_chars` och `wp_seo_audit.market` fungerar ända ned i tjänsten. CI-test kräver `description` på alla `properties`. |
| **V1-2** | **Laga `_run_fast_read_loop`-säkerhet, streak-brytare & `wp_ops`-komprimering/budgetstopp** (`T1 F-06/F-13`, `T2 F-06/F-07/F-08`) | `chat_agent.py` (`_run_fast_read_loop`), `config/model_profiles.yaml`, `model_router/{base,openrouter,xai_api_key}.py`, `loop_state.py`, `loops.py` | Stoppar system-roll-injektion, falsk `unknown_model`-breaker och kraschande `ToolResultTooLarge` (Hävstång **8**) | **M** | Medel | Inga | `_run_fast_read_loop` använder `role="user"` + nonce-framing; `untrusted_data_isolation: true` på `chat_general`/`chat_fast_tools`; `compact_older_file_messages` och `_compact_oversized_payload` hanterar alla payload-nycklar; `reads>=10` ger `ReadBudgetExceeded` i stället för hårt avbrott. |
| **V1-3** | **Synka Toolchain B och Toolchain D för Research** (`T3 F-05/F-08`) | `research/tools.py`, `wp_ops/tools/research.py`, `wp_ops/tools/loop_state.py`, `chat_agent.py` (`_run_non_wp_read_loop`, `:2953`), `research/engine.py` | Eliminerar schema-drift, bevarar `include_fast_reads=True` på varv 2+ och ger full taint för `wp:`/`wp_site:` (Hävstång **8**) | **M** | Medel | V1-1 | En enda kanonisk schema-källa för `web_*`-verktygen; `_READ_LOOP_TOOLS` konsumerar inte `max_web_calls`; full `QueryTaintContext` i chatt och `resolve_taint_for_target_ref`. |
| **V1-4** | **Ersätt `_scrub_obj`/`_scrub_nested`/listklipp med ärlig `truncated`-metadata & strukturerade fel** (`T4-06`, `T1 F-12`) | `wp_ops/tools/{seo,plugins,bridge,shop_intel}.py`, `bot/{catalog,site_content}.py` | Ger `P4`/`P7`-paritet: modellen vet alltid när listor/träd är avkortade och får `hint`/`recovery_tool` vid fel (Hävstång **7**) | **S** | Låg | Inga | Alla trunkerade listor returnerar `truncated: true` + `total`/`returned`; `seo.py` särskiljer `ValueError`/`SearchPolicyError` med `hint` + `recovery_tool`. |
| **V1-5** | **Dela upp SEO mega-verktyg & rensa döda `fe-*` ur LLM-scheman** (`T4-04`, `T2 F-10`) | `wp_ops/tools/seo.py`, `wp_ops/tools/workspace.py`, `wp_ops/tools/registry.py`, `guides.py` | Sänker schema-brus och gör read-only-lägen tillgängliga i `read_only_only`-varv (Hävstång **8**) | **M** | Medel | V0-2 | `wp_seo_link_package` delat i läsprimitiver (`parallel_safe=True`) + `create`; `wp_seo_audit` konsistent över scopes; döda `fe-*` (`wp_deploy_production`, `wp_rollback_file`, `wp_request_production`, `wp_apply_staging`, `wp_verify_change`) dolda från LLM-defaultscheman. |

### Våg 2 — Generaliserbarhet, routing & kontextbudget (`P1`/`P3`)

| Paket | Problem & Referens | Berörda filer / symboler | Förväntad hävstång | Insats | Risk | Beroenden | Acceptanskriterier & Testgrind |
|---|---|---|---|---|---|---|---|
| **V2-1** | **Inför verklig `focus_capabilities`-scoping & `read_only_only` i `resolve_native_tools` och `render_wp_tool_guide`** (`T1 F-05`, `T2 F-04`) | `wp_turn.py` (`resolve_native_tools`), `guides.py` (`render_wp_tool_guide`, `_SECTION_CAPABILITIES`), `chat_agent.py:3976` | Minskar schematokens från ~8,6k till ~1,5–3k per tur och stoppar muterande exempel i read-only-guiden (Hävstång **9**) | **M** | Medel | V0-3, V1-5 | `resolve_native_tools` skickar bara `TOOL_CAPABILITIES[cap]` för aktiva `focus_capabilities`; `render_wp_tool_guide` stöder `read_only_only=True`; ingen dubbel `WEB_RESEARCH_TOOL_GUIDE` i `chat_wp_file`. |
| **V2-2** | **Avveckla 7 skuggverktyg & ta bort `direct_catalog`-regex-fängelset** (`T1 F-01/F-02`, `T4-09`) | `chat_agent.py` (`_READ_LOOP_TOOLS`, `gather_tool_results`, `direct_catalog`), `wp_intents.py`, `steer_router.py`, `openclaw_commands.py` | Slutar kapa sammansatta frågor och samlar katalog/WP-läsning i en entydig verktygsloop (Hävstång **9**) | **L** | Hög | V2-1 | `list_products`/`list_pages`/`list_themes`/`list_plugins`/`show_site` harmoniserade med `TOOL_REGISTRY`; `gather_tool_results` kör endast rena envägs-fast-paths; `steer_router` respekterar `_NEW_TASK_PHRASE` även under `page_review`. |
| **V2-3** | **Villkora `SHOP_INTEL_CONTEXT` & inför TTL-varning** (`T3 F-06/F-10/F-12`) | `chat_agent.py:3789-3808`, `shop_intel/context_builder.py`, `cases/drafting.py`, `config/prompts.yaml` (`draft`, `product_desc`) | Sparar ~1,9 KiB på irrelevanta chatturer, förhindrar inaktuella policypåståenden och säkrar untrusted-notis i alla konsumenter (Hävstång **7**) | **S** | Låg | V0-4 | `chat_general`-injektion sker endast vid butiks-/policy-/katalogfrågor; `observed_at` äldre än TTL markeras tydligt; `draft` & `product_desc` anger untrusted-regel. |
| **V2-4** | **Ta bort död `_FAST_TOOL_MODEL` & anpassa `<tool_call>`-instruktioner efter route** (`T1 F-04/F-08`) | `chat_agent.py:936`, `wp_turn.py:106`, `model_router/base.py`, `model_router/profiles.py` | Rensar vilseledande telemetri och låter `config/model_profiles.yaml` + `RouteCapabilities` styra helt (Hävstång **6**) | **S** | Låg | Inga | `_FAST_TOOL_MODEL` borttagen; `ModelRequest` deklarerar `untrusted_data_isolation: bool = False`; `<tool_call>`-XML-instruktion skickas endast när native tools inte används. |

### Våg 3 — Skill/Playbook-unifiering & frikoppling från Azom-hårdkodning (`P1`/`P6`)

| Paket | Problem & Referens | Berörda filer / symboler | Förväntad hävstång | Insats | Risk | Beroenden | Acceptanskriterier & Testgrind |
|---|---|---|---|---|---|---|---|
| **V3-1** | **Unifiera `SKILL.md`, `playbooks.py`, `WP_SKILL_GUARDRAILS.md` & runtime-laddning** (`T1`, `T2 F-09`, `T3 F-07`) | `skills/*/SKILL.md`, `wp_ops/playbooks.py`, `docs/WP_SKILL_GUARDRAILS.md`, `config/prompts.yaml`, `tests/wp/test_wp_skill_drift.py`, `skills/ecom-ops/integrations.py` | Gör `SKILL.md` till levande, progressivt laddade runtime-artefakter eller tydligt separerade kodningsagent-skills utan motsägelser (Hävstång **8**) | **M** | Låg | V0-3 | Alla 16 `SKILL.md` klassade (runtime-laddade via progressiv router eller ren dev-skill), 0 motsägelser mot kod/guardrails, `openclaw-upgrade/SKILL.md` av-hårdkodad, död `integrations.py` borttagen/deprekerad, alla aktiva skills täckta av `test_wp_skill_drift.py`. |
| **V3-2** | **Externalisera Azom / CarPlay / SE-NO-DK-hårdkodning i Woo, Research, Shop Intel & SEO** (`T1 F-10`, `T2 F-12/F-13`, `T3 F-04`, `T4-05`) | `config/profile.yaml`, `config/prompts.yaml`, `config/research.yaml`, `config/shop_intel.yaml`, `wp_ops/tools/{types,catalog,pages}.py`, `research/{engine,evaluator,profiles,clarifier,firewall}.py`, `shop_intel/{collectors,analyzer}.py`, `seo/{models,planner,policy,research_bridge,vendors}.py`, `plugin_policy.py` | Gör hela mallen direkt instansierbar för godtycklig bransch, valuta, permalink-struktur och marknad utan Python-ändring (Hävstång **9**) | **L** | Medel | V1-1 | En syntetisk icke-nordisk testbutik (t.ex. `de` / `EUR` / `/artikel/` / mode) fungerar genom chatt, fast-read, `wp_build_sample_data`, `research`, `shop_intel` och `seo` enbart via YAML-konfig. |
| **V3-3** | **Lokalisera & generalisera `change_clarifier`, `dialog_actions`, `steer_router` och `page_review` intent** (`T1 F-11/F-17`, `T2 F-18`) | `dialog_actions.py`, `change_clarifier.py`, `review/page/intent.py`, `steer_router.py` | Eliminerar hårdkodad `"sv"` i produktbeskrivnings-callbacks och språkstel `page_review`-routing (Hävstång **6**) | **M** | Låg | V3-2 | Språk härleds från användare/butikskonfig; `ClarificationProposal.from_dict` reserverar alltid `recommended`-prefixet konsekvent. |

### Våg 4 — Teknisk skuld, monolituppdelning & ytor (`P7`/`P8`)

| Paket | Problem & Referens | Berörda filer / symboler | Förväntad hävstång | Insats | Risk | Beroenden | Acceptanskriterier & Testgrind |
|---|---|---|---|---|---|---|---|
| **V4-1** | **Bryt upp monolitiska moduler & dela enum-konstanter** (`T1 F-09`, `T2 F-19`, `T4-10`) | `chat_agent.py` (4 444 LOC), `handlers.py` (4 172 LOC), `seo/service.py` (3 777 LOC), `seo/technical.py` (2 373 LOC), `seo_routes.py` (2 331 LOC), `loops.py` (2 294 LOC), `plugin_service.py` (2 262 LOC) | Sänker ändringsrisk och förbättrar testbarhet och kodägarskap (Hävstång **7**) | **L** | Medel | V1–V3 | Tydlig uppdelning mellan router/loop/tools/adapters; enum-mängder importeras från gemensam modellfil utan duplikat. |
| **V4-2** | **Slutför yt-paritet & Messenger UX-ärlighet** (`T1 F-18/F-22`, `T3 F-11`, `T4-07/08`) | `openclaw_commands.py`, `handlers.py`, `messenger_adapter.py`, `cli.py:2960-2999`, `wp_ops/tools/bridge.py` | Samma RBAC, `batch_id`, `schedule-run`, botmenyer och tydlig fallback-rapportering i alla kanaler (Hävstång **6**) | **M** | Låg | V0-4, V2-2 | Enhetlig `COMMANDS`-tabell; Messenger visar diskret notis vid `fallback_used=True`; `wp_change_history` stöder `batch_id`; `cli.py` anropar `ShopIntelService.run_due_schedules(site_id=...)`. |
| **V4-3** | **Täpp till testblindfläckar i CI** (`baseline-metrics.md` §5, `T2 F-20`, `T3` §5) | `tests/wp/test_wp_tools_registry.py`, `tests/wp/test_wp_tool_guide.py`, `tests/wp/test_wp_skill_drift.py`, `tests/test_seo_bot_and_skills.py` | Förhindrar återfall av 3-vägsdrift, `AUTOUPDATE_PRESETS`-krascher, saknade `description` och felmärkta `parallel_safe`-flaggor (Hävstång **9**) | **S** | Låg | V0–V1 | Automatiska CI-grindar verifierar alla Release Gates från [`TOOLCHAIN_REVIEW_FRAMEWORK.md`](TOOLCHAIN_REVIEW_FRAMEWORK.md) §6. |

---

## 6. Genomförandestatus efter Våg 0–4 (inkl. Våg 4-svans)

Avsnitt 1–5 ovan dokumenterar baslinjegranskningen (`7462fe2`) på branchen `fix/toolchain-review-waves`. Nedan sammanfattas vad som åtgärdats i `Våg 0`–`Våg 4` och `Våg 4-svans` (Fas 1 + Fas 2), uppdaterade nyckeltal och uppdaterad bedömning mot Release Gates i [`TOOLCHAIN_REVIEW_FRAMEWORK.md`](TOOLCHAIN_REVIEW_FRAMEWORK.md) §6.

### 6.1 Åtgärdade vågor (`fix/toolchain-review-waves` & `refactor/wave4-tail-cleanup`)

| Våg | Commit | Sammanfattning av åtgärder | Verifiering |
|---|---|---|---|
| **Våg 0** | `bd387b3` | **`P0`-blockerare lösta (`V0-1`–`V0-4`):** Kanonisk `AUTOUPDATE_PRESET_CHOICES` + `normalize_autoupdate_preset` i `skills/ecom_ops/wp_ops/plugin_policy.py` synkad över `tools/plugins.py`, `cli.py` och `infrastructure/dashboard/wp/plugins_routes.py`; separerad `READ_ONLY_TOOLS` (`spec.read_only`) från `PARALLEL_SAFE_TOOLS` (med `wp_seo_audit` och `wp_shop_intel_run` satta till `parallel_safe=False, read_only=False`); `untrusted_output=True` satt på `wp_plugin_overview`, `wp_component_intel`, `wp_workspace_static_checks` och `wp_workspace_run_checks`; driftloopens 3-vägsdrift stängd (`_WP_DRIFT_ALLOWED_TOOLS == WP_TOOL_NAMES == set(WP_TOOL_SCHEMAS) == WP_DRIFT_TOOL_GUIDE` på 16 verktyg, alla 4 `wp_shop_intel_*` tillagda i `_GUIDE_SEC_1`, `wp_read_theme_plugin_file` flyttad till `in_file_schemas=True`); enhetlig `require_seo_propose`-RBAC för `seom-*`/`seob-*`, `SiteMismatch`-spärr i `wp_seo_link_package(mode="verify")` samt borttagen cross-site-fallback i `resolve_shop_intel_context`. | `ruff check` grön · `python -m pytest -q`: **1 894 passed, 2 skipped, 0 failed** |
| **Våg 1** | `5997fd8` | **Kontrakt, paritet & schema-hygien (`V1-1`–`V1-5`):** **100 % parameter-`description`** tillagd på samtliga parametrar (inkl. nästlade `items.properties`) i `TOOL_REGISTRY` (`84/84` verktyg, `351/351` egenskaper), `_FAST_READ_TOOL_SCHEMAS` (`11/11`, `21/21`) och `RESEARCH_TOOL_SCHEMAS` (`5/5`, `19/19`); tidigare tyst ignorerade parametrar (`list_products.limit`, `list_posts.search`, `web_fetch_extract.focus_question`, `wp_shop_intel_query.max_chars`, `wp_seo_audit.market`) kopplade; `_run_fast_read_loop` säkrad till `role="user"` + nonce-framing med `untrusted_data_isolation: true` i `config/model_profiles.yaml`; `compact_older_file_messages` / `_compact_oversized_payload` och `ReadBudgetExceeded` lagade; Toolchain B/D synkade kring kanonisk `RESEARCH_TOOL_SCHEMAS` och full taint; ärlig `truncated`/`total`/`returned` och strukturerade fel; SEO-läsprimitiver (`wp_seo_list_vendors`, `wp_seo_verify_link_package`, `wp_seo_anchor_mix`) utbrutna och 5 legacy `fe-*`-verktyg (`wp_deploy_production`, `wp_rollback_file`, `wp_request_production`, `wp_apply_staging`, `wp_verify_change`) dolda från LLM-export (`expose_to_llm=False`). | `ruff check` grön · `python -m pytest -q`: **1 916 passed, 2 skipped, 0 failed** |
| **Våg 2** | `7b84825` | **Kontextbudget, routing & isolering (`V2-1`–`V2-4`):** Verklig `focus_capabilities`-filtrering i `resolve_native_tools` (`["seo"]` minskar exporten från `79` till `13` verktyg, ca `-78,5 %` schema-bytes) + `read_only_only` / `native_tools_active` i `render_wp_tool_guide` och borttagen dubbel `WEB_RESEARCH_TOOL_GUIDE` i `chat_wp_file`; `direct_catalog` mjukad för sammansatta/analytiska frågor; verklig `actor` och RBAC propagerad i `_READ_LOOP_TOOLS` / `tool_marketing_snapshot`; `WP_OPS_INTENT_RE` utökad och `_NEW_TASK_PHRASE` hedrad under `page_review`; villkorad `SHOP_INTEL_CONTEXT` + `WARNING (STALE SNAPSHOT)` TTL-varning + `cases/drafting.py` & `config/prompts.yaml`; död `_FAST_TOOL_MODEL = "grok-4.3"` borttagen och `ModelRequest.untrusted_data_isolation` tillagd. | `ruff check` grön · `python -m pytest -q`: **1 935 passed, 2 skipped, 0 failed** |
| **Våg 3** | `246abe7` | **Skill-unifiering, generalisering & i18n (`V3-1`–`V3-3`):** Ny path-säker `skills/ecom_ops/skill_loader.py` (`list_skills()`, `get_skill()`) inkopplad i `wp_playbook(skill=...)` för `16/16` `skills/*/SKILL.md`; `docs/WP_SKILL_GUARDRAILS.md`, `playbooks.py`, `skills/*/SKILL.md` och `skills/ecom-ops/integrations.py` synkade; butiks-/marknadsregler externaliserade till `skills/ecom_ops/profile.py` + `config/profile.yaml` (`default_currency`, `domains`, `default_site_id`, `product_path_prefixes`, `generic_search_stop_tokens`, `domain_topics`, `niche_terms`, `sample_order_prefix`, `sample_cities`, `free_shipping_threshold`) över Woo/WP, `research`, `shop_intel` och `seo` (verifierad med syntetisk icke-nordisk butik i `tests/test_generic_store_instantiation.py`); härlett språk i `dialog_actions.py`, konsekvent `ClarificationProposal.from_dict` i `change_clarifier.py` och engelsk `page_review`-intent. | `ruff check` grön · `python -m pytest -q`: **2 000 passed, 2 skipped, 0 failed** |
| **Våg 4** | `05f7362` *(mergad i `fe32740`)* | **Monolit-utbrytning, yt-paritet & CI Release Gates (`V4-1`–`V4-3`):** Säkra modulutbrytningar (`chat_agent.py` -> `chat_stream.py`, `loops.py` -> `drift_loop.py`) med full bakåtkompatibilitet samt delade SEO-konstanter (`skills/ecom_ops/seo/constants.py`); yt-paritet (`openclaw_commands.py` / `handlers.py`, `wp_change_history(batch_id=...)`, `cli.py` `shop-intel schedule-run` via `ShopIntelService.run_due_schedules`, ärlig fallback-notis i `messenger_adapter.py`); automatiska CI Release-Gate-tester i `tests/test_toolchain_release_gates.py` samt uppdatering av denna rapport och [`CURRENT_STATE.md`](CURRENT_STATE.md). | `ruff check skills tests infrastructure` grön · `python -m pytest -q`: **2 017 passed, 2 skipped, 0 failed** |
| **Våg 4-svans (Fas 1 + Fas 2)** | `113ec2a` + Fas 2 på `refactor/wave4-tail-cleanup` | **Fas 1 — Nedbrytning av 5 monoliter med full re-export-/monkeypatch-kompatibilitet:** `bot/handlers.py` (`4 190 → 1 077` LOC via `handlers_{callbacks,cases_mail,clarify_media}.py`), `seo/service.py` (`3 771 → 696` LOC via `service_{audits,proposals,campaigns}.py`), `seo/technical.py` (`2 373 → 637` LOC via `{html,crawl}_audit.py`), `infrastructure/dashboard/seo_routes.py` (`2 306 → 158` LOC via `infrastructure/dashboard/seo/{__init__,common,audit_routes,proposal_routes,campaign_routes}.py`) och `wp_ops/plugin_service.py` (`2 288 → 323` LOC via `plugin_{diagnostics,plans,exec}.py`). **Fas 2 — Hård borttagning av legacy `fe-*` & skuggverktyg:** de 5 dolda `fe-*`-verktygen (`wp_apply_staging`, `wp_request_production`, `wp_deploy_production`, `wp_verify_change`, `wp_rollback_file`) borttagna helt ur `TOOL_REGISTRY` (`84 → 79`), `ALL_FILE_TOOLS` (`77 → 72`), `FILE_TOOL_NAMES` (`21 → 16`) och `FILE_TOOL_SCHEMAS` (`77 → 72`) med `0` dolda verktyg (`79/79` exporterade); de 7 skuggverktygen (`list_products`, `show_product`, `list_pages`, `show_page`, `show_site`, `list_themes`, `list_plugins`) borttagna ur `_READ_LOOP_TOOLS` (`11 → 4`: `lookup_order`, `list_recent_orders`, `list_posts`, `show_post`), `_FAST_READ_TOOL_SCHEMAS` (`11 → 4`), `_READ_LOOP_TOOL_PERMISSIONS`, `change_clarifier._BARE_CHAT_TOOL_NAMES` och `chat_stream._inspect_tool_outcome` samt migrerade till de 7 kanoniska `TOOL_REGISTRY`-namnen (`wp_list_products`, `wp_get_product`, `wp_list_pages`, `wp_get_page`, `wp_site_status`, `wp_theme_overview`, `wp_plugin_inventory`) i `resolve_native_tools` / `resolve_fast_read_native_tools` / `resolve_non_wp_read_native_tools` och `_fulfill_model_tool_call` (`0` skuggverktyg); utökade CI Release Gates i `tests/test_toolchain_release_gates.py`. | Fas 1 (`113ec2a`): `2 038 passed, 2 skipped` · Fas 2: `ruff check skills tests infrastructure` grön · `python -m pytest -q`: **2 050 passed, 2 skipped, 0 failed** |

### 6.2 Uppdaterade nyckeltal (Wave 4-snapshot vs nuvarande v3.0.0-baslinje)

| Mätpunkt | Historisk baslinje (`7462fe2`) | Wave 4-svans (historisk) | Nuvarande v3.0.0-baslinje | Förändring / Notering |
|---|---:|---:|---:|---|
| **`TOOL_REGISTRY` totalt** | 81 | 79 | **80** | +3 SEO-läsprimitiver (`Våg 1`) − 5 dolda `fe-*` (`Våg 4-svans`) + `wp_staging_status` (v3.0.0); **0 dolda** (`100 %` `expose_to_llm`) |
| **`WP_TOOL_NAMES` / `WP_TOOL_SCHEMAS` / `WP_DRIFT_TOOL_GUIDE`** | 11 / 18 / 19 | 16 / 16 / 16 | **17 / 17 / 17** | Noll 3-vägsdrift; `_WP_DRIFT_ALLOWED_TOOLS == WP_TOOL_NAMES == WP_DRIFT_TOOL_GUIDE` (inkl. `wp_staging_status`) |
| **`ALL_FILE_TOOLS` / `FILE_TOOL_SCHEMAS` / `FILE_TOOL_NAMES`** | 74 / 73 / 21 | 72 / 72 / 16 | **73 / 73 / 16** | 5 dolda legacy `fe-*` borttagna helt; 3 aktiva `FE_PLAN_TOOLS` bevarade + `wp_staging_status` |
| **`READ_ONLY_TOOLS` / `PARALLEL_SAFE_TOOLS`** | *(saknades)* / 45 | 47 / 47 | **48 / 48** | `wp_seo_audit` och `wp_shop_intel_run` exkluderade; `wp_staging_status` tillagd som read-only/parallel-safe |
| **`export_openai_tools()` / `read_only_only=True`** | 81 / 45 | 79 / 47 | **80 / 48** | `80 / 80` (`100 %`) av `TOOL_REGISTRY` aktiva; `read_only_only=True` filtrerar på `spec.read_only` |
| **`_READ_LOOP_TOOLS` / `_FAST_READ_TOOL_SCHEMAS`** | 11 / 11 | 4 / 4 | **4 / 4** | Endast `lookup_order`, `list_recent_orders`, `list_posts`, `show_post`; **0 skuggverktyg** |
| **5 nedbrutna monoliter (`LOC`)** | 4 190 / 3 771 / 2 373 / 2 306 / 2 288 | 1 077 / 696 / 637 / 158 / 323 | **Uppdelade** | `handlers.py`, `seo/service.py`, `seo/technical.py`, `seo_routes.py`, `plugin_service.py` uppdelade i mixins/submoduler |
| **Parameter-`description`s** | 0 / 325 (0 %) | 100 % | **100 %** | Samtliga egenskaper i `TOOL_REGISTRY` (`80`), `_FAST_READ_TOOL_SCHEMAS` (`4`) och `RESEARCH_TOOL_SCHEMAS` (`5`) |
| **`PLAYBOOK_TOPICS` / `skills/*/SKILL.md`** | 22 / 0 av 16 laddade | 22 / 16 av 16 | **23 / 16 av 16** | `staging_mirror_and_promotion` tillagd som #23; `16/16` `SKILL.md` laddas via `skill_loader.py` |
| **Kvarvarande `P0`-blockerare** | 4 rotorsaker | 0 | **0** | Samtliga identifierade `P0`-fynd stängda i Våg 0 och skyddade av CI-regressionstester |

### 6.3 Uppdaterad Release Gate-bedömning

- **Kod- och kontraktsgrind (`TOOLCHAIN_REVIEW_FRAMEWORK.md` §6):** **`GO` (0 `P0`-blockerare)** — automatiska CI-grindar i `tests/test_toolchain_release_gates.py` verifierar i v3.0.0 `TOOL_REGISTRY == 80` (`100 %` exporterade, `0` legacy `fe-*`), `0` skuggverktyg i `_READ_LOOP_TOOLS` (`_FAST_READ_TOOL_SCHEMAS == 4`), `RESEARCH_TOOL_SCHEMAS == 5`, `100 %` parameter-`description`s, noll 3-vägsdrift i driftloopen (`17/17/17`), `P5`-säkerhetsinvarianter, `AUTOUPDATE_PRESETS`-paritet, `focus_capabilities`-scoping och `16/16` `skill_loader`-hälsa (`23` `PLAYBOOK_TOPICS`).
- **Historisk testnotering (Wave 4-svans):** Samtliga vågor (Våg 0–4 + Våg 4-svans Fas 1–2) verifierades vid avslut med `ruff check skills tests infrastructure` -> `All checks passed!` och `python -m pytest -q` -> `2 050 passed, 2 skipped, 0 failed` på `refactor/wave4-tail-cleanup` (efterföljande v3.0.0-tillägg som Staging Mirror har egna utökade kontraktstester i `tests/test_wp_staging_infra.py` och `tests/wp/`).
- **Operativa produktionsgrindar:** Påverkas inte av denna kodvåg — A1 live soak, FU9 auto-send, NO/DK-brevlådor och live `staging.azom.no`-provisionering förblir mänskligt ägda enligt [`CURRENT_STATE.md`](CURRENT_STATE.md).
