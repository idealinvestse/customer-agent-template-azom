# Funktioner — så fungerar AzomOps (v3.0.0)

**Purpose:** Berätta vad paket **3.0.0** gör, hur delarna sitter ihop i vardagen och var de mänskliga spärrarna går. Det här är produktguiden på svenska. Tekniska detaljer finns i [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md), och driftprocedurer ligger i [`PILOT_OPS.md`](PILOT_OPS.md) samt [`runbooks/README.md`](runbooks/README.md).  
**Audience:** Oscar, Jonatan och alla som öppnar repot på GitHub. Coding agents ska fortfarande börja i [`CURRENT_STATE.md`](CURRENT_STATE.md).  
**Read this first:** [`../README.md`](../README.md), sedan [`CURRENT_STATE.md`](CURRENT_STATE.md) om något här och koden verkar olika.

---

## Ordlista

| Term | Betydelse |
|------|-----------|
| **En kund (Single-tenant)** | En installation, en butik (`azom`). Ingen gemensam SaaS-kontrollpanel för flera kunder. |
| **HITL** | Human-in-the-loop. Kundmejl, kampanjändring, SEO-skrivning och fildeploy väntar alltid på ett explicit godkännande. |
| **★ / suggest-approve** | Systemet flaggar att ett ärende ser säkert ut (`order_status`, `shipping`). Flaggan skickar inget. |
| **Fail-closed** | I drift (`AZOM_USE_MOCK=0`) nekar tom Messenger- eller Telegram-lista alla. Saknade nycklar eller osäkrad staging stoppar körning. |
| **Mock** | `AZOM_USE_MOCK=1` eller `--mock`. Lokalt arbete mot syntetisk data utan riktiga nätanrop. |
| **Null-send** | `AZOM_NULL_SEND=1` eller `--null-send`. Kundmejl vägras, och poll skriver vad auto-send *skulle* ha gjort. |
| **Shadow Live Ledger** | Skugglogg i `cases.db` under null-send som Oscar granskar via `cases shadow-report`. |
| **FU9** | Att koppla auto-send till poll. Rälsen finns i `auto_send.py`, men kopplingen är **inte** inkopplad. |
| **Change Vault** | Hash-låst före/efter-snapshot i `azom-ops-bridge` och `wp_change_ledger.sqlite3` som möjliggör enskild rollback och batch-rollback (`seob-*`). |
| **4-stegs staging-kopia** | Obligatorisk kedja (`StagingPromotionService`): `Sandlåda -> Staging-kopia -> Mänsklig kontroll -> Produktion`. |
| **SEO Studio** | Verktygslåda och dashboard (`/seo`) för teknisk SEO, SE/NO/DK-paritet, GSC-läsning, batch-fixar och nordiska white-hat-länkpaket (`seol-*`). |
| **Webshop Intelligence (`shop_intel`)** | Automatisk, PII-fri inlärning av butikens 7 domäner, säkerhetspoäng och avvikelsekontroll (`/shop-intel`). |
| **Deep Research** | Asynkrona webbsökningsjobb (`res-*`) bakom PII-brandvägg (`OutboundQueryFirewall`) med eget tak på 25 USD. |
| **`PROTECTED_OVERLAY_KEYS`** | **46** skyddade env-nycklar som aldrig kan skrivas över från dashboardens inställningsfiler. |

---

## Löftet och helhetsbilden

AzomOps ska ta bort ungefär halva supporttiden utan att agenten hittar på orderfakta eller skickar mejl på egen hand. Koden för ärendekön, utkasten, chatten, butiken, SEO Studio, butiksintelligens (`shop_intel`), webbsök, staging-säkrad WordPress-utveckling och annonserna är levererad i paket **3.0.0**. Tremånadersmålet kräver däremot baslinje och en live-soak som bara Oscar och Jonatan kan bocka av.

Agenten pratar svenska med kunden och med er. Orderns sanning kommer från WooCommerce, inte från modellens minne. Det står i [`../SOUL.md`](../SOUL.md).

```mermaid
flowchart LR
    In["Mejl, Messenger, Telegram, Timers"] --> Brain["AzomOps 3.0.0 (Bot, Dashboard, CLI)"]
    Brain --> Read["Direkt läsning: WooCommerce, WordPress, GA4/Ads, GSC, Shop Intel, Webbsök"]
    Brain --> Draft["Utkast och förslag: Cases DB, SEO-batch, wr-arbetsyta, res-rapport"]
    Draft --> Gate{"Mänsklig HITL-grind"}
    Gate -->|"Jonatan eller Oscar godkänner"| Act["Skrivning: Skicka trådat svar, Deploya till staging, Promovera till prod"]
    Gate -->|"Avslås eller Null-send"| Stop["Ingen utgående ändring (Skugglogg / Rollback)"]
```

