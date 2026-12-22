# Meta Messenger — OpenClaw hybrid (daily driver)

**Purpose:** Beskriva Messenger som Jonatans primära ops-chat: webhook, fail-closed PSID, HITL och handoff till dashboard.  
**Audience:** Jonatan, Oscar, coding agents.  
**Read this first:** [`SOUL.md`](../SOUL.md), [`TELEGRAM_OPENCLAW.md`](TELEGRAM_OPENCLAW.md), [`CASES.md`](CASES.md), [`PILOT_OPS.md`](PILOT_OPS.md).

**I korthet:** Det här är Jonatans vardagschatt. Kön, ordern och godkänn-knappen finns där. Webhooken svarar Meta direkt och jobbar i en kö, så ett långsamt utkast tappar inte händelsen. Tom lista i drift betyder att ingen kommer in.

## Ordlista

| Term | Betydelse |
|------|-----------|
| **Daily driver** | Messenger — primär yta för triage/approve. |
| **PSID** | Page-Scoped ID — Meta-användar-id mot sidan. |
| **Fail-closed** | Tom `MESSENGER_ALLOWED_PSIDS` eller `MESSENGER_ACTOR_MAP` i live (`AZOM_USE_MOCK=0`) nekar. |
| **Postback** | Knapptryck (t.ex. Godkänn & skicka) som går via webhook — explicit path. |
| **Dry-run outbound** | Utan page token loggas payload; i live blockeras mutationer. |

- **Kod:** samma `BotHandler` som Telegram under `skills/ecom_ops/bot/` + dashboard webhook-route.  
- **Webhook:** `GET|POST /webhooks/messenger` på dashboard-hosten (`azom-dashboard.service`).  
- **Ingen** egen `azom-messenger.service` — till skillnad från Telegram (`azom-bot.service`).
- **Delad dialog- & loopmotor (`dialog_state.py`, `DynamicLoopController`):** Messenger använder samma tvåstegs-dialogrouter (Stage 0 deterministiska domänavhopp, Stage 1A 45-minuters `ACTIVE_WP_STICKY_TTL_SECONDS`, valfri Stage 1B `AZOM_SEMANTIC_ROUTER_ENABLED`), samma noll-PII `TaskScratchpad` (`<= 1500 B`, 5 poster inramat i `<<<UNTRUSTED_TASK_SCRATCHPAD>>>`, flyktiga nycklar exkluderade från `approval_snapshot()`), och samma `DynamicLoopController` (`config/loop_controller.yaml`) som Telegram. (Telegram-specifika `LiveStatusBoard`-kortredigeringar körs däremot bara i Telegram; Messenger levererar färdiga chunks via `MessengerJobQueue`.)

---

## Ytor (lager)

| Yta | Roll |
|-----|------|
| **Messenger** | Daily driver — list/show/approve/nästa, order lookup, recovery |
| **Dashboard** | Full power — edit draft, orderpanel, poll, bulk close, settings |
| **Telegram** | Backup chat — samma hjärna |

Handoff när Messenger inte räcker: svar inkluderar **Öppna i dashboard**  
(`AZOM_DASHBOARD_PUBLIC_URL` + `/cases/{id}?from=messenger`).

---

## Environment

```bash
MESSENGER_PAGE_ACCESS_TOKEN=...
MESSENGER_APP_SECRET=...
MESSENGER_VERIFY_TOKEN=...
# Krävs när AZOM_USE_MOCK=0 (tom = fail-closed)
MESSENGER_ALLOWED_PSIDS=psid1,psid2
MESSENGER_ACTOR_MAP=psid1:jonatan,psid2:oscar
# MESSENGER_FAIL_CLOSED=1   # också implied när AZOM_USE_MOCK=0
AZOM_DASHBOARD_PUBLIC_URL=https://agent.azom.se
# ingen trailing slash
```

### Bra / dåligt exempel (prod)

**Bra:**

```bash
MESSENGER_ALLOWED_PSIDS=1000000000000000
MESSENGER_ACTOR_MAP=1000000000000000:jonatan
AZOM_DASHBOARD_PUBLIC_URL=https://agent.azom.se
```

**Dåligt:** Tom allowlist i live — alla nekas (fail-closed) eller fel uppsättning om någon tror att “öppen” är default. Default i live är **stängd**.

---

## Webhook

