# Driftmanual: WooCommerce webhook inaktiverad

**Syfte:** Återaktivera WooCommerce-webhooks efter upprepade leveransfel eller HMAC-signaturfel (`Woo webhook signature mismatch`).  
**Målgrupp:** Oscar (`full_admin`) och driftsansvarig.  
**Läs först:** [`WOO_WORDPRESS.md`](../WOO_WORDPRESS.md), [`PILOT_OPS.md`](../PILOT_OPS.md) och [`CURRENT_STATE.md`](../CURRENT_STATE.md).

## Ordlista

| Term | Betydelse |
|------|-----------|
| **`/webhooks/woo`** | Dashboardens POST-endpoint som tar emot signerade WooCommerce-händelser och verifierar HMAC-signaturen mot `WOO_WEBHOOK_SECRET`. |
| **`Disabled` i WooCommerce** | WooCommerce stänger automatiskt av en webhook efter flera på varandra följande misslyckade leveranser (t.ex. HTTP 401/5xx/timeout). |
| **Systemd vs Docker** | Under Ubuntu systemd kör dashboarden bakom Caddy/Nginx mot `127.0.0.1:8080` med `.env` i `/opt/azom-agent/.env`. Under Docker Compose läses miljöfilen av containern med data i `/app/.azom-data`. |

## Gör / Gör inte

**Gör:**
- Verifiera både att `WOO_WEBHOOK_SECRET` matchar exakt mellan WooCommerce och `/opt/azom-agent/.env` och att HTTPS-endpointen når fram utan proxy-blockering.
- Testa alltid med WooCommerces inbyggda leveranslogg efter återaktivering.

**Gör inte:**
- Skriv aldrig ut `WOO_WEBHOOK_SECRET` i chatt, ärenden eller skärmdumpar.
- Stäng aldrig av HMAC-signaturverifieringen i `infrastructure/dashboard/webhooks.py`.

## Symptom

- Inga nya order-/produkt-events kommer in i dashboarden
- *wp-admin → WooCommerce → Inställningar → Avancerat → Webhooks* visar status **Disabled** (Inaktiverad)
- Loggarna visar `Woo webhook signature mismatch` eller inga webhook-rader alls

## Diagnos

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8080/webhooks/woo
# expect: 405 (GET inte tillåtet på POST-route) — inte 404 eller 502/500

sudo -u azom grep -E '^WOO_WEBHOOK_SECRET=' /opt/azom-agent/.env | cut -d= -f1
journalctl -u azom-dashboard -n 100 --no-pager | grep -i webhook || true
# expect: nyckelnamnet WOO_WEBHOOK_SECRET finns definierat och loggen visar ev. signatur-/leveransfel
```

## Åtgärd

1. **Om hemligheten ändrats i WooCommerce men inte i `/opt/azom-agent/.env`:**
   - Uppdatera `WOO_WEBHOOK_SECRET=<nytt värde från WooCommerce>` i `/opt/azom-agent/.env` (`chmod 600`, `azom:azom`).
   - Starta om dashboarden:

   ```bash
   # cwd: /opt/azom-agent (prod systemd)
   # env: AZOM_USE_MOCK=0
   sudo systemctl restart azom-dashboard
   # expect: exit 0 och azom-dashboard active
   ```

2. **Om webhooken är `Disabled` i WooCommerce:**
   - Öppna *wp-admin → WooCommerce → Inställningar → Avancerat → Webhooks*.
   - Redigera den inaktiverade webhooken → sätt **Status: Active** → klicka **Spara ändringar**.
3. **Om `/webhooks/woo` returnerar `404` eller `502`:**
   - Kontrollera att `azom-dashboard` körs (`systemctl status azom-dashboard`) och att Caddy/Nginx skickar `https://dashboard.azom.no/webhooks/woo` till `127.0.0.1:8080`.

## Verifiering

Kör en testleverans från WooCommerce (*Redigera webhook → Deliver log → Send test*) eller skapa en testorder i staging/testläge och följ dashboardloggen:

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
journalctl -u azom-dashboard -n 30 --no-pager | grep -i webhook
# expect: HTTP 200 för inkommande Woo-webhook utan signaturfel
```
