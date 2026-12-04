# Ramverk för granskning av verktygskedjor, verktyg och skills

**Purpose:** Kanonisk metodik, poängskala, prioriteringsmodell, anti-pattern-katalog, release gates och granskningsmall för att utvärdera AzomOps-Agents verktygskedjor (toolchains), enskilda verktyg och skills/playbooks på ett enhetligt och repeterbart sätt.  
**Audience:** Granskningsagenter, kodningsagenter och utvecklare som designar, reviderar eller godkänner verktyg, loopar, prompts och `SKILL.md`-filer.  
**Read this first:** [`CURRENT_STATE.md`](CURRENT_STATE.md), [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md), [`DOC_STYLE.md`](DOC_STYLE.md), [`WP_SKILL_GUARDRAILS.md`](WP_SKILL_GUARDRAILS.md), [`../AGENTS.md`](../AGENTS.md).

## Glossary

| Term | Betydelse |
|------|-----------|
| **Toolchain (verktygskedja)** | Kombinationen av routing/intent-val, systeminstruktioner (`WP_TOOL_GUIDE` / `WP_DRIFT_TOOL_GUIDE`), en begränsad exekveringsloop (t.ex. `run_bounded_wp_tool_loop`, `run_bounded_file_tool_loop`, `run_bounded_page_review_loop`, `_run_fast_read_loop`, `_run_non_wp_read_loop`) samt dess budgetar, parallellism och svarsformatering. |
| **Verktyg (tool)** | En registrerad kapabilitet i `TOOL_REGISTRY` (`ToolSpec` i `skills/ecom_ops/wp_ops/tools/registry.py`; v3.0.0 baslinje: **80** registrerade verktyg) eller en motsvarande funktionsdeklaration i en chattloop, bestående av JSON-schema, validering, handler, `outcome`-formaterare och flaggor (`parallel_safe`, `untrusted_output`, `mutates_workspace`). |
| **Skill / Playbook** | Vägledande instruktionslager för agenten: **16** `skills/*/SKILL.md`, **23** `PLAYBOOK_TOPICS` i `skills/ecom_ops/wp_ops/playbooks.py` (`PLAYBOOKS`), `docs/WP_SKILL_GUARDRAILS.md`, `config/prompts.yaml` samt `skills/ecom_ops/wp_ops/tools/guides.py`. |
| **Fail-closed** | Säkerhetsprincip där avsaknad konfiguration, okänd sajt, otillräcklig RBAC-roll eller inaktiv live-grind alltid nekar/avbryter i stället för att falla tillbaka till en tillåtande eller simulerad körning. |
| **HITL (Human-in-the-Loop)** | Explicit mänsklig bekräftelse via serverbundna godkännandevägar (t.ex. `wpfile:stage:fe-...`, `wpreview:stage:wr-...`, `wpreview:push_draft:wr-...` eller dashboard/CLI med SHA-256-digest), aldrig via fritext som `"ja"` eller `"godkänn"`. |
| **Nonce-framing / Taint** | Skyddsmekanism som kapslar in `untrusted_output` (källkod, HTML, webbsökning, externa svar) i engångsavgränsare (`<<<UNTRUSTED_...>>>`) så att inbäddad text inte tolkas som instruktioner. |
| **Skuggverktyg** | Verktyg som nämns i en promptguide eller skill men saknas i loopens faktiska schema/whitelist, eller som existerar i flera loopar med motstridiga namn, scheman eller budgetregler. |
| **Paritet mellan ytor** | Att chattverktyg, CLI (`skills/ecom_ops/cli.py`), botkommandon och dashboard (`infrastructure/dashboard/`) anropar samma bakomliggande tjänstelager i stället för att duplicera affärslogik. |

---

## 1. De åtta kanoniska perspektiven (`P1`–`P8`)

Alla granskningar — oavsett om objektet är en **toolchain**, ett **enskilt verktyg** eller en **skill/playbook** — ska bedömas mot följande åtta perspektiv:

| ID | Perspektiv | Kärnfråga |
|----|------------|-----------|
| **P1** | **Generaliserbarhet, komponerbarhet & återanvändning** | Kan lösningen användas i nya butiker, marknader och situationer utan omskrivning? Är verktygen ortogonala byggblock (primitiver) med komponerbara utdata snarare än skräddarsydda mega-verktyg eller kundspecifik hårdkodning? |
| **P2** | **Verktygskontrakt, schema-tydlighet & LLM-ergonomi** | Är namn, JSON-scheman, `enum`-värden, beskrivningar och utdata entydiga för en LLM? Råder 100 % paritet mellan `TOOL_REGISTRY`, promptguider och handlers utan tyst ignorerade parametrar? |
| **P3** | **Upptäckbarhet, routing & kontextbudget** | Hittar modellen rätt verktyg semantiskt utan sköra regex-fängelser, skuggverktyg eller kontextfönster-explosion vid 80+ verktyg? Laddas `SKILL.md` och capability-guider selektivt (`focus_capabilities`, `render_wp_tool_guide`)? |
| **P4** | **Felhantering, självkorrigering & budgettålighet** | Ger fel strukturerad vägledning (`error_class`, `hint`, `recovery_tool`, `retryable`)? Redovisas trunkering och paginering öppet? Avslutar loopen deterministiskt vid budgetstopp, och är operationer idempotenta/återupptagbara? |
| **P5** | **Säkerhet, RBAC, HITL & fail-closed-garantier** | Är läsning och skrivning separerade? Är `parallel_safe`, `untrusted_output` (+ nonce-framing), `mutates_workspace`, noll-PII, SSRF-skydd, mock/live-grindar, hash-låst HITL och hemlighetsskrubbning korrekt implementerade? |
| **P6** | **Skill- & Playbook-arkitektur, frikoppling & dokumentationsdrift** | Följs progressiv laddning med tydliga triggers/non-triggers? Är instruktioner i `SKILL.md`, `playbooks.py`, `config/prompts.yaml`, `guides.py` och `WP_SKILL_GUARDRAILS.md` kopplade till runtime och fria från motsägelser? |
| **P7** | **Observerbarhet, UX-ärlighet & testbarhet** | Ger `outcome`-formatering och progress-händelser sanningsenlig feedback? Redovisas `mock`, `unknown`, `unavailable` och `not_run` ärligt? Spåras tokens/kostnad korrekt, och finns kontraktstester utan blindfläckar? |
| **P8** | **Livscykel, paritet mellan ytor & underhållbarhet** | Delar chatt, CLI, bot och dashboard samma sanningskälla (tjänsteskikt)? Finns tydliga deprecations-/migreringsvägar, och är modulstorlek samt cyklomatisk komplexitet hanterbara? |