- URL: `https://<host>/webhooks/messenger`
- **Ingen** dashboard Basic Auth på webhooken.
- Skydd: Meta verify-token (GET) + HMAC med `MESSENGER_APP_SECRET` (POST).
- Prenumerera i Meta: `messages`, `messaging_postbacks`.
- SQLite-kön i `AZOM_DATA_DIR/messenger_jobs.sqlite3` tar emot varje `mid` en gång. När `mid` saknas använder kön ett fingeravtryck av avsändare, mottagare, tidsstämpel, typ och innehåll. Utan både `mid` och tidsstämpel kan två identiska händelser vara olika knapptryck. Då förblir de separata och samma engångsgodkännande får fortfarande bara användas en gång.
- Hållbara förslag & callbacks: `infrastructure/dashboard/webhooks.py` delar ut en SQLite-baserad `proposal_store` (`AZOM_DATA_DIR/messenger_proposals.sqlite3`) till `BotHandler` så att `clarify:*`, `qr:*`, `proposal:*`, `wpreview:*` samt äldre `order:set:*`, `cases:approve:*` och `product:desc:*` binds hållbart till `(actor, domain/market, target_id, expiry)` med engångskonsumtion.
- Quick Replies & bilder (paritet med Telegram):
  - `actions_to_messenger_quick_replies()` skickar upp till **13** nativa Quick Reply-chips (`content_type: "text"`) automatiskt när `actions` innehåller `clarify:*`, kontextuella `qr:*`-snabbval (1–2 knappar, aldrig 3-knappsmallen, med eventuell `🔗 Öppna i Dashboard`-URL inkluderad som footer i meddelandetexten) eller fler än 3 val (så alla 4 `<clarify>`-val + `✍️ Skriv egen förklaring` + `✖️ Avbryt` ryms utan att klippas vid 3 knappar); `parse_webhook_payload()` tolkar `quick_reply.payload` som `kind="callback"`. Fritext fungerar alltid (`flow` låses inte för `qr:*`) och avbryter automatiskt öppna `qr-*`-förslag; `qr:*` undertrycks alltid när HITL-knappar finns och kan aldrig skicka kundmejl eller utföra mutationer.
  - Inkommande bildbilagor i webhooken extraheras till `image_urls` och hämtas med anti-SSRF-skyddade `download_messenger_image()` (endast HTTPS, blockerar privata/loopback/link-local IP-adresser, verifierar PNG/JPEG/WEBP magic bytes och sparar under `AZOM_DATA_DIR/messenger_inbox_media/<peer_id>/`).
  - Utgående arbetsyteskärmdumpar (upp till 4 allowlistade PNG-bilder via `safe_workspace_attachments()`, inklusive `compare-desktop.png`) laddas upp via Graph API multipart i `send_bot_reply()` med strikt respekt för `AZOM_USE_MOCK`, `MESSENGER_SEND_ENABLED` och `AZOM_NULL_SEND`.
- `POST /webhooks/messenger` sparar händelsen i `MessengerJobQueue` med SQLite WAL och svarar HTTP **200** direkt i drift. Två arbetare kan som standard hantera olika konversationer parallellt. Varje konversation behandlas i köordning. Arbetaren skickar `sender_action: typing_on` och delar svaret vid högst 1950 tecken per meddelande. Knappar och Quick Replies visas på sista delen. Synkrona Flask-tester tömmer kön direkt om inte `AZOM_MESSENGER_ASYNC_IN_TESTS=1` är satt.
- `AZOM_TELEGRAM_MODEL_ROUTE` påverkar bara Telegram (valfri `AZOM_MESSENGER_MODEL_ROUTE` för Messenger).

### Avbrutna jobb och kontroll efter fel

När dashboarden startar i drift väcker den en befintlig kö om Messenger är konfigurerat, bakgrundsarbete är tillåtet och null-send är av. En giltig webhook som levereras igen kan också väcka kön utan att lägga till ett nytt jobb.

Kön kontrollerar avsändarens behörighet före köläggning och sparar den tilldelade rollen. Arbetaren kontrollerar åtkomsten igen före körning och före svar. Om rollen ändras eller behörigheten dras in stoppas jobbet med `access_revoked`. Äldre, ännu oprövade jobb saknar sparad roll och kräver aktuell behörighet. Även färdiga researchrapporter kräver att mottagaren fortfarande har samma roll.

Vid start och regelbundet under drift kontrollerar arbetarna avbrutna jobb. Ett lås per arbetarplats gäller även mellan processer på samma värd. Operativsystemet släpper låset om processen dör. Ett långsamt jobb behåller därmed sin plats. Vid uppgradering ska gamla dashboardprocesser stoppas innan den nya versionen öppnar kön.