---

## En arbetsdag i AzomOps 3.0.0

1. Timern `azom-cases-poll.timer` hämtar inkorgen var femte minut (och `azom-shop-intel.timer` kontrollerar dagligen butikens inställningar, tema och säkerhet utan PII).
2. Nytt kundmejl blir ett ärende i `cases.db` eller hamnar i en befintlig tråd.
3. Ärendet klassas och får ett orderberikat utkast (med stöd av `SHOP_INTEL_CONTEXT`). Kända order- och fraktärenden kan få ★.
4. Jonatan ser kön i Messenger, Telegram eller dashboarden, finjusterar utkastet vid behov och trycker godkänn.
5. Svaret skickas med korrekta trådhuvuden (`In-Reply-To` / `References`).
6. I samma chatt kan ni slå upp ordrar, söka på webben (`res-*`), köra SEO- och butiksanalyser (`/seo`, `/shop-intel`) eller arbeta med teman/plugins i isolerade `wr-*`-sandlådor. Varje skarp skrivning väntar på knapp.
7. Oscar övervakar eskaleringar, hemligheter, modellhälsa, köer/disk (`/ops/runtime` eller `/ops`), SEO-batchar och produktionspromotion på `/oscar` och `/wp`.

---

## Ärenden (Cases 2.0, Path B & Shadow Live Ledger)

Supportmejlet landar i `cases.db` (SQLite WAL) med status `open`, `escalated`, `sending`, `replied` eller `closed`.

- **Poll och utkast:** `cases poll` hämtar, trådar, klassar och skriver utkast. Utkastet berikas med order från WooCommerce och PII-fri butikskontext (`shop_intel`). `order_status` och `shipping` kan få ★ när förtroendet räcker och ett `order_id` finns. Retur, betalning och missbruk (Path B2) får rikare utkast och **aldrig** ★.
- **Godkännande:** Finns på fyra ställen som alla kräver en explicit handling: dashboard (`/cases`), CLI (`cases reply`), Messenger-knapp och Telegram-knapp. Fritexten ”godkänn” visar bara en bekräftelse och skickar aldrig mejl.
- **Hjälpkommandon:** `cases draft` och `cases regenerate` skriver om utkastet utan att röra inkorgen. `cases close` och `POST /cases/bulk-close` stänger utan svar. Bulk-godkänn finns inte.
- **Null-send & Shadow Live Ledger:** Är av som standard (`AZOM_NULL_SEND=0`). När den slås på vägras alla utgående kundmejl, och `cases poll` sparar i stället vad FU9 *skulle* ha gjort så att Oscar kan granska med `cases shadow-report`.

Djupet: [`CASES.md`](CASES.md).

---

## Order, produkttext och support

| Kommando | Vad det gör |
|----------|-------------|
| `order-status` | Validerar och sätter WooCommerce-status på ett order-id. |
| `product-desc` | Skriver produkttext på `sv`, `no` eller `dk` med mall som standard, valfri LLM-modell, `SHOP_INTEL_CONTEXT` och valfri `--research`-brief. |
| `support` | Klassar ett meddelande och skriver ett svarsutkast (med mallfallback om modellen inte svarar). |

I chatten blir samma förmågor verktyg: läsning sker direkt via 4 snabbläsningsverktyg (`lookup_order`, `list_recent_orders`, `list_posts`, `show_post`), medan skrivning väntar på en knapp bunden i `bot_proposals`.

---

## Mejl

En aktiv koppling räcker för att poll och svar ska fungera:

| Provider | Så ansluter du |
|----------|----------------|
| `gmail` | App-lösenord, eller webbläsar-OAuth på `/oauth/gmail/start` |
| `outlook` | SMTP + IMAP (ingen webbläsar-OAuth i dashboarden) |
| `exchange_graph` | Microsoft Graph med client credentials |
| `generic_imap` / `generic_pop3` | Egen värd via env |

Varje brevlåda i `config/mailboxes.yaml` kan ha ett eget `env_prefix`. SE-supporten är pilotvägen; **NO och DK förblir avstängda** (`enabled: false`) tills Oscar både har uppgifter och skriftligen godkänner aktivering. I drift (`AZOM_USE_MOCK=0`) är en misslyckad probe stängd och `/ready` returnerar `503` om mejlen är okonfigurerad.