---

## 2. Separata utvärderingskriterier per granskningsobjekt

Varje granskning ska explicit ange om objektet är **Toolchain**, **Enskilt verktyg** eller **Skill/Playbook** och tillämpa motsvarande kriterier nedan.

### 2.1 P1 — Generaliserbarhet, komponerbarhet & återanvändning

- **Toolchain (loopar/routing):**
  - Loopmekaniken är frikopplad från enskilda domäner (t.ex. WooCommerce-kassa eller en specifik SEO-marknad) och styr i stället via deklarativa metadata (`ToolSpec`, `capability_group`, `TOOL_CAPABILITIES`).
  - Mellansteg levererar strukturerade ID:n och tillstånd (`plan_id`, `research_ids`, `site_id`, fil-hashes) som nästa verktyg kan konsumera direkt.
  - Routing stöder nya sajter/marknader via konfiguration (`config/wp_sites.yaml`, `config/profile.yaml`, `config/shop_intel.yaml`) utan kodändring.
- **Enskilt verktyg:**
  - Följer primitivprincipen: ett tydligt ansvar med ortogonala argument och maskinläsbart JSON-utdata (`ok`, stabila nycklar, ID:n) som går att kedja.
  - Innehåller ingen hårdkodad kund-, varumärkes-, språk- eller landsspecifik logik (t.ex. låsta produkttyper, hårdkodade butiksslugs eller enbart SE/NO/DK-regler) där generisk konfiguration borde användas.
  - Undviker att bunta ihop orelaterade lägen (`create`, `verify`, `list`, `autopilot`) under ett enda mångtydigt verktyg om separata primitiver ger bättre komponerbarhet.
- **Skill / Playbook:**
  - Principer och arbetsflöden är formulerade som överförbara mönster (t.ex. *discover -> inspect -> plan -> verify -> HITL*) snarare än hårdkodade recept för en enskild kampanj eller produktkategori.
  - Domän- eller kundspecifika exempel är tydligt markerade som exempel och styrda av konfiguration/butiksprofil (`shop_intel` / `profile.yaml`).

### 2.2 P2 — Verktygskontrakt, schema-tydlighet & LLM-ergonomi

- **Toolchain (loopar/routing):**
  - Schemalistan som skickas till modellen (`WP_TOOL_SCHEMAS`, `FILE_TOOL_SCHEMAS`, `export_openai_tools(...)`, eller native/non-WP-scheman) matchar exakt de verktyg som dispatchern accepterar och som guiden beskriver.
  - Verktygspaketering och namngivning följer konsekvent prefix och semantik så modellen inte blandar ihop snarlika verktyg mellan olika loopar.
- **Enskilt verktyg:**
  - JSON-schemat använder strikta typer, tydliga `enum`, explicita `required`-fält, rimliga standardvärden och korta, informationsrika fältbeskrivningar (hög signal-till-brus-kvot).
  - **Noll tyst ignorerade parametrar:** varje egenskap i `schema["properties"]` läses, valideras och påverkar exekveringen (eller ger explicit valideringsfel).
  - Kontraktsparitet råder mellan `ToolSpec.schema`, `guides.py`, `ToolSpec.label`/`short_label`, handlerns argumentparsning och `ToolSpec.outcome`.
- **Skill / Playbook:**
  - Varje verktygsnamn, parameter och statusenum som nämns i `SKILL.md` eller `PLAYBOOKS` stämmer exakt överens med `TOOL_REGISTRY` och handlers.
  - Beskriver förväntad in- och utdata på ett sätt som minimerar gissningar (t.ex. formatkrav som `wr-[a-f0-9]{12}`, `bk-12hex`, `start_line`/`end_line`).

### 2.3 P3 — Upptäckbarhet, routing & kontextbudget

- **Toolchain (loopar/routing):**
  - Valet av loop och verktygsgrupp sker i första hand via semantisk routing, `capability_group` eller explicit kommando, utan sköra regex-fängelser som felklassar naturligt språk eller blockerar legitima tvärdomänfrågor.
  - Inga **skuggverktyg** förekommer: varje verktyg som modellen uppmuntras att anropa finns i den aktiva loopens schemalista, och inget verktyg faller tyst mellan loopar.
  - Kontextbudgeten skyddas vid skalning (80+ verktyg) genom capability-scoping (`focus_capabilities`, `render_wp_tool_guide`, `export_openai_tools`) och villkorlig promptinjektion i stället för att skicka hela katalogen i varje tur.
- **Enskilt verktyg:**
  - Verktygets `label` och schemabeskrivning gör det tydligt *när* det ska väljas och *när* ett annat verktyg ska användas i stället (disambiguering mot grannverktyg).
  - Svarets nyttolast är koncis och respekterar loopens resultat- och totalbudget (`WP_TOOL_MAX_RESULT_BYTES` / `FILE_LOOP_MAX_RESULT_BYTES`) utan onödigt brus som äter upp historikfönstret.
