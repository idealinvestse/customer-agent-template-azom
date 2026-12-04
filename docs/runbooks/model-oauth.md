# Driftmanual: Modellrouter och ChatGPT OAuth

**Syfte:** Ansluta och felsöka modellroutes (`chatgpt_oauth`, `xai_grok_build`, `xai_api_key`, `openrouter`) utan att läcka tokens eller maskera ett OAuth-fel med OpenRouter.  
**Målgrupp:** Oscar (`full_admin`). Jonatan (`viewer`) använder inte OAuth-knapparna.  
**Läs först:** [`PILOT_OPS.md`](../PILOT_OPS.md), [`CURRENT_STATE.md`](../CURRENT_STATE.md) och [`MODEL_ROUTER.md`](../MODEL_ROUTER.md).

## Ordlista

| Term | Betydelse |
|------|-----------|
| **Refresh owner** | Vem som får rotera credential. ChatGPT: Azom. Grok Build: Grok Build. API-nycklar: Oscar. |
| **`needs_reauth`** | Refresh-token är ogiltig. Automatisk refresh är stoppad tills Oscar återansluter. |
| **Test utan fallback** | Knappen **Testa modell** (eller **Testa slot (utan fallback)**) på `/oscar` anropar bara den valda routen och passerar kretsbrytaren. |
| **`AZOM_DATA_DIR`** | `/var/lib/azom` under systemd (kod i `/opt/azom-agent`, loggar i `/var/log/azom`) respektive `/app/.azom-data` under Docker Compose. |

## Gör / Gör inte

**Gör:**
- Sätt SIWC-URL:er från aktuell OpenAI-dokumentation innan första anslutningen.
- Använd en egen `OPENAI_SIWC_HOST_ID` per VPS och återanvänd samma värde vid omstart.
- Kör **Testa modell** på `chatgpt_oauth` innan routen står först i ordningen.
- Håll en separat krypterad kopia av `AZOM_DATA_DIR/model_oauth/` bara om du behöver återställa off-box.

**Gör inte:**
- Lägg refresh-token i `.env`, SQLite, Telegram eller en vanlig backup.
- Läs eller kopiera Grok Builds `auth.json`.
- Återanvänd Gmail-, Google Marketing-, GSC- eller Codex-klient.
- Tolka ett grönt OpenRouter-svar som att ChatGPT fungerar.
- Markera live-soak eller FU9 som klart från den här runbooken.

## 1. ChatGPT OAuth

1. På hosten `/opt/azom-agent`, redigera `.env` (värden lämnas tomma i repo):
   - `OPENAI_SIWC_CLIENT_ID=dynamic_agent_client` vid första registreringen
   - `OPENAI_SIWC_REDIRECT_URI` exakt som dashboard-callback, till exempel `https://<dashboard>/oauth/openai/callback`
   - `OPENAI_SIWC_AUTHORIZATION_URL` och `OPENAI_SIWC_TOKEN_URL` från aktuell SIWC-dokumentation
   - `OPENAI_SIWC_HOST_ID` en stabil opak sträng för den här VPS:en
   - `OPENAI_MODEL` om du inte vill ha default `gpt-5.2`
2. Starta om dashboard:

   ```bash
   # cwd: /opt/azom-agent (prod systemd)
   # env: AZOM_USE_MOCK=0
   sudo systemctl restart azom-dashboard
   # expect: exit 0 och azom-dashboard active
   ```

3. Logga in som Oscar. Öppna `/oscar`. Välj **Anslut ChatGPT** (`GET /oauth/openai/start`).
4. Godkänn ChatGPT-plananvändning i webbläsaren. Callbacken (`/oauth/openai/callback`) sparar utfärdat `client_id` i `AZOM_DATA_DIR/model_oauth/openai_default.json` med läge `0600`. Om du använder loopback-`redirect_uri` (`http://127.0.0.1:8080/oauth/openai/callback`) mot en fjärr-VPS: öppna **Slutför manuell callback** i `/oscar` och klistra in hela adressfälts-URL:en inom 10 minuter (`POST /oauth/openai/complete-manual`).
5. Kontrollera på `/oscar`: ansluten `ja`, generation minst `1`, `needs_reauth` `nej`, refresh owner `azom`, plananvändning beviljad, och läsbar UTC-utgångstid (`expires_at_iso`). Azom tolkar OpenAI:s `earliest_refresh_at` som absolut Unix-sekundstidsstämpel och rensar automatiskt `OPEN_AUTH` vid lyckad (åter)anslutning.
6. Välj vid behov **Katalog: ChatGPT Plus (OAuth)** i modellsöket på `/oscar` för att lista tillgängliga modeller på det anslutna kontot.
7. Tryck **Testa modell** på raden `chatgpt_oauth`. **Förväntat:** senaste test `ok` utan att OpenRouter anropas. Vid fel står `misslyckades` och felklass.