Djupet: [`MAIL_PROVIDERS.md`](MAIL_PROVIDERS.md) · Gmail: [`V2_OAUTH_GMAIL.md`](V2_OAUTH_GMAIL.md).

---

## Dashboard (184 routes utan Node i drift)

Dashboarden är systemets fulla kontrollpanel. Gränssnittet byggs vid byggtid med Tailwind CSS v4, `@alpinejs/csp` och lokalt hostade typsnitt (`Sora`, `Source Sans 3`, `JetBrains Mono`) — ingen Node-process eller externa CDN-skript används i drift, och strikt Content-Security-Policy tillåter bara samma origin.

| Du vill… | Gå till |
|----------|---------|
| Se kö, status och badges | `/` |
| Komma igång och koppla Gmail | `/onboarding` |
| Hantera ärenden (godkänna, redigera, stänga) | `/cases` |
| Testa ett svarsutkast utan att skicka | `/interact` |
| Läsa Ads, GA4 och bygga förslag | `/marketing` |
| Köra SEO-audits, paritet, batchar och länkpaket | `/seo`, `/seo/digest`, `/seo/parity`, `/seo/vendors` |
| Utforska butikskunskap och säkerhetsdrift | `/shop-intel` |
| Köra webbsök och asynkron Deep Research | `/research` |
| Planera och följa uppdrag, agentteam och förslag | `/ops/missions` |
| Föra pågående agentsamtal och (Oscar) köra kodjobb | `/ops/sessions` |
| Se webbplatser, 4-stegs staging-kö, plugins & Change Vault | `/wp`, `/wp/<site_id>` |
| Ändra icke-hemlig konfiguration | `/settings` |
| Se förbrukning, audit-logg och eskaleringar | `/data/telemetry`, `/data/audit`, `/data/escalations` |
| Se köer, poller-lease, OAuth-TTL och rensa disk (Oscar) | `/ops/runtime` |
| Köra probes, hemligheter, modeller, flaggor & GDPR (Oscar) | `/oscar` |
| Ändra versionerade promptar (Oscar) | `/oscar/behavior` |

`/metrics` kräver Bearer-token (`METRICS_SCRAPE_TOKEN`). `/health`, `/live` och `/ready` rapporterar processtatus och poll-ålder.

Drift: [`PILOT_OPS.md`](PILOT_OPS.md).

---

## Messenger och Telegram

Båda kanalerna kör samma `BotHandler` (`skills/ecom_ops/bot/handlers.py`) och samma svenska röst:

- **Messenger** är vardagsytan. Meta anropar `POST /webhooks/messenger` direkt på dashboarden (ingen separat systemd-tjänst). Händelsen läggs i `messenger_jobs.sqlite3` med `mid`-deduplicering, webhooken svarar HTTP 200 direkt och en arbetare visar `typing_on` samt delar upp svar över 1950 tecken. Omstart återupptar avbrutna jobb.
- **Telegram** (`azom-bot.service`) är backup och kraftfull arbetsyta. Inkorgen i `telegram_jobs.sqlite3` låter upp till 3 läsjobb köra parallellt per chatt medan godkända skrivningar serialiseras via `bot_resource_locks`. `LiveStatusBoard` uppdaterar ett statuskort på plats med steg, `⚡ Parallellt`, `↻N`-omförsök, tidsåtgång och modellfas. Du kan svara på ett statuskort för att styra det jobbet (`steer_router.py`), eller använda `/status`, `/jobs`, `/steer`, `/task`, `/stop` och `/cancel` under körning.
- **Smart styrning & förtydligande:**
  - `dialog_state.py` använder tvåstegsruttning (deterministiska domänspår i Steg 0, 45 minuters aktiv `wr-*`-sticky i Steg 1A och valfri prenumerationsbaserad Steg 1B) samt ett PII-fritt `TaskScratchpad` (`<= 1500 B`).
  - `change_clarifier.py` fångar upp otydliga ändringsönskemål (t.ex. hänvisning till skärmdumpar) via `<clarify>` i högst 3 rundor (`cl-*`) innan en arbetsytas ändringsloop startar.
  - `quick_replies.py` kan lägga till 1–2 säkra `qr:*`-snabbvalsknappar när inget HITL-godkännande eller `<clarify>` är aktivt — aldrig för att godkänna mejl, stagea eller deploya.
  - `DynamicLoopController` styr verktygsbudget, framstegsbelöningar och skydd mot loopar/stagnation.