- **Skill / Playbook:**
  - `SKILL.md` och `playbooks.py` har en explicit runtime-koppling (laddas dynamiskt via intent/topic/verktyg som `wp_playbook` eller `format_playbook_hints`) snarare än att ligga som passiva filer i repot.
  - Har tydlig metadata/triggers/non-triggers så rätt skill laddas utan att belasta irrelevanta chatturer.

### 2.4 P4 — Felhantering, självkorrigering & budgettålighet

- **Toolchain (loopar/routing):**
  - Loopen injicerar recovery-vägledning från verktygssvar (`error_class`, `hint`, `recovery_tool`), har streak-detektion (t.ex. `same_tool_streak` / strategy-shift hints) och stöder kontrollerade fortsättningsknuffar (`FILE_LOOP_MAX_CONTINUATION_NUDGES`).
  - Vid budget- eller tidsgräns (`WP_TOOL_MAX_CALLS`, `FILE_LOOP_MAX_CALLS`, `FILE_LOOP_MAX_READS`, `FILE_LOOP_MAX_SECONDS`, wall-clock cap) avslutar loopen deterministiskt med en begriplig sammanfattning och återupptagbar checkpoint (`pending_wp_task`, `stop_reason`, `completed_tools`), inte en krasch eller tyst avhugget svar.
- **Enskilt verktyg:**
  - Fel använder standardiserat kontrakt (`error_payload` / `safe_failure`) med giltig `error_class` (`RECOVERY_ERROR_CLASSES` m.fl.), konkret `hint`, `recovery_tool` där ett nästa steg finns och `retryable`-indikation när återförsök är meningsfullt.
  - Trunkering och paginering är helt transparenta (`truncated: true`, `next_offset`, `total`, `returned`, `clipped`/`capped`) så modellen kan fortsätta läsa riktat (`start_line`/`end_line`, `offset`/`limit`) utan att tro att listan eller filen är komplett.
  - Skrivande/arbetsyteverktyg är idempotenta eller skyddade mot dubblettkörning (t.ex. hash-/revisionkontroll eller tydligt svar om redan utförd ändring).
- **Skill / Playbook:**
  - Innehåller explicita återhämtningsmönster för vanliga fel (t.ex. saknad fil i child theme -> `wp_workspace_copy_from_parent`, tom produktsökning -> kortare tokens i `wp_list_products`, `Unavailable` sandbox -> ärlig rapport).

### 2.5 P5 — Säkerhet, RBAC, HITL & fail-closed-garantier

- **Toolchain (loopar/routing):**
  - Strikt read/write-separation: i läs- eller pre-clarify-läge (`read_only_only=True`) filtreras alla muterande/plan-skrivande verktyg bort på schema- och dispatchnivå (`export_openai_tools(..., read_only_only=True)`).
  - Parallell exekvering (`ThreadPoolExecutor`) tillåts enbart för verktyg där `ToolSpec.parallel_safe=True` är verifierat korrekt.
  - All `untrusted_output` kapslas in med nonce-framing innan den når modellens kontext; modellens textström filtreras genom `_SafeTextStream` / taggstrippning så att råa `<tool_call>`- eller `<clarify>`-taggar inte läcker.
- **Enskilt verktyg:**
  - Korrekt klassificering i `ToolSpec`: `mutates_workspace`, `parallel_safe`, `untrusted_output`, `requires_site`, `plan_kind`. Ett verktyg med sidoeffekt eller extern/fil-I/O får aldrig felmärkas som `parallel_safe=True` utan bevisad trådsäker läskaraktär, och externa/källkodsverktyg ska ha `untrusted_output=True`.
  - Enforcar RBAC (`actor`), `site_id`-bindning (inga råa hosts, godtyckliga filsökvägar eller blockerade vägar som `/checkout`, `/wp-admin`), SSRF-vakt, noll-PII-regler, hemlighetsskrubbning och process-env-skyddade mock/live-grindar (`AZOM_USE_MOCK`, `PROTECTED_OVERLAY_KEYS`, kill-switches).
  - Muteringar skapar endast förhandsgransknings- eller arbetsytelåsta planer (`fe-*`, `wr-*`, `plu-*`, `pau-*`, `plr-*`, `seom-*`, `seol-*`) med `executed: false` och SHA-256-digest; aldrig direkt produktionsskrivning eller fritext-godkännande.
- **Skill / Playbook:**
  - Speglar säkerhets- och HITL-grindar utan att någonsin ge sken av att en skill eller playbook ger behörighet eller kan kringgå `WP_SKILL_GUARDRAILS.md`.
  - Påminner explicit om `untrusted_output`, noll-PII, 3p-plugin-gränser (`read_only_extend_via_site_plugin`) och stängda produktionsvägar (`BackupNotVerified`, `RestoreNotInMvp`).

### 2.6 P6 — Skill- & Playbook-arkitektur, frikoppling & dokumentationsdrift

- **Toolchain (loopar/routing):**
  - Looparnas systemprompt (`config/prompts.yaml`, `CHAT_RUNTIME_POLICY`, `guides.py`, `playbooks.py`) använder progressiv laddning: statiskt prefix för prompt-caching följt av villkorliga moduler beroende på aktiv sajt, mock/live-status och efterfrågad kapabilitet.
  - Undviker att duplicera stora instruktionsblock mellan `prompts.yaml`, `guides.py` och `playbooks.py`.
- **Enskilt verktyg:**
  - Verktygets beteende, begränsningar och flaggor i koden matchar beskrivningarna i `guides.py`, `WP_SKILL_GUARDRAILS.md` och respektive `SKILL.md` / domändokumentation.
