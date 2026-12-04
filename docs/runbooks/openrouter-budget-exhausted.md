# Driftmanual: OpenRouter-budgeten slut

**Syfte:** Hantera att OpenRouter-capen (`$100` i `config/limits.yaml`) är nådd utan att tappa order-, ärende- eller modellverktyg.  
**Målgrupp:** Oscar (`full_admin`) och driftsansvarig.  
**Läs först:** [`PILOT_OPS.md`](../PILOT_OPS.md), [`CURRENT_STATE.md`](../CURRENT_STATE.md) och [`MODEL_ROUTER.md`](../MODEL_ROUTER.md).

## Ordlista

| Term | Betydelse |
|------|-----------|
| **`openrouter_cap`** | Månads-/rullande gräns i `config/limits.yaml` (standard `100` USD) enbart för uppskattad OpenRouter-kostnad. Extern webb-research har egen isolerad cap (`25.0` USD i `config/research.yaml`). |
| **`llm_budget_skip`** | Telemetry-händelse när ett OpenRouter-anrop hoppas över för att budgettaket nåtts och ingen annan modellroute är aktiv. |
| **Systemd vs Docker** | Under Ubuntu systemd ligger telemetry i `/var/lib/azom/telemetry.jsonl` och kod/config i `/opt/azom-agent`. Under Docker Compose ligger data i `/app/.azom-data`. |

## Gör / Gör inte

**Gör:**
- Kontrollera om `chatgpt_oauth` eller `xai_grok_build` finns tillgängliga (deras `cost_usd` är `0` och räknas inte mot OpenRouter-capen; se [`model-oauth.md`](model-oauth.md)).
- Rensa/rotera gammal telemetry med `ops gc` eller `rotate_telemetry` innan du höjer taket i onödan.

**Gör inte:**
- Höj inte `openrouter_cap` utan Oscars godkännande.
- Anta inte att ärendehämtning eller orderverktyg stannar — de fortsätter fungera med mall-fallback för utkast.

## Symptom

- Endast OpenRouter är konfigurerad: LLM-utkast/klassificering hoppas över (`llm_budget_skip` i telemetry)
- Telegram-boten svarar med *"OpenRouter-budgeten är slut just nu"* när ingen annan route är konfigurerad
- Webbpanelen visar budget nära/vid taket (`$100`)
- ChatGPT OAuth eller xAI kan fortfarande svara eftersom de inte räknas mot OpenRouter-capen

## Diagnos

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops kpis --days 7
sudo -u azom grep llm_budget_skip /var/lib/azom/telemetry.jsonl | tail -5 || true
# expect: visar used_usd mot cap_usd samt ev. senaste llm_budget_skip-händelser
```

## Åtgärd

1. **Byt eller återanslut primär abonnemangsroute (rekommenderat, `$0` OpenRouter-kostnad):**
   - Öppna `/oscar` och verifiera `chatgpt_oauth` eller `xai_grok_build` enligt [`model-oauth.md`](model-oauth.md).
2. **Höj cap tillfälligt (endast Oscar):**
   - Ändra `openrouter_cap: 150` i `/opt/azom-agent/config/limits.yaml` (eller sätt `OPENROUTER_CAP_USD=150` i `/opt/azom-agent/.env`).
   - Starta om berörda tjänster:

   ```bash
   # cwd: /opt/azom-agent (prod systemd)
   # env: AZOM_USE_MOCK=0
   sudo systemctl restart azom-dashboard azom-bot azom-cases-poll.timer
   # expect: exit 0 och tjänsterna aktiva med ny budgetgräns
   ```

3. **Rotera och rensa gammal telemetry:**

   ```bash
   # cwd: /opt/azom-agent (prod systemd)
   # env: AZOM_USE_MOCK=0
   sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops --actor oscar ops gc
   sudo -u azom /opt/azom-agent/.venv/bin/python -c "
   from ecom_ops.telemetry import rotate_telemetry
   print(rotate_telemetry(retention_days=30))
   "
   # expect: roterade loggar och rensade telemetry-poster äldre än 30 dagar
   ```

4. **Byt till billigare OpenRouter-modell vid behov:**
   - Sätt t.ex. `OPENROUTER_MODEL=meta-llama/llama-3.1-8b-instruct` (eller motsvarande monterad slot i `/oscar` → **Modellprofiler & Monterade modeller**) och starta om tjänsterna.

## Verifiering

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops status
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops ops status
# expect: budgetstatus OK och inga nya llm_budget_skip-fel
```