I drift är tom tillåten-lista eller tom aktörskarta (`TELEGRAM_*` / `MESSENGER_*`) alltid fail-closed (nekar alla).

Djupet: [`MESSENGER_OPENCLAW.md`](MESSENGER_OPENCLAW.md) · [`TELEGRAM_OPENCLAW.md`](TELEGRAM_OPENCLAW.md).

---

## Marknadsföring (Google Ads + GA4)

Google Ads och GA4 läses in i samma liggare som WooCommerce-intäkten, men tre siffror slås aldrig ihop till en falsk ”sann ROAS”:

1. **WooCommerce-ordrar** är handelns sanning.
2. **Ads-ROAS** är Google Ads egen attribuering.
3. **GA4-intäkt** kan vara modellerad och påverkad av samtycke.

Jonatan kan läsa rapporter (`MARKETING_READ`) och bygga/avslå förslag (`MARKETING_SUGGEST`) kring slöseri och pacing. Oscar äger OAuth, utvecklartoken och godkännande (`MARKETING_MUTATE`). Live-läsning (GA4 `runReport` och Ads GAQL) är levererad; kampanjändringar, Measurement Protocol och Merchant-skriv förblir avstängda bakom kill-switchar (`AZOM_ADS_MUTATE_KILL`, `AZOM_GA_MUTATE_KILL`, `AZOM_MP_KILL`).

Djupet: [`MARKETING_GOOGLE.md`](MARKETING_GOOGLE.md).

---

## SEO Studio (SE / NO / DK)

SEO Studio (`/seo`, CLI `seo ...`, bot `/seo ...` och 11 `wp_seo_*`-verktyg) kopplar ihop WordPress/WooCommerce med teknisk audit, innehållsanalys och nordiska länkkampanjer:

- **Audits & Paritet:** Kör tekniska, on-page-, media-alt-, enhets- och marknadsparitetsgranskningar (SE/NO/DK) via `azom-ops-bridge` v2.2.0 (`/azom-ops/v1/seo/*` och WooCommerce-trattens kanarivägar `/`, `/shop/`, `/cart/`, `/checkout/`), med valfri skrivskyddad Google Search Console-läsning (`AZOM_GSC_ENABLED=1`).
- **Säkra ändringar via Change Vault:** Enstaka SEO-fixar och batchar (`seob-*`) skapas med SHA-256-hashar och kräver Oscars `WP_OPS_ADMIN`-godkännande samt `AZOM_SEO_WRITE_ENABLED=1` i drift. Alla ändringar loggas i Change Vault med stöd för både enskild rollback och full batch-rollback.
- **Autopilot & Nordiska länkpaket (`seol-*`):** `wp_seo_autopilot` kombinerar PII-fri research (`seo_content_radar` / `seo_vendor_vetting`) med en konkret kampanjplan. Länkpaket matchas mot granskade nordiska white-hat-leverantörer (7 anti-PBN-regler, naturliga ankarmix-spärrar, MD/JSON/CSV-underlag), kräver Oscars `MARKETING_MUTATE`-godkännande och genomför aldrig automatiska köp.

Djupet: [`SEO_STUDIO.md`](SEO_STUDIO.md).

---

## Webshop Intelligence (`shop_intel`)

`shop_intel` lär känna butiken automatiskt utan LLM-kostnad (`cost_usd=0.0`) och helt utan kund-PII:

- **7 domäner:** `platform_rules`, `catalog_pricing`, `theme_architecture`, `brand_voice_copy`, `policies_legal`, `plugins_ecosystem` och `security_posture`.
- **Säkerhet & drift:** Räknar fram `security_score` (`0–100`) och sparar avvikelser (`sid-*`) samt fynd (`sif-*`) i `shop_intel.sqlite3` plus läsbara sammanfattningar i `shop_intel_artifacts/<site_id>/latest.{json,md}`.
- **Kontextinjektion:** Skräddarsydda, budgetbegränsade `SHOP_INTEL_CONTEXT`-block injiceras automatiskt i supportutkast, produktbeskrivningar, chatt och WP-kodning (kan stängas av med `AZOM_SHOP_INTEL_INJECT=0`).
- **Styrning:** Daglig körning via `azom-shop-intel.timer` / `bin/shop-intel.sh`. Live-insamling kräver `AZOM_USE_MOCK=0` + `AZOM_SHOP_INTEL_LIVE_ENABLED=1` (och att `AZOM_SHOP_INTEL_KILL` inte är aktiv).