- **Skill / Playbook:**
  - Tydlig ansvarsfördelning mellan:
    - `skills/*/SKILL.md` (roll, triggers/non-triggers, principer, gränsdragning),
    - `playbooks.py` (kompakt runtime-vägledning per `topic`),
    - `guides.py` (exakt verktygslista + parametrar för aktuell loop),
    - `WP_SKILL_GUARDRAILS.md` (delade hårda säkerhets- och budgetregler),
    - `config/prompts.yaml` (versionerad systemröst och kärnpolicy).
  - **Ingen dokumentationsdrift:** samma budgettal, verktygsnamn, antal verktyg/topics och gate-regler gäller i kod och docs; inga motstridiga regler eller föråldrade referenser.

### 2.7 P7 — Observerbarhet, UX-ärlighet & testbarhet

- **Toolchain (loopar/routing):**
  - Avger strukturerade `ProgressEvent` med `batch_id`, `batch_size`, `retry_count` och tydliga statusuppdateringar till användaren (t.ex. `LiveStatusBoard`) utan falska "klar"-signaler.
  - Spårar exakta tokenantal (`prompt_tokens`, `completion_tokens`, `total_tokens`), verktygskostnad (`cost_usd`), körtid (`tool_seconds`) och `stop_reason` i `ToolLoopResult` och telemetri utan att logga hemligheter eller råa argumentkroppar.
- **Enskilt verktyg:**
  - Returnerar ärliga statusvärden (`mock`, `unknown`, `unavailable`, `not_run`, `static_precheck`, `simulated`) och låtsas aldrig att ett test eller live-anrop passerade om det inte faktiskt kördes.
  - Har beskrivande `label`, `short_label` och `outcome`-formaterare i `TOOL_REGISTRY` som ger begriplig användaråterkoppling (t.ex. antal träffar, `(avkortad)`, `plan_id`).
  - Täcks av isolerade enhets- och kontraktstester (mock-först, schema-paritet, felklasser, RBAC, trunkering).
- **Skill / Playbook:**
  - Innehåller tydliga regler för ärlig återrapportering (t.ex. separation mellan `database`, `source_file` och `rendered_dom` samt förbud mot att presentera mock/static som live-bevis).
  - Har tester som verifierar att `PLAYBOOK_TOPICS`, `guides.py` och `SKILL.md`-referenser inte driver isär.

### 2.8 P8 — Livscykel, paritet mellan ytor & underhållbarhet

- **Toolchain (loopar/routing):**
  - Samma tjänstelager och policyer används oavsett om användaren kommer via chatt (Telegram/Messenger), CLI eller dashboard; inga avvikande skuggimplementationer för samma uppgift.
  - Tydlig uppdelning mellan looporkestrering, state/checkpointing och verktygshandlers (låg koppling, inga monolitiska 3000-radersfiler som är svåra att ändra säkert).
- **Enskilt verktyg:**
  - Delegat till delad tjänst (`skills/ecom_ops/seo/`, `shop_intel/`, `wp_ops/`, `research/`, `actions/`) snarare än duplicerad affärslogik i `tools/*.py`, `cli.py`, `bot/*_handlers.py` och `infrastructure/dashboard/`.
  - Vid ändringar eller ersättning finns bakåtkompatibel hantering eller en dokumenterad deprecation- och migreringsväg.
- **Skill / Playbook:**
  - Skills och playbooks följer dokumentationshygien (`docs/DOC_STYLE.md`, `docs/README.md`, versionssynk med `config/prompts.yaml`), har tydlig ägarskapskedja och kan pensioneras/slås samman utan att lämna döda kopplingar i kod eller docs.

---

## 3. Poängskala `1–5` med observerbara ankare

Varje perspektiv (`P1`–`P8`) poängsätts på en heltalskala från `1` till `5` utifrån verifierad kod- och dokumentevidence (`file:line`). Använd tabellen nedan för att säkerställa att alla granskare bedömer identiskt.

### 3.1 Övergripande skala

| Poäng | Nivå | Definition | Beslutsregel |
|------:|------|------------|--------------|
| **1** | **Kritisk brist** | Systematiskt fel, säkerhetslucka, trasigt kontrakt, tyst datakorruption/lögner eller blockerat flöde. | Utlöser alltid minst `P0` eller `P1`-fynd. Blockerar Go i Release Gate. |
| **2** | **Svag / skör** | Fungerar i glada fall men brister vid nya indata, edge cases, felåterhämtning, skalning eller paritet. | Kräver åtgärdsplan (`P1`/`P2`) före bred återanvändning. |
| **3** | **Funktionell men begränsad** | Uppfyller nuvarande Azom-behov med acceptabel säkerhet, men har tydliga begränsningar i generaliserbarhet, ergonomi eller driftssynk. | Kan gå i produktion/drift om inga `P0`/`P1`-luckor finns, men bör förbättras. |
| **4** | **Stark / återanvändbar** | Välstrukturerad, konfigurerbar, ärlig felhantering, testad och konsekvent över ytor med endast mindre förbättringspunkter. | Godkänd standard för nya funktioner och mall-instansiering. |
| **5** | **Referensnivå** | Deklarativ sanningskälla, full schema/guide/handler-paritet, noll kundhårdkodning, utmärkt självkorrigering, fail-closed och komplett testtäckning. | Guldstandard att kopiera i nya moduler (t.ex. deklarativ `TOOL_REGISTRY`-arkitektur). |

### 3.2 Observerbara ankare per perspektiv (`1` / `3` / `5`)

*Mellanliggande poäng (`2` och `4`) används när kriterier delvis uppfylls mellan två ankare (t.ex. `2` = bättre än kritisk brist men tydligt skör i produktion; `4` = uppfyller i stort sett referensnivå men med mindre luckor).*