| Läge | Vad kön gör |
|---|---|
| Förberedelse (`claimed`) | Ett fel före anropet till botten tillåter högst två försök totalt. |
| Bearbetning (`handling`) | Botten kan redan ha utfört en godkänd åtgärd. Avbrott ger `failed` och kräver kontroll. |
| Svar (`replying`) | Samtliga delar måste bekräftas. Uteblivet eller delvis levererat svar ger `failed`. Botten kör inte om åtgärden. |
| Simulering (`simulated`) | Ett mockjobb kan slutföras utan nätverk. Spärrad leverans i drift registreras som `reply_suppressed`. |
| Uppgradering (`legacy_uncertain`) | Äldre jobb i `running` eller `pending` där ett försök redan gjorts saknar uppgift om möjliga sidoeffekter. Kön stoppar dem för kontroll. |

Oscar ser antalet misslyckade jobb i `/ops/runtime`. **Avstämning** visar hur många av dem som kan ha hunnit utföra en åtgärd eller skicka ett svar. Även manuellt kontrollerade jobb ingår så länge felraden finns kvar. Kontrollera jobbnummer, fas och felkod i dashboardtjänstens logg. Vid osäkerhet ska du först kontrollera ärendets eller orderns faktiska status och vilka svar som nått fram. Ett misslyckat Messenger-svar kan höra till en redan genomförd åtgärd. Återställ aldrig jobbet manuellt till `pending`.

För färdiga researchjobb delar direktaviseringen och den periodiska kontrollen samma leveranslås. Arbetaren läser om jobbet före utskick. Om en avbruten leverans står kvar i `sending` markeras den som `failed`. Ett nytt försök sker bara om Messenger uttryckligen avvisat alla delar på grund av anropsgränsen. Själva rapporten finns kvar i dashboarden.

### Parallella butikskontroller i Messenger

Skriv `/uppdrag plan mock-shop health security` i mockläge för att se en plan. Starta med `/uppdrag start mock-shop health security` eller skriv ”Granska butiken mock-shop parallellt” för alla områden. Svaret innehåller ett uppdrags-id (`mis-…`) och knapparna **Uppdatera status** och **Historik**. Uppdraget gör enbart läsningar. Du hämtar resultatet när du vill.

Använd `/uppdrag list` för att hitta dina uppdrag i Messenger. Knappen **Uppdatera status** läser bara resultat för rätt PSID och roll. Kontrollerna behörighetsprövas även när de körs i bakgrunden. Utanför mockläge kräver start och styrning en konfigurerad `MESSENGER_PAGE_ACCESS_TOKEN`. Körning kräver även `AZOM_MISSIONS_LIVE_ENABLED=1` och `WP_OPS_READ`.