Djupet: [`SHOP_INTEL.md`](SHOP_INTEL.md).

---

## Butik och innehåll (WooCommerce & WordPress REST)

- **WooCommerce-klienten** (`/wp-json/wc/v3/`) hanterar ordrar, produkter, spårningsnummer, paginering och HMAC-verifierade webhooks (`POST /webhooks/woo`).
- **WordPress-klienten** (`/wp-json/wp/v2/`) läser och skriver inlägg, sidor, media, användare och inställningar via Application Password med `domain=se|no|dk`.

Detta är innehålls- och butiks-API:t — det gör inga filändringar, installerar inte plugins och är separat från `wp_ops`-driftlagret nedan.

Djupet: [`WOO_WORDPRESS.md`](WOO_WORDPRESS.md).

---

## Webbplats, kodning och 4-stegs staging-pipeline (`wp_ops`)

Driftlagret `wp_ops` använder sajtregistret i `config/wp_sites.yaml`, där produktionssajten `azom-no` är 1:1-parad med `azom-no-staging` (`https://staging.azom.no`), och `config/wp_sites.mock.yaml` parar `mock-shop` med `mock-staging`. Staging och produktion delar aldrig hemligheter (`WP_SECRET_*`, `WP_BRIDGE_SECRET_*`, `WOO_SECRET_*`).

### Vad du kan göra i chatten

Sammanlagt finns **80** registrerade verktyg (`TOOL_REGISTRY`, varav **73** i `ALL_FILE_TOOLS`, **17** i `WP_TOOL_NAMES`, **48** parallellsäkra läsverktyg och **0** deploy-/promoveringsverktyg), **23** `PLAYBOOK_TOPICS` och **16** `skills/*/SKILL.md`-kort:

| Begäran i chatten | Vad som händer |
|-------------------|----------------|
| Status, staging-säkerhet (`/wp staging`), plugin-inventering, Change Vault-historik | Bundet till vald sajt (`wp_drift`, 3–6 anrop). Inkluderar skrivskyddade `wp_staging_status`. |
| ”Granska startsidans källkod” eller ”granska sidan `<slug|id>` källkod” | 4-stegs sidgranskning (`PAGE_REVIEW_TOOLS`): mallhierarki, redaktörsinnehåll, tema/plugin-källa och förhandsvisning — inga orderverktyg. |
| Tema-, plugin-, UI- eller sidarbete | Isolerad `wr-*`-arbetsyta (`wp_file`, bas 16 / tak 32 anrop, 28 KiB/svar, 80 KiB–200 KiB totalt). Kan föreslå kod, `page_draft.json` och `product_edits.json` samt köra lokal PHP-lint, ren Python-analys, sandlåda (`AZOM_WP_SANDBOX=1` på `127.0.0.1`), live read-only-förhandsvisning (`AZOM_WP_LIVE_PREVIEW=1`) och multimodal självkontroll (upp till 2 rundor). |

### Obligatoriskt 4-stegsflöde till produktion (`StagingPromotionService`)

Alla produktionsändringar (kodfiler, nya sidutkast `page_draft.json` och produktändringar `product_edits.json`) tvingas genom fyra steg:

1. **Sandlåda (`tests_passed`):** Ändringen tas fram och passerar statiska/lint/sandlådekontroller i `wr-*`.
2. **Staging-kopia (`staging_deployed` — endast Oscar):** Oscar skickar en hash-låst build (`base_sha256` + `work_sha256`) till den parade staging-sajten via Dashboard, CLI (`wp staging-deploy`) eller botknappen **Skicka till staging** (`wpreview:stg_push:<wr-*>`). Companion Bridge **v2.2.0** (`azom-ops-bridge`, 47 hanterare) och MU-pluginet `azom-staging-guard` säkerställer att staging är skyddad (`WP_ENVIRONMENT_TYPE='staging'`, `noindex`, avstängd utgående mejl, avväpnade betalgateways och pausade webhooks).
3. **Mänsklig kontroll & godkännande (`staging_approved` — Jonatan eller Oscar, aldrig agent):** Jonatan eller Oscar testar på `staging.azom.no` i webbläsaren och väljer **Godkänn staging** (`wpreview:stg_ok:<wr-*>`, Dashboard eller `wp staging-approve`) eller **Begär ändring** (`wpreview:stg_no:<wr-*>`, Dashboard eller `wp staging-reject`). Godkännandet gäller i **7 dagar** och ogiltigförklaras automatiskt om en enda fil (`work_sha256`) ändras.
4. **Promovera till produktion (`deployed` — endast Oscar):** Oscar promoverar exakt godkänd hash via Dashboard (`/wp/<site_id>/reviews/<plan_id>/promote-prod`) eller CLI (`wp promote`) med ny Change Vault-snapshot och automatisk canary-rollback vid fel.