**Förväntat:** Ingen token syns i sidan, i redirecten efter callback, eller i telemetry.

Återanslutning använder sparat utfärdat `client_id`, inte `dynamic_agent_client`. **Koppla från** (`POST /oscar/models/chatgpt/disconnect`) raderar sessionfilen.

**Tips för Telegram (Oscar-only):** Oscar kan också länka och testa båda leverantörerna direkt i Telegram via `/oauth` (eller t.ex. *"länka chatgpt oauth"* / *"anslut x.ai"*). Inklistrad loopback-URL (`?code=...&state=...`) utbyts direkt i minnet, raderas från chatten (`deleteMessage`) och skrivs aldrig till `telegram_jobs.sqlite3`, konversationshistorik eller `audit.jsonl`.

## 2. Refresh ownership

| Route | Ägare | Vad Oscar gör |
|-------|-------|---------------|
| `chatgpt_oauth` | Azom | Ingenting vid vanlig expiry. Vid `needs_reauth`: Återanslut på `/oscar`. |
| `xai_grok_build` | Grok Build | `grok login --device-auth` på hosten. Azom rör inte credential-filen. |
| `xai_api_key` | Oscar | Byt `XAI_API_KEY` i `.env` och starta om tjänsterna. |
| `openrouter` | Oscar | Byt `OPENROUTER_API_KEY` i `.env`. |

## 3. xAI Grok Build

1. Installera Grok Build på hosten. Imagen innehåller inte binären.
2. Kör `grok login --device-auth` som den användare som kör tjänsten, eller använd knappen på `/oscar` (`POST /oscar/models/xai/login`). Sidan frågar om status tills inloggningen är klar eller har misslyckats.
3. Sätt `AZOM_XAI_GROK_BUILD=1` eller `XAI_GROK_BIN=/full/path/grok`. Sätt `XAI_MODEL` vid behov. Azom anropar `grok` en turn med `--prompt-file`, utan `--single` och utan `--permission-mode plan`. Prompten ligger i en temporär fil, inte på argv och inte på stdin. Tom `--tools` betyder inga inbyggda verktyg. Vilotiden nollställs medan sessionen har fasen `streaming_reasoning` eller `streaming_text`. `AZOM_XAI_GROK_HARD_TIMEOUT` är taket, normalt `180` sekunder. Status visar inte ansluten bara för att flaggan är satt. För Telegram fritext: sätt `AZOM_TELEGRAM_MODEL_ROUTE=xai_grok_build`. Det anropet använder `XAI_MODEL` och faller inte vidare. En session-pin från `/model` skickas bara när Telegram-routen, eller första konfigurerade route, är OpenRouter.
4. Starta om `azom-dashboard`, `azom-bot` och `azom-cases-poll.timer`.
5. Testa raden `xai_grok_build` på `/oscar` utan fallback.

Direkt xAI OAuth är inte implementerat. Vänta tills xAI:s klientregistrering, scopes och token-endpoint är verifierade.

## 4. xAI API-nyckel

1. Sätt `XAI_API_KEY` i `.env` (används som opt-in fallback i `config/model_profiles.yaml`, inte som primär före abonnemang eller billig OpenRouter). Sätt inte nyckeln i git.
2. Testa raden `xai_api_key` på `/oscar`. `401` betyder ogiltig nyckel, `403` är `forbidden`, `429` är `rate limit`. Kostnaden loggas som `cost_kind="estimated_external"` i telemetry (räknas inte mot OpenRouter-cap).

## 4b. Modellprofiler & Circuit Breaker

