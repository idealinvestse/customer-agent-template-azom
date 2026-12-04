# Driftmanual: Dashboard-inloggning rate-limited (HTTP 429)

**Syfte:** Låsa upp webbpanelen efter för många misslyckade inloggningsförsök och hitta orsaken till upprepade `429`-svar.  
**Målgrupp:** Oscar (`full_admin`) och driftsansvarig.  
**Läs först:** [`PILOT_OPS.md`](../PILOT_OPS.md) och [`CURRENT_STATE.md`](../CURRENT_STATE.md).

## Ordlista

| Term | Betydelse |
|------|-----------|
| **`_LOGIN_WINDOW_SEC` / `_LOGIN_MAX_FAILURES`** | In-memory spärr i `infrastructure/dashboard/auth.py` som blockerar efter `10` misslyckade försök inom `300` sekunder (`5` minuter). |
| **HTTP `429`** | *"Too many failed login attempts"* — tillfällig blockering per klient-IP tills fönstret löper ut eller `azom-dashboard` startas om. |
| **Systemd vs Docker** | Under Ubuntu systemd körs webbpanelen via `azom-dashboard.service` (loggar i `journalctl -u azom-dashboard` / `/var/log/azom`, `.env` i `/opt/azom-agent/.env`). Under Docker Compose startas motsvarande container om med `docker compose restart`. |

## Gör / Gör inte

**Gör:**
- Kontrollera först om det rör sig om ett automatiserat healthcheck-/proxy-anrop med fel Basic Auth-uppgifter eller ett verkligt brute-force-försök.
- Starta om `azom-dashboard` endast när en behörig operatör (Oscar/Jonatan) måste logga in akut.

**Gör inte:**
- Skriv aldrig ut `DASHBOARD_PASSWORD`, `DASHBOARD_OSCAR_PASSWORD` eller `DASHBOARD_SECRET_KEY` i loggar eller terminalutskrifter.
- Stäng aldrig av fail2ban eller HTTP-rate-limiting för att dölja återkommande felaktiga healthchecks.

## Symptom

- Webbpanelen returnerar HTTP `429` (`"Too many failed login attempts"`)
- Behörig användare kan inte logga in ens med rätt lösenord

## Diagnos

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
journalctl -u azom-dashboard -n 200 --no-pager | grep -i -E "429|auth|login" || true
# expect: rader som visar om 429 kommer från en lokal proxy/monitor eller extern IP
```

Kontrollera att förväntade lösenordsnycklar finns konfigurerade i `/opt/azom-agent/.env` utan att skriva ut värdena:

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
sudo -u azom grep -E '^DASHBOARD_(OSCAR_)?PASSWORD' /opt/azom-agent/.env | cut -d= -f1
# expect: DASHBOARD_PASSWORD och/eller DASHBOARD_OSCAR_PASSWORD (samt ev. _HASH) listade
```

## Åtgärd

1. **Vänta 5 minuter (rekommenderad standard):** Rate-limit-fönstret är `300` sekunder och återställs automatiskt.
2. **Om akut (Oscar eller Jonatan behöver komma in direkt):** Starta om webbpanelen (nollställer in-memory-räknaren i `auth.py`):

   ```bash
   # cwd: /opt/azom-agent (prod systemd)
   # env: AZOM_USE_MOCK=0
   sudo systemctl restart azom-dashboard
   # expect: exit 0 och azom-dashboard active
   ```

3. **Om felet återkommer:** Säkerställ att externa övervakningsprober anropar `/live`, `/health` eller `/ready` (som är publika utan Basic Auth) i stället för skyddade sidor med fel lösenord.

## Verifiering

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
curl -fsS http://127.0.0.1:8080/live
curl -sS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8080/login
# expect: {"ok": true, ...} från /live och HTTP 200 från /login
```