Direkta produktionsskrivningar (inklusive äldre `fe-*` och direkt `push_page_draft`) vägras fail-closed (`AZOM_WP_STAGING_FIRST_REQUIRED=1`). Live SFTP-läsning (`AZOM_WP_FILES_SSH=1`) är nyckelbaserad, värdpinnad, läsbegränsad och öppnar inget skal. Fullständig DB-återställning vägras alltid (`RestoreNotInMvp`). Live-provisionering av `staging.azom.no` och `bin/wp-staging-sync.sh --execute` är en öppen Oscar-grind.

Djupet: [`WORDPRESS_OPS.md`](WORDPRESS_OPS.md) · [`WP_LIVE_BRIDGE_ARCHITECTURE.md`](WP_LIVE_BRIDGE_ARCHITECTURE.md) · [`runbooks/wp-ops-staging-mirror.md`](runbooks/wp-ops-staging-mirror.md) · [`runbooks/wp-ops-plugin-lifecycle.md`](runbooks/wp-ops-plugin-lifecycle.md).

---

## Webbsök och Deep Research

Chatten, SEO Autopilot, produktbeskrivningar och CLI kan söka på webben (`search`, `fetch-url`) och köra asynkrona research-jobb (`res-*`) över **13** profiler (`config/research.yaml`).

- **Brandvägg & SSRF-skydd:** `OutboundQueryFirewall` stoppar kund-PII, hemligheter, interna ID:n (`wr-*`, `pr-*`, m.fl.) och interna värdar innan anrop lämnar maskinen. `_http_guard.py` pinnar DNS-IP och blockerar privata/metadata-nät. Alla hämtade texter märks med engångs-nonce (`<<<UNTRUSTED_WEB_DATA nonce=...>>>`) och blir aldrig kund- eller orderfakta.
- **Lägen & budget:** Mockläget svarar offline. Mot nätet krävs `AZOM_USE_MOCK=0` samt processvariablerna `AZOM_WEB_SEARCH_ENABLED=1`, `AZOM_WEB_FETCH_ENABLED=1` och `AZOM_RESEARCH_ENABLED=1`. Kostnaden räknas mot ett eget tak på **25 USD** och påverkar inte OpenRouter-taket på 100 USD.