1. På `/oscar` under **Modellprofiler & Monterade modeller** kan Oscar montera rekommenderade modeller per uppgift (alla 9 profiler i `config/model_profiles.yaml`: `cases_classify`, `cases_draft`, `product_copy`, `chat_fast_tools`, `chat_general`, `wp_tool_router`, `wp_code_deep`, `research_planner`, `research_synthesizer`) utan att röra kod. Ändringar sparas i `AZOM_DATA_DIR/model_profiles.override.yaml` och laddas automatiskt i `azom-bot` och `azom-cases-poll`.
2. **Testa slot (utan fallback)** kör alltid exakt den valda slotten utan fallback och förbi kretsbrytaren.
3. Vid tillfälligt fel eller `needs_reauth` öppnas en delad cooldown i `AZOM_DATA_DIR/model_router_health.json` så att en 50-ärendes poll inte fastnar. När credentialen är åtgärdad rensas `OPEN_AUTH` automatiskt, eller manuellt med **Nollställ circuit breaker** på `/oscar` (`POST /oscar/models/breaker/reset`). Läget syns även i `/ops/runtime` och `python -m ecom_ops ops status`.

## 5. OpenRouter-fallback

1. `OPENROUTER_API_KEY` får vara tom när en annan route är konfigurerad.
2. Capen i `config/limits.yaml` (`$100`) gäller bara uppskattad OpenRouter-kostnad.
3. När capen är slut och ingen annan route finns: utkast faller tillbaka till mall. Order och ärenden fungerar ändå.

## 6. Route order

Default är `chatgpt_oauth,xai_grok_build,xai_api_key,openrouter`. Okonfigurerade routes hoppas över.

Innan ChatGPT-testet utan fallback är grönt, sätt i `/opt/azom-agent/.env`:

```dotenv
AZOM_MODEL_ROUTE_ORDER=xai_grok_build,xai_api_key,openrouter
```

Kontrollera vald route i telemetry: action `model_route_selected` med `route_id` och `model`. Fel loggas som `model_route_error` med `error_class` och `error_code`, inte med svarstext.

## 7. Backup

`bin/backup-azom-data.sh` tar inte med `model_oauth/` eller `ssh-keys/`. En vanlig tarball kan inte återställa ChatGPT-sessionen eller de privata SSH-nycklarna.

1. Om off-box-kopia behövs: kopiera katalogen till en krypterad plats som bara Oscar når.
2. Lägg den inte i samma backup som `cases.db`.
3. Efter restore: kontrollera `needs_reauth` och kör **Testa modell** utan fallback.

## 8. Incident: `invalid_grant`

**Symptom:** `/oscar` visar `needs_reauth` `ja`. Utkast går vidare till nästa konfigurerade route, eller till mall om ingen annan route fungerar.

**Gör:**
1. Tryck inte på något som roterar token i en loop. Koden har redan stoppat automatisk refresh.
2. Läs telemetry efter `error_code=invalid_grant` eller `needs_reauth`. Kopiera inte råa rader om de skulle innehålla hemligheter.
3. Öppna **Återanslut** på `/oscar` och godkänn igen.
4. Kör **Testa modell** på `chatgpt_oauth`. Förväntat: `ok`, och `needs_reauth` `nej`.

**`persist_failed`:** Leverantören kan ha roterat token innan Azom hann spara. Återanslut på `/oscar` och återanvänd inte den gamla sessionfilen.

## 9. Kontrollera att rätt route används

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops status
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops ops status
sudo -u azom grep model_route_selected /var/lib/azom/telemetry.jsonl | tail -5
# expect: processen lever, inga tokens visas, och route_id matchar senast aktiva route
```

Dashboardens senaste test på `/oscar` ska matcha samma `route_id`.

## 10. Token safety

**Gör:**
- Behandla refresh-token som en hemlighet med ägare. ChatGPT ägs av Azom. Grok Build ägs av Grok Build.
- Vid `invalid_grant` eller `needs_reauth`: stoppa fler refresh-försök och be Oscar återansluta.
- Sök i loggar efter felklass och `route_id`, inte efter tokensträngar.

**Gör inte:**
- Läsa, kopiera eller rotera Grok Builds `auth.json`.
- Återanvända Gmail, Google Marketing, GSC, Codex CLI eller någon annan applikations OAuth-klient.
- Skriva tokens, authorization codes eller råa provider-svar till logg, telemetry, UI, SQLite eller export.
- Köra ett betalt provideranrop från den här runbooken utan Oscars uttryckliga godkännande.