| Perspektiv | `1` = Kritisk brist | `3` = Funktionell men begränsad | `5` = Referensnivå |
|------------|---------------------|----------------------------------|--------------------|
| **P1** | Tung kund-/marknadshårdkodning i kärnlogik, eller icke-komponerbara monolitverktyg som inte går att återanvända i en ny butik. | Fungerar för nuvarande butik/nordiska fall men har blandade kundantaganden eller stora "allt-i-ett"-lägen. | Rena, ortogonala primitiver; all butik-/marknadslogik ligger i konfiguration (`config/*.yaml`), lätt att återanvända för valfri Woo-butik. |
| **P2** | Parametrar i schemat ignoreras tyst, saknade verktyg i handler eller svårförståeliga/tvetydiga scheman som lurar modellen. | Korrekt dispatch för normalfall, men ojämn guide-paritet, breda `str`-typer i stället för `enum` eller överlastade mode-parametrar. | 100 % automatiskt deriverade scheman/etiketter (`TOOL_REGISTRY`), strikta typer/enums, varje parameter validerad och beskriven utan brus. |
| **P3** | Sköra regex-regler blockerar rätt verktyg, skuggverktyg skickas till LLM, eller samtliga 80+ verktyg och guider dumpas ovillkorligt i kontexten. | Capability-scoping finns delvis men vissa loopar saknar filtrering, eller `SKILL.md` laddas inte alls i runtime. | Semantisk routing + dynamisk `render_wp_tool_guide` / `export_openai_tools` + aktiv runtime-laddning av skills; minimal kontextkostnad. |
| **P4** | Verktyg kraschar eller returnerar naket `False`, trunkerar tyst utan markör, eller loopen fastnar i ändlösa loopar utan budgetstopp. | Standardiserad `error_class` finns för många fel men `recovery_tool`/`hint`/`retryable` saknas fläckvis; budgetstopp ger grundläggande svar. | Konsekvent `error_class` + `hint` + `recovery_tool` + `retryable`, full trunkering/pagineringsmetadata, streak-brytare och återupptagbar checkpoint. |
| **P5** | Muterande/externa verktyg saknar RBAC/HITL eller är märkta `parallel_safe=True`; oskyddad `untrusted_output`; SSRF-, PII- eller live-läcka. | Grundläggande RBAC och fail-closed-grindar finns, men enstaka verktyg saknar `untrusted_output`-flagga eller har inkonsekvent validering. | Full read/write-separation (`read_only_only`), verifierade `ToolSpec`-flaggor, nonce-framing, hash-låst HITL, noll-PII, SSRF-vakt och process-env-grindar. |
| **P6** | `SKILL.md`, `playbooks.py`, `guides.py` och `prompts.yaml` motsäger varandra om regler, verktygsnamn eller budgetar. | Överlapp finns mellan docs och runtime, och vissa `SKILL.md` är passiva, men inga direkt farliga instruktionskonflikter. | Tydlig icke-överlappande lagerindelning, runtime-kopplade playbooks/skills, verifierad synk med kod och `WP_SKILL_GUARDRAILS.md`. |
| **P7** | Simulerade/mockade/otillgängliga körningar rapporteras som `passed`/`ok`; avsaknad av tester på nyckelkontrakt eller hemligheter i loggar/telemetri. | Ärliga statusfält finns i huvudflödet och unit-tester finns, men `outcome`-texter eller kontraktstester har blinda fläckar. | Konsekvent ärlighet (`mock`/`unavailable`/`not_run`), rika `outcome`-etiketter, ren token/kostnadstelemetri och heltäckande kontraktstester. |
| **P8** | Samma affärslogik är kopierad 3–4 gånger mellan chatt, CLI, bot och dashboard med olika beteende och oöverskådliga jättefiler. | Delar kärntjänster på flera ställen men vissa handlers har egen logik eller saknar deprecationsplan; vissa moduler är stora. | En enda sanningskälla i tjänsteskiktet för alla ytor, små sammanhållna moduler och tydlig livscykel/deprecation-hantering. |

### 3.3 Sammanvägningsregel

- Beräkna medelpoäng över `P1`–`P8` för översikt, men **redovisa alltid lägsta enskilda perspektivpoäng** och eventuella `P0`-fynd.
- Ett genomsnitt på `4.2` döljer inte en `1` eller `2` i `P5` (Säkerhet) eller `P4` (Felhantering): lägsta poäng styr Release Gate-utfallet.

---

## 4. Prioriteringsmodell (`P0`–`P3`, Insats & Hävstång)

Varje fynd i en granskning klassificeras med **Allvarlighetsgrad**, **Insats** och **Hävstångspoäng** så att teamet åtgärdar rätt saker först.

### 4.1 Allvarlighetsgrad (`P0`–`P3`)