Djupet: [`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md).

---

## Uppdrag, agentteam och agentsessioner (`orchestration`)

Samma kö (`missions.sqlite3`) bär fyra arbetssätt. Du når dem i chatten med `/uppdrag`, i CLI med `ops missions` och i dashboarden under `/ops/missions` och `/ops/sessions`.

- **Butiksgranskning:** Välj bland sex grupper: Driftstatus, Säkerhet, Tillägg, Säkerhetskopior, Testmiljö och Butiksanalys. Kontrollerna är fasta läsningar som körs parallellt och sparas var för sig. Inga modeller används och det kostar ingen modellbudget. Du kan pausa, fortsätta, utöka, försöka igen och avbryta.
- **Agentteam:** Ge ett kort mål utan kunduppgifter. En modell planerar, upp till fyra specialister samlar underlag, en oberoende granskare med en annan modell godkänner eller begär rättning, och en sista modell skriver ett svar som hänvisar till kontrollerna. Ett uppdrag får högst 24 modellanrop. Vid oenighet får du inget samlat svar, men de enskilda kontrollerna finns kvar.
- **Projektuppdrag:** Med `--project` arbetar teamet över 15 områden, från kundservice och order till marknadsföring, SEO, drift och kod, även utan WordPress-sajt. Du ser bara de områden din roll har rätt till. Resultatet är ett versionerat förslag med åtgärd och acceptanskriterium som du kan kommentera, skicka tillbaka för rättning eller förgrena till en variant.
- **Agentsessioner (`ses-*`):** Ett pågående samtal med en agent eller ett team. Du kan köa upp till fem följdfrågor, skapa varianter, frigöra en specialist till en egen session och låta agenten ställa frågor till dig (`dialog` i chatten, `--interactive` i CLI). Varje ny tur läser underlaget på nytt.
- **Kodjobb (bara Oscar):** I en isolerad Git-arbetsyta kan en kodagent föreslå en ändring i utvalda filer. Obligatoriska kontroller körs i en avskild sandlåda, en annan modell kan granska, och du får en förhandsvisning i 30 minuter innan något sparas. Det finns ingen värdterminal, merge, push eller deploy.

**Spärrar:** Allt här är läsning och förslag. Ett uppdrag, ett granskat förslag, ett svar på en agentfråga eller en köad fråga godkänner aldrig utskick, publicering, kostnad, kodändring eller deploy. Mockläget simulerar modellbesluten offline. Skarp körning kräver `AZOM_USE_MOCK=0` och processvariabeln `AZOM_MISSIONS_LIVE_ENABLED=1`. Modellteam kräver även `AZOM_MISSION_MODELS_ENABLED=1`, och arbetsytor och kodjobb kräver `AZOM_AGENT_WORKTREES_ENABLED=1` respektive `AZOM_AGENT_CODING_ENABLED=1`. Flaggorna kan inte sättas från dashboarden.

Djupet: [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md#parallel-store-reviews), [`CLI_REFERENCE.md`](CLI_REFERENCE.md#ops-missions), [`TELEGRAM_OPENCLAW.md`](TELEGRAM_OPENCLAW.md) och [`MESSENGER_OPENCLAW.md`](MESSENGER_OPENCLAW.md).

---

## Modeller och driftshälsa (`ModelRouter`, `ops_gc`, `runtime_health`)

All LLM-genererad text går genom `ecom_ops.llm` och `ModelRouter` i denna ordning:

1. **ChatGPT OAuth (`chatgpt_oauth`)** — sessionen roteras av Azom (Oscar kopplar på `/oauth/openai/start`).
2. **xAI Grok Build (`xai_grok_build`)** — valfri delegerad väg (Azom läser aldrig dess `auth.json`).
3. **xAI API-nyckel (`xai_api_key`)** — valfri direktnyckel (räknas inte mot OpenRouter-taket).
4. **OpenRouter (`openrouter`)** — reservväg med tak **100 USD** i `config/limits.yaml`.

**9** uppgiftsprofiler (`config/model_profiles.yaml`) och **7** versionerade promptar (`config/prompts.yaml`) styr allt från klassning till djup WP-kod och research-syntes, med valfria strukturerade verktygsanrop (`AZOM_NATIVE_TOOLS=1`, av som standard) och processdelad kretsbrytare (`model_router_health.json`). En trasig route loggas alltid ärligt och döljs inte av mallfallback.

Driftshälsan sköts av `ops_gc` (städning av utgångna `wr-*`/`pv-*`/förslag/gamla loggar och `shop_intel`-körningar) och `runtime_health` (sanerad 200-raders fellogg `runtime_errors.jsonl`, köstatus, poller-lease, OAuth-TTL och diskanvändning) via `/ops/runtime`, Telegram `/ops` och CLI `ops status` / `ops gc`.

Djupet: [`MODEL_ROUTER.md`](MODEL_ROUTER.md) · [`runbooks/model-oauth.md`](runbooks/model-oauth.md).

---

## Hälsa, mätning och installation

| Verktyg | Vad du ser / gör |
|---------|------------------|
| `python -m ecom_ops status` | Mockläge, modeller, sökvägar |
| `python -m ecom_ops.launcher --check` | Python, config, `.env`, OAuth, modeller, portar, allowlists |
| `python -m ecom_ops ops status` | Poller-lease, botköer, kretsbrytare, OAuth-TTL, disk |
| `python -m ecom_ops soak-preflight` | Checklista inför live (sätter alltid `soak_complete: false`) |
| `python -m ecom_ops kpis` | Ärenden och kostnad (med `--baseline` när ni lagt in en) |
| `python -m ecom_ops classify-eval` | Hur klassningen står sig mot fixturer |
| `python -m ecom_ops --actor oscar cases calibration-report` | Maskerad kalibreringsjämförelse (aldrig automatisk tröskelsänkning) |
| `bash bin/mock-soak-azom.sh` | Mjuk genomkörning i mock (ersätter **inte** A1 live-soak) |

Installation på Ubuntu 26.x / 24.04 LTS: [`AUTO_INSTALL.md`](AUTO_INSTALL.md) och [`DEPLOY_UBUNTU24_HETZNER.md`](DEPLOY_UBUNTU24_HETZNER.md). Systemd lagrar data i `/var/lib/azom`, medan Docker Compose (`azom-agent:3.0`) använder `/app/.azom-data` ([`DOCKER_CONFIG_OVERLAY.md`](DOCKER_CONFIG_OVERLAY.md)).

---

## Vem gör vad (RBAC)

| Område | Jonatan (`viewer`) | Oscar (`full_admin`) | Agent (`operator`) |
|--------|--------------------|----------------------|--------------------|
| **Ärenden & mejl** | Läser, redigerar utkast, godkänner (`CASE_REPLY`) och stänger | Ser eskaleringar, kör `shadow-report`, `calibration-report` & `retention-purge` | Pollar inkorg, klassar, skriver utkast (skickar **aldrig** kundmejl utan knapp) |
| **Marknad (Ads/GA4)** | Läser och skapar/avslår förslag (`MARKETING_SUGGEST`) | Äger OAuth & `MARKETING_MUTATE` (mutering fortfarande avstängd) | Läser |
| **SEO Studio** | Läser audits/paritet, föreslår fixar, skapar/exporterar `seol-*` | Applicerar Change Vault-batchar (`WP_OPS_ADMIN`), rollback & godkänner länkpaket (`MARKETING_MUTATE`) | Läser och föreslår |
| **`shop_intel`** | Läser dossiers & kör manuella pass | Schemalägger daglig inlärning & styr live-flaggor | Kör schemalagd läsning |
| **Webb (`wp_ops`)** | Läser, granskar & signerar staging (`staging-approve` / `staging-reject`) | Admin: `staging-deploy`, produktionspromotion (`promote`), plugin-mutering & Change Vault rollback (DB-restore vägras) | Sandlåda, hälsokoll & mock-backup (kan **aldrig** godkänna staging eller promovera till prod) |
| **Research & drift** | Söker på webben & startar `res-*`-jobb | Administrerar nycklar, brytare, `/ops/runtime`, `/oscar/behavior` & hemligheter | Söker & kör `res-*`-jobb bakom brandvägg |

---

## Medvetet avstängt & öppna mänskliga grindar

- **A1 live-soak, baslinje och kalibrering:** Inte genomfört ännu — bara Oscar och Jonatan kan bocka av detta ([`PILOT_OPS.md`](PILOT_OPS.md)).
- **FU9 auto-send i poll:** Inte inkopplat; `auto_send_enabled: false` + `AZOM_AUTO_SEND_KILL`. Fritexten ”godkänn” i chatten skickar aldrig kundmejl.
- **NO/DK-brevlådor:** Ligger `enabled: false` i `config/mailboxes.yaml` tills Oscar ger uppgifter och skriftligt ja.
- **Live `staging.azom.no`-provisionering:** Staging-pipelinen, `azom-ops-bridge` v2.2.0, `azom-staging-guard` och `bin/wp-staging-sync.sh` är klara i repot, men live-host, isolerade `*_AZOM_NO_STAGING`-hemligheter, `--execute`-synk och `.env`-flaggor är en öppen Oscar-grind ([`runbooks/wp-ops-staging-mirror.md`](runbooks/wp-ops-staging-mirror.md)).
- **Skarpa uppdrag, agentteam och kodjobb:** Koden finns i repot och är provkörd lokalt, men processflaggorna (`AZOM_MISSIONS_LIVE_ENABLED`, `AZOM_MISSION_MODELS_ENABLED`, `AZOM_AGENT_WORKTREES_ENABLED`, `AZOM_AGENT_CODING_ENABLED`) sätts bara av Oscar. Lokala körningar är inte soak-bevis.
- **Ads-mutate, Measurement Protocol & Merchant-skriv:** Avstängt och vägrat.
- **Direkt produktionsdeploy utan staging & full DB-restore:** Blockeras fail-closed (`AZOM_WP_STAGING_FIRST_REQUIRED=1`, `RestoreNotInMvp`).
- **Övrigt utanför scope:** Hanterad WP-hosting, autonom uppdatering utan policy/godkännande, malware-städning, multi-tenant SaaS, FAQ/KB, IMAP IDLE, Outlooks webbläsar-OAuth och app-ägd direkt xAI-OAuth.

När något stannar: [`runbooks/README.md`](runbooks/README.md). När ni forkar till en annan butik: [`TEMPLATE_GUIDE.md`](TEMPLATE_GUIDE.md). När koden och den här texten skiljer sig: [`CURRENT_STATE.md`](CURRENT_STATE.md) vinner.
