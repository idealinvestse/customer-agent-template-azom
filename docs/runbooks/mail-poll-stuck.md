# Driftmanual: Mail-poll har fastnat eller uppgifter har gått ut

**Syfte:** Få `cases poll` att hämta mejl och skapa ärenden igen när e-postuppgifter, OAuth eller brevlådekonfiguration slutat fungera.  
**Målgrupp:** Oscar (`full_admin`) och driftsansvarig.  
**Läs först:** [`PILOT_OPS.md`](../PILOT_OPS.md), [`MAIL_PROVIDERS.md`](../MAIL_PROVIDERS.md) och [`CASES.md`](../CASES.md).

## Ordlista

| Term | Betydelse |
|------|-----------|
| **`cases poll`** | Hämtar oläst kundmejl från konfigurerade brevlådor (`config/mailboxes.yaml`) till `cases.db`. Skickar aldrig kundsvar automatiskt. |
| **`probe_mail()`** | Diagnostisk kontroll i `infrastructure/dashboard/secret_probes.py` som verifierar e-postanslutning utan att avslöja lösenord. |
| **Poller-lease** | Lås/tillståndsfil (`last_case_poll.json`) under `AZOM_DATA_DIR` (`/var/lib/azom` i systemd, `/app/.azom-data` i Docker) som förhindrar parallella poll-krockar. |

## Gör / Gör inte

**Gör:**
- Testa alltid med `python -m ecom_ops cases poll` eller `ops status` innan du startar om timers i blindo.
- Lämna NO/DK-brevlådor (`support_no`, `info_no`, `support_dk`) avstängda (`enabled: false`) i `config/mailboxes.yaml` tills Oscar uttryckligen aktiverar dem med egna uppgifter.

**Gör inte:**
- Skriv aldrig ut `MAIL_PASSWORD`, `SMTP_PASSWORD` eller OAuth-tokens i loggar, chatt eller ärenden.
- Koppla aldrig in FU9 auto-send vid felsökning av mail-pollen.

## Symptom

- Inga nya ärenden skapas från inkommande mejl (kön står stilla)
- `azom-cases-poll.timer` kör men `IngestResult.errors > 0`
- Dashboardens hälsoprobe visar mail = fel (`error`)

## Diagnos

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
journalctl -u azom-cases-poll -n 50 --no-pager

sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops ops status
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops cases poll

sudo -u azom /opt/azom-agent/.venv/bin/python -c "
from infrastructure.dashboard.secret_probes import probe_mail
print(probe_mail().to_dict())
"
# expect: feldetaljer i journal/poll samt probe_mail()-status (ok true/false utan hemligheter)
```

Kontrollera vid behov att rätt variabelnamn (`MAIL_USERNAME`, `MAIL_PASSWORD`, `IMAP_*`, `SMTP_*`) finns definierade i `/opt/azom-agent/.env` utan att skriva ut värdena:

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
sudo -u azom grep -E '^(MAIL_|IMAP_|SMTP_)' /opt/azom-agent/.env | cut -d= -f1
# expect: lista på konfigurerade nyckelnamn utan värden
```

## Åtgärd

1. **Om IMAP/SMTP-lösenord har gått ut eller ändrats:**
   - Uppdatera `MAIL_PASSWORD` / `SMTP_PASSWORD` / IMAP-värd i `/opt/azom-agent/.env` (med `chmod 600`, ägd av `azom:azom`).
   - Starta om dashboard och poll:

   ```bash
   # cwd: /opt/azom-agent (prod systemd)
   # env: AZOM_USE_MOCK=0
   sudo systemctl restart azom-dashboard azom-cases-poll.timer
   # expect: exit 0 och aktiva tjänster
   ```

2. **Om Gmail OAuth-token har återkallats eller gått ut:**
   - Följ [`gmail-oauth-revoked.md`](gmail-oauth-revoked.md).
3. **Om IMAP-servern är tillfälligt nere:**
   - Vänta och övervaka loggar; eskalera till Oscar om avbrottet varar längre än 30 minuter.
4. **Om brevlådekonfigurationen är fel:**
   - Kontrollera värdnamn, port och TLS/SSL i `config/mailboxes.yaml` (utan att aktivera avstängda NO/DK-brevlådor utan Oscars beslut).

## Verifiering

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops cases poll
sudo systemctl status azom-cases-poll.timer --no-pager
# expect: JSON med ok: true, created >= 0, errors: 0 samt aktiv timer
```