| Nivå | Namn | Definition | Exempel | Hanteringsregel |
|------|------|------------|---------|-----------------|
| **P0** | **Kritisk / Blockerare** | Säkerhets- eller integritetsbrist: möjlighet till tyst skrivning/sändning, trasig HITL/RBAC, läckt PII/hemlighet, SSRF-risk, felklassad `parallel_safe=True` på muterande verktyg, eller falsk grön signal på otestad/misslyckad åtgärd. | Verktyg muterar state utan `WP_OPS_ADMIN` eller SHA-256-lås; `backup` eller `sandbox` rapporteras `ok` trots `unavailable`. | **Stoppa/åtgärda omedelbart** före vidare drift eller release. |
| **P1** | **Hög** | Bryter kärnfunktionalitet, LLM-tillförlitlighet eller paritet: skuggverktyg mellan loop och guide, tyst ignorerade parametrar, trasig recovery-loop, skört regex-fängelse som stoppar legitima ärenden, eller allvarlig kontextbudget-spill. | Verktyg nämns i `WP_DRIFT_TOOL_GUIDE` men saknas i `WP_TOOL_SCHEMAS`; budgetstopp returnerar tomt svar i stället för sammanfattning. | **Åtgärda i närtid** (samma/nästa sprint); villkorar Go. |
| **P2** | **Medel** | Försämrar generaliserbarhet, ergonomi eller underhållbarhet utan akut haveri: kund-/nordisk hårdkodning, mega-verktyg med 4+ lägen, duplicerad logik mellan chatt/CLI, eller passiv `SKILL.md` med lätt dokumentdrift. | `SearchProfile` hårdkodar enskilda varumärken; icke-kritiskt verktyg saknar `recovery_tool` eller har otydlig beskrivning. | **Planera in** vid refaktorering eller före ny kundinstansiering. |
| **P3** | **Låg** | Kosmetik, mindre dokumentationsputs, namngivningskonsekvens eller marginaloptimering utan funktions- eller säkerhetspåverkan. | Mindre inkonsekvens i `short_label`, saknad svensk översättning i en lågfrekvent `outcome`-sträng. | **Åtgärda opportunistiskt** när filen ändå rörs. |

### 4.2 Insats (`S` / `M` / `L`)

| Kod | Tidsuppskattning | Omfattning |
|-----|-------------------|------------|
| **S** | **< 1 dag** | Avgränsad ändring i en eller ett fåtal filer (t.ex. schema-beskrivning, `ToolSpec`-flagga, `guides.py`-synk, saknad `hint`/`recovery_tool`, enhetstest). |
| **M** | **1–3 dagar** | Refaktorering inom en domän eller loop (t.ex. dela ett mega-verktyg till primitiver, flytta kundkonfig till YAML, konsolidera duplicerad logik mellan bot och CLI). |
| **L** | **> 3 dagar** | Arkitekturellt lyft över flera moduler och ytor (t.ex. ny gemensam tool-loop-motor, ombyggnad av intent-routing från regex till semantisk klassificering, omstrukturering av `chat_agent.py`). |

### 4.3 Hävstångs- och påverkansheuristik

För att rangordna fynd inom samma allvarlighetsgrad används tre enkla faktorer (1–3 poäng per faktor, summa `3–9`):

1. **Räckvidd (1–3):** Hur många loopar, ytor (chatt/CLI/bot/dashboard) eller framtida kundinstanser påverkas? (`1` = enstaka verktyg, `2` = en hel domän/loop, `3` = delad kärninfrastruktur / alla framtida kunder).
2. **Frekvens (1–3):** Hur ofta triggas felet i normal drift? (`1` = sällsynt edge case, `2` = regelbundet i specifik domän, `3` = varje konversation / varje WP-tur).
3. **Risk-/kostnadsreduktion (1–3):** Hur mycket säkerhetsrisk, felaktiga LLM-loopar eller token-/kontextkostnad försvinner? (`1` = låg, `2` = tydlig, `3` = dramatisk).

**Prioriteringsmatris (beslutsstöd):**
- **Högst prio (Snabba vinster):** `P0`/`P1` + Insats `S` + Hävstång `>= 6` -> Gör direkt.
- **Strategisk investering:** `P0`/`P1` + Insats `M`/`L` + Hävstång `>= 7` -> Planera som dedikerat delprojekt.
- **Taktisk hygien:** `P2` + Insats `S` -> Baka in i pågående arbete.
- **Backlog / Dokumentera:** `P2`/`P3` + Insats `L` + Hävstång `<= 5` -> Dokumentera som känd skuld, undvik överarbete.

---

## 5. Katalog över vanliga Anti-patterns

Använd dessa standardiserade ID:n (`AP-01` till `AP-11`) i granskningsrapporter för att snabbt kategorisera återkommande strukturella problem.