Se [gemensamma kommandon för butikskontroller](TELEGRAM_OPENCLAW.md#parallella-butikskontroller) för historik, paus, utökning, nya försök och avbrott. Ett id från Telegram fungerar inte i Messenger även om du har samma roll.

#### Projektteam i Messenger

Skriv `/uppdrag områden` för att se vilka arbetsområden du har tillgång till. Prova `/uppdrag teamplan projekt Förbered kundservice inför kampanjen` och starta sedan med `/uppdrag team projekt Förbered kundservice inför kampanjen`. Du kan kombinera områden utan att välja en sajt. Underlag för en bestämd order måste verifieras i WooCommerce.

Med `/uppdrag agenter <id>` ser du vilka specialister som frågar varandra om underlag. Läs det granskade förslaget med `/uppdrag förslag <id>`. Följ [stegen för projektteam](TELEGRAM_OPENCLAW.md#projektteam) för återkoppling till en specialist, versionshistorik och fristående varianter. Kommandona fungerar likadant i Messenger. Varje variant börjar med en egen anropsbudget. Förslagen ändrar inga kundärenden, kampanjer eller webbplatser.

#### Agentsessioner i Messenger

Starta med `/uppdrag session agent Granska kundservice` och fortsätt med `/uppdrag session fråga <ses-id> <revision> <mål>`. Direktsvar märks som ogranskade. För ett team med oberoende granskning använder du `/uppdrag session start <mål>`. Se [alla sessionskommandon](TELEGRAM_OPENCLAW.md#fristående-agentsessioner) för att frigöra en specialist, förgrena arbetet eller arkivera. Bara sessioner från den aktuella Messenger-chatten visas här. Varje ny tur kan använda upp till 24 modellanrop i skarp drift. I dashboarden kan du kommentera texten i ett granskat förslag och jämföra versioner.

Starta med `/uppdrag session dialog <mål>` för att låta teamet ställa följdfrågor. Hämta frågans id och aktuell revision med `/uppdrag session visa <ses-id>`. Svara i samma chatt med `/uppdrag session svara <ses-id> <revision> <ask-id> <svar>`. Skriv 3–240 tecken på en rad utan kunduppgifter, länkar eller hemligheter. Ett svar gäller bara den frågan och ger inget godkännande.

Med `/uppdrag session visa <ses-id>` ser du kopplade undersessioner i samma chatt. Använd `/uppdrag session hämta <ses-id> <revision> <referens> <mål>` för att ta med ett granskat förslag i en ny bedömning. Väljer du ett pågående uppdrag väntar huvudsessionen på det granskade förslaget. Teamet kontrollerar underlaget på nytt.

Köa upp till fem följdfrågor med `/uppdrag session köa <ses-id> <revision> <mål>`. Du kan ändra, prioritera eller stryka en väntande fråga med dess `q-*`. Efter avbrott eller fel krävs en ny begäran för att fortsätta kön. Se [kökommandon och exempel](TELEGRAM_OPENCLAW.md#fristående-agentsessioner).

#### Modellteam i Messenger

Förhandsvisa tillåtna läsningar med `/uppdrag teamplan mock-shop Granska tillägg och säkerhet`. Starta med `/uppdrag team mock-shop Granska tillägg och säkerhet`. Beskriv ett offentligt mål på en rad med 3–240 tecken utan kunduppgifter, länkar eller hemligheter. I mockläge simuleras alla agenter lokalt. Vanliga fritextgranskningar använder fasta kontroller.

Azom kontrollerar målet innan det läggs i Messengerkön. Vid avvisning sparar kön bara kommandot utan argument och du får hjälp att formulera ett nytt mål.

Välj **Uppdatera status** för resultatet. Skriv `/uppdrag agenter <id>` för roller, delegering, underlag och misslyckade modellförsök. När statusen erbjuder `steer` kan du ändra målet med `/uppdrag steer <id> Prioritera risker inför uppdatering`. Läs [så arbetar modellteamet](TELEGRAM_OPENCLAW.md#modellteam-för-butikskontroller) för mer om granskning och omplanering.

Utöver kanalens vanliga behörigheter och driftkrav kräver livekörning `AZOM_USE_MOCK=0` och `AZOM_MISSION_MODELS_ENABLED=1` i processmiljön. Modellanropen kan medföra kostnader. Teamet har enbart läsbehörighet.

### Verifiera lokalt / på host

```bash
curl -sS "http://127.0.0.1:8080/health" | head
# expect: innehålla messenger-relaterade readiness-fält när konfigurerat
# prod: messenger.send_enabled: true när page token + live är OK
```

---

## Local / mock

Med `AZOM_USE_MOCK=1` fungerar tom allowlist/actor-map (dev default → jonatan).

Utan `MESSENGER_PAGE_ACCESS_TOKEN`:

| Läge | Beteende |
|------|----------|
| Outbound Graph Send | Dry-run (loggar payload; varning i footer) |
| Live `AZOM_USE_MOCK=0` | **Mutationer blockeras** (approve / close / order write / product write). Read-only (`/cases list\|show`, `/order`) fungerar |
| Mock | Approve-postbacks körs (mail via mock) så tester täcker HITL |

---

## HITL (samma som man Telegram)

**Gör:**

- Skicka via postback **Godkänn & skicka** / `/cases approve` / dashboard / CLI `cases reply`.
- Använd regenerate — den skickar aldrig.

**Gör inte:**

- Tro att NL “godkänn abcdef01” skickar mail — det är bara confirm UX.
- Köra prod utan PSID-allowlist och actor map.
- Tro att ett förtydligande (`clarify:pick`, `clarify:go`, `clarify:other`, `clarify:cancel`) godkänner en filändring, orderändring eller mailutskick.

### Förtydligande innan arbete (`<clarify>`)

Vid oklara ändringsförfrågningar, layoutönskemål eller beskrivningar av markerade/inringade skärmdumpar (`"ringat in på bilden"`) ställer botten en fokuserad motfråga med rekommenderade val innan arbetsytor öppnas eller ändringsförslag skapas (`skills/change-verification/SKILL.md`, max 3 rundor).

- **Knappar och Quick Replies:** För 1–3 standardåtgärder använder Messenger postback-knappar (max 3 per meddelande, och `clarify:go:`/`clarify:pick:` rankas före `clarify:other:`/`clarify:cancel:`). För `<clarify>` och menyer med fler än 3 alternativ skickas upp till **13 Quick Replies** så samtliga val (inklusive `"✍️ Skriv egen förklaring"` och `"✖️ Avbryt"`) är klickbara direkt, och alternativen visas även numrerade i texten för `1`–`4` eller fritextsvar.
- **Strikt HITL-separation:** `clarify:*` låser enbart tolkning och vägval. Själva ändringen kräver alltid efterföljande explicit godkännande (`proposal:yes:pr-...`, `action:yes`, `wpfile:stage:fe-...`, `wpreview:stage:wr-...`, Oscar-only `wpreview:push_draft:wr-...` för WP-utkast, **Godkänn & skicka** / `/cases approve`) och serverns RBAC-kontroll samt hållbar bindning i `messenger_proposals.sqlite3`.

Slash/flows speglar Telegram-katalogen: `/help` `/cases` `/order` `/brief` `/status` `/jobs` `/cancel` `/marketing` `/seo` `/shop-intel` (alias `/store-learn`) `/wp` (inkl. `/wp staging [site-id]`) `/search` `/research` `/ops` (Oscar-only) `/oauth` (Oscar-only) …
`/marketing` är **read-only** snapshot — Ads-mutates vägras i live och kräver dashboard/CLI approve.
`/search` och `/research` använder samma fail-closed `ResearchService` och `OutboundQueryFirewall` som Telegram (`AZOM_USE_MOCK=1` kör offline-fixturer; live-egress kräver `AZOM_USE_MOCK=0` + processmiljöns `AZOM_WEB_SEARCH_ENABLED=1` / `AZOM_RESEARCH_ENABLED=1`). Breda `/research`-frågor använder samma `<clarify>`-dialog med upp till 13 Quick Replies (`research_design`, `research_market`, `research_tech`, `research_general`), och färdiga `res-<12hex>`-briefs kan även öppnas i `/research/<res_id>` på dashboarden ([`WEB_SEARCH_RESEARCH.md`](WEB_SEARCH_RESEARCH.md)).
WordPress-drift använder namngivna verktyg för en vald sajt; servern kontrollerar aktör och behörighet vid varje anrop. Driftloopen (`wp_drift`) begränsas av `DynamicLoopController` (`3` → `6` anrop, `30s` → `45s` verktygstid / `90s` → `120s` väggklocka), medan fil-/arbetsyteloopen (`wp_file`) har `16` → `32` anrop (`80` verktyg i `TOOL_REGISTRY`) och sajtminnet gäller 12 timmar för samma aktör, kanal och konversation. För sajter med kopplad staging-spegel (`azom-no ↔ azom-no-staging`, `mock-shop ↔ mock-staging`) används `/wp staging [site-id]` och `wpreview:stg_push:wr-...` / `wpreview:stg_ok:wr-...` / `wpreview:stg_no:wr-...` (4-stegs `StagingPromotionService`), medan produktions-promote sker i Dashboard/CLI av Oscar (`WP_OPS_ADMIN` + `CODE_EDIT`) och produktions-restore (`RestoreNotInMvp`) samt autonoma uppdateringar förblir spärrade.

Se [`TELEGRAM_OPENCLAW.md`](TELEGRAM_OPENCLAW.md) för full kommando-tabell, `dialog_state`, `TaskScratchpad` och free-text prefetch.  
Marketing: [`MARKETING_GOOGLE.md`](MARKETING_GOOGLE.md) · WordPress: [`WORDPRESS_OPS.md`](WORDPRESS_OPS.md).

---

## Typiskt Jonatan-flöde

1. `/cases` — se kö och ★-antal  
2. Visa ett ★-ärende — kontrollera order/market  
3. Godkänn & skicka (postback) — case → `replied`  
4. Visa nästa om fler finns (granska svaret innan godkännande)
5. Vid behov: deep link till dashboard för draft-edit  

Full soak-checklista: [`PILOT_OPS.md`](PILOT_OPS.md).

---

## Relaterat

- Cases: [`CASES.md`](CASES.md)
- Telegram backup: [`TELEGRAM_OPENCLAW.md`](TELEGRAM_OPENCLAW.md)
- Systemkarta: [`SYSTEM_OVERVIEW.md`](SYSTEM_OVERVIEW.md)