| ID | Anti-pattern | Primära perspektiv | Symptom i kod eller beteende | Konsekvens | Rekommenderad motåtgärd |
|----|--------------|--------------------|------------------------------|------------|-------------------------|
| **AP-01** | **Regex-fängelse** | `P3`, `P1` | Stora, sköra regex-mönster (`*_INTENT_RE`) i `bot/` styr hårt vilken loop eller pre-fetch som körs, eller blockerar normala frågor från att nå verktyg. | Falska positiver triggar tung kontext/fel loop; falska negativer gör att agenten påstår att den saknar verktyg. | Ersätt eller komplettera med semantisk routing/capability-klassificering, tydliga fallback-vägar och strikt avgränsade regex endast för explicita kommandon. |
| **AP-02** | **Mega-verktyg med många lägen** | `P1`, `P2` | Ett enda verktyg tar 8–15 parametrar och en `mode`-/`scope`-parameter (t.ex. 4–10 helt olika operationer i samma handler) med villkorligt obligatoriska fält. | LLM väljer fel kombination av parametrar; svårare att sätta exakta `parallel_safe`, `read_budget` och `outcome`-etiketter. | Dela upp i små, ortogonala primitiver med ett tydligt syfte per `ToolSpec`, alternativt strikt validerade sub-scheman. |
| **AP-03** | **Guide/Registry-drift** | `P2`, `P6` | `TOOL_REGISTRY` säger en sak (parametrar, namn, flaggor), `guides.py` säger en annan, och `WP_SKILL_GUARDRAILS.md` eller `prompts.yaml` anger andra gränser eller verktygsantal. | Modellen anropar verktyg med fel parametrar, missförstår budgetar eller tvingas till upprepade retry-rundor. | Ha en enda sanningskälla (`TOOL_REGISTRY` + `types.py`), generera/testa guider och antal dynamiskt samt verifiera paritet i CI. |
| **AP-04** | **Skuggverktyg mellan loopar** | `P3`, `P2` | Ett verktyg beskrivs i guiden för Loop A men finns bara i Loop B:s scheman, eller finns i både `_run_non_wp_read_loop` och `run_bounded_file_tool_loop` med olika kontrakt. | Modellen försöker anropa otillgängliga verktyg (bortkastade varv) eller får olika svar beroende på vilken loop som råkade väljas. | Derivera både promptguide och schema-export från samma loop-specifika urval (`WP_TOOL_NAMES`, `ALL_FILE_TOOLS`, `export_openai_tools`). |
| **AP-05** | **Död `SKILL.md` utan runtime-koppling** | `P6`, `P3` | En utförlig `skills/*/SKILL.md` skrivs för ett område, men ingen router, prompt eller verktyg (`playbooks.py` / `format_playbook_hints`) laddar den i runtime — den upprepas i stället delvis i `prompts.yaml`. | Kunskap når aldrig produktionsmodellen; dokumentationen blir snabbt inaktuell. | Koppla varje aktiv skill till antingen explicit laddning i runtime/playbook-väljaren eller dokumentera den tydligt som ren kodningsagent-instruktion (`Audience`). |
| **AP-06** | **Tyst trunkering / tysta parametrar** | `P4`, `P2` | Listor eller filer klipps vid t.ex. 20 rader eller 8 KiB utan `truncated: true` och pagineringscursor; eller schema-parametrar tas emot i `arguments` utan att handlern använder dem. | Agenten drar felaktiga slutsatser ("filen slutar där", "inga fler produkter finns") eller tror att en filtrering fungerade trots att den ignorerades. | Returnera alltid `truncated`, `total`/`returned` och `next_offset`/`start_line`; validera att alla definierade schemaparametrar används eller ta bort dem. |
| **AP-07** | **Kundhårdkodning** | `P1`, `P8` | Domännamn, butiksspecifika varumärken/produktkategorier (t.ex. CarPlay/Volvo/BMW), nordiska språkregex eller hårdkodade URL-mönster (`PRODUCT_LINK_PATH_RE`) ligger inne i generisk verktygskod. | Verktygskedjan slutar fungera eller ger irrelevanta sökprofiler när mallen instansieras för en ny kund/bransch/marknad. | Flytta butiks-, marknads- och domänprofiler till `config/profile.yaml`, `config/*.yaml` eller `shop_intel`-dossiér med neutrala fallback-standarder. |
| **AP-08** | **Kontextfönster-explosion** | `P3`, `P7` | Hela verktygsguiden för 80+ verktyg, långa JSON-scheman, fullständiga playbooks och stora `SHOP_INTEL_CONTEXT`-block injiceras alltid i varje chattur oavsett uppgift. | Hög latens, onödig tokenkostnad, utspädd uppmärksamhet och sämre precision vid verktygsval. | Använd `focus_capabilities`, `render_wp_tool_guide(...)`, progressiv skill-laddning och kompakta, syftesstyrda kontextinjektioner. |
| **AP-09** | **Optimistisk status / falsk grön signal** | `P7`, `P5` | Ett verktyg returnerar `ok: true` eller `"passed"` trots att körningen var mockad, en binär saknades (`unavailable`), endast statisk förkontroll kördes (`static_precheck`) eller inget verifierades. | Operatörer och agenter litar på skenbara bevis och tror att en ändring är testad i live-miljö när den inte är det. | Respektera strikta statustokens (`mock`, `unavailable`, `not_run`, `static_precheck`, `unknown`) och håll isär `database`, `source_file` och `rendered_dom`. |
| **AP-10** | **Splittrad sanningskälla mellan ytor** | `P8`, `P6` | Affärslogik, RBAC-regler eller filtrering implementeras separat i `wp_ops/tools/*.py`, `cli.py`, `bot/*_handlers.py` och `infrastructure/dashboard/*_routes.py`. | Ytorna börjar bete sig olika över tid; buggfixar landar bara på en yta och säkerhetsgrindar riskerar att missas. | Placera all domänlogik och gate-kontroll i ett delat tjänsteskikt; låt chattverktyg, CLI, bot och dashboard vara tunna adaptrar. |
| **AP-11** | **Felmärkt sidoeffekt eller opålitlig data** | `P5`, `P4` | Ett verktyg som skriver till arbetsyta/DB eller gör icke-trådsäkra anrop är märkt `parallel_safe=True`; eller ett verktyg som läser extern/användarstyrd text saknar `untrusted_output=True` + nonce-framing. | Race conditions vid parallell batchning eller prompt-injektion via filinnehåll, webbsidor eller HTML. | Revidera `ToolSpec`-flaggor strikt i `registry.py`, tvinga seriell exekvering för muterande/statiska skrivningar och rama in all extern/fil-data. |

---

## 6. Release Gates (Go / No-Go-checklista)

Inga nya eller väsentligt refaktorerade verktyg, loopar eller skills får tas i drift (Go) förrän samtliga tillämpliga grindar nedan är gröna.

### 6.1 Checklista

1. **Kontrakt & schema-paritet (`P1`, `P2`):**
   - [ ] Verktyget har ett avgränsat, ortogonalt syfte (inget onödigt mega-verktyg) och frikopplat kund-/marknadsstöd via config.
   - [ ] Registrerat i `TOOL_REGISTRY` (eller loopens kanoniska schema-källa) med strikt JSON-schema, giltiga `enum`/regex och **noll** tyst ignorerade parametrar.
   - [ ] 100 % paritet verifierad mellan schema, handler, `guides.py` och `outcome`-formatering.
2. **Routing & kontextbudget (`P3`):**
   - [ ] Inga skuggverktyg mellan loopar eller guider; verktyget ingår i rätt `capability_group` och respekterar `focus_capabilities` / `render_wp_tool_guide`.
   - [ ] Verktygsanrop kan väljas semantiskt utan nytt skört regex-tvång i `bot/`.
3. **Felhantering & budgettålighet (`P4`):**
   - [ ] Alla fel returnerar strukturerat payload (`error_class`, konkret `hint`, `recovery_tool` vid behov, samt `retryable` där tillämpligt).
   - [ ] Trunkering/paginering signaleras explicit (`truncated`, cursor/offset, total/returned).
   - [ ] Loopar hanterar budgetslut deterministiskt (sammanfattning + eventuell checkpoint) och skrivningar är idempotenta.
4. **Säkerhet, RBAC & fail-closed (`P5`):**
   - [ ] `parallel_safe`, `mutates_workspace`, `untrusted_output` och `requires_site` är verifierade; läs-läge (`read_only_only=True`) exkluderar alla skrivningar/planer.
   - [ ] RBAC-roll, `site_id`-bindning, noll-PII, SSRF-skydd, hemlighetsskrubbning och process-env-skyddade mock/live-grindar (`AZOM_USE_MOCK`, kill-switches) är på plats.
   - [ ] Muterande/externa åtgärder skapar enbart preview-planer med SHA-256-digest + explicit HITL-godkännande (aldrig fritext-godkännande eller direkt prod-skrivning).
5. **Skill, playbook & docs-synk (`P6`):**
   - [ ] `SKILL.md`, `playbooks.py`, `guides.py`, `config/prompts.yaml` och `WP_SKILL_GUARDRAILS.md` stämmer överens utan motsägelsefulla regler.
   - [ ] Ny/ändrad dokumentation följer `docs/DOC_STYLE.md` och uppdaterar relevanta index i `docs/`.
6. **Observerbarhet & tester (`P7`):**
   - [ ] Statusvärden (`mock`, `unknown`, `unavailable`, `not_run`) är ärliga; `ProgressEvent` och `outcome` ger begriplig feedback.
   - [ ] Kontrakts- och enhetstester i mock-läge täcker lyckat flöde, ogiltiga argument, RBAC-nekande, trunkering och budgetgräns (och hela `pytest`-sviten + `ruff` passerar).
7. **Paritet & underhållbarhet (`P8`):**
   - [ ] Affärslogiken bor i ett delat tjänsteskikt som återanvänds över chatt, CLI, bot och dashboard utan duplicering.

### 6.2 Go / Conditional Go / No-Go-beslut

| Utfall | Villkor |
|--------|---------|
| **GO** | `0` st `P0`-fynd, `0` st `P1`-fynd, alla säkerhetsgrindar (`P5`) gröna och lägsta perspektivpoäng `>= 3` (helst `>= 4` för ny kod). |
| **CONDITIONAL GO** | `0` st `P0`-fynd och lägsta perspektivpoäng `>= 3`, men `P1`-fynd finns dokumenterade med ägare, konkret åtgärdsplan och blockerande datum före live-aktivering. |
| **NO-GO** | Minst ett `P0`-fynd, någon perspektivpoäng `<= 2` i `P4`/`P5`, bruten schema/handler-paritet eller avsaknad av mock-kontraktstester. |

---

## 7. Återanvändbar Review Card-mall

Kopiera mallen nedan vid varje domän-, verktygs-, toolchain- eller skill-granskning. Fyll endast i verifierade `file:line`-referenser och faktiska test-/kodobservationer.

```markdown
# Review Card: <Namn på toolchain / verktyg / skill>

- **Objekttyp:** `Toolchain` | `Enskilt verktyg` | `Skill / Playbook`
- **Scope / Sökvägar:** `<t.ex. skills/ecom_ops/wp_ops/tools/foo.py:L1-L240>`
- **Granskare:** `<namn/agent-id>`
- **Datum:** `<YYYY-MM-DD>`
- **Sammanvägt utfall:** `GO` | `CONDITIONAL GO` | `NO-GO`
- **Poängsammanfattning:** Medel `<X.X>/5` · Lägsta poäng `<N>/5 (P?)` · Fynd: `<# P0 / # P1 / # P2 / # P3>`

## Poängmatris (`P1`–`P8`)

| Perspektiv | Poäng (1–5) | Högsta fynd | Kort motivering + evidens (`file:line`) |
|------------|------------:|-------------|----------------------------------------|
| `P1` Generaliserbarhet & komponerbarhet | | | |
| `P2` Kontrakt, schema & LLM-ergonomi | | | |
| `P3` Upptäckbarhet, routing & kontextbudget | | | |
| `P4` Felhantering, självkorrigering & budget | | | |
| `P5` Säkerhet, RBAC, HITL & fail-closed | | | |
| `P6` Skill/Playbook & dokumentationsdrift | | | |
| `P7` Observerbarhet, UX-ärlighet & tester | | | |
| `P8` Livscykel, paritet mellan ytor & underhåll | | | |

## Verifierade fynd

| ID | Perspektiv | Prio | Insats | Hävstång (3–9) | Anti-pattern | Evidens (`file:line`) | Beskrivning & rekommenderad åtgärd |
|----|------------|------|--------|----------------|--------------|-----------------------|------------------------------------|
| F-01 | `P?` | `P0–P3` | `S/M/L` | | `AP-??` / `-` | `path/to/file.py:L10-L25` | <Konkret problem + exakt åtgärd> |

## Release Gate & styrkor

- **Styrkor att behålla:** <Lista mönster som håller nivå 4–5 och bör återanvändas>
- **Blockerare före live/mall-instansiering:** <Lista P0/P1-krav eller "Inga">
- **Verifieringssteg efter åtgärd:** <Specifika tester/kommandon eller paritetskontroller som ska passera>
```
