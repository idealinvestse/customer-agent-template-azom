# Driftmanual: Gmail OAuth refresh-token återkallad

**Syfte:** Återställa Gmail-kopplingen när refresh-token har återkallats (`revoked`) eller löpt ut.  
**Målgrupp:** Oscar (`full_admin`) och Jonatan (`viewer`, vid samtycke i Google-kontot).  
**Läs först:** [`V2_OAUTH_GMAIL.md`](../V2_OAUTH_GMAIL.md), [`MAIL_PROVIDERS.md`](../MAIL_PROVIDERS.md) och [`CURRENT_STATE.md`](../CURRENT_STATE.md).

## Ordlista

| Term | Betydelse |
|------|-----------|
| **`oauth/gmail.json`** | Sparade OAuth2-tokens för Gmail under `AZOM_DATA_DIR` (`/var/lib/azom/oauth/gmail.json` i systemd, `/app/.azom-data/oauth/gmail.json` i Docker). |
| **`invalid_grant`** | OAuth2-fel från Google som betyder att refresh-token har återkallats eller gått ut och kräver ny inloggning. |
| **Tokenisolering** | Gmail OAuth får aldrig återanvändas för Google Marketing (`google_marketing`), Search Console (`gsc`) eller modellroutern (`chatgpt_oauth`). |

## Gör / Gör inte

**Gör:**
- Återanslut via webbpanelens dedikerade Gmail-flöde (`/oauth/gmail/start`).
- Starta om `azom-dashboard` och `azom-cases-poll.timer` efter att nya tokens har sparats.

**Gör inte:**
- Logga, exportera eller klistra in `access_token`, `refresh_token` eller `authorization code` i chatt eller ärenden.
- Återanvänd Gmail OAuth-klienten för Google Ads/GA4/GSC eller OpenAI SIWC.

## Symptom

- Mail-pollen misslyckas med `"invalid_grant"` eller `"Token has been expired or revoked"`
- Gmail OAuth-proben visar `"missing"` trots att tokens fanns tidigare
- `AZOM_DATA_DIR/oauth/gmail.json` finns men automatisk token-förnyelse fungerar inte

## Diagnos

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0 (AZOM_DATA_DIR=/var/lib/azom; i Docker Compose: /app/.azom-data)
ls -la /var/lib/azom/oauth/gmail.json

sudo -u azom /opt/azom-agent/.venv/bin/python -c "
from ecom_ops.oauth.gmail import GmailOAuthStore
s = GmailOAuthStore()
print('has_tokens:', s.has_tokens())
b = s.load_tokens()
if b:
    print('email:', b.email, 'expires_at:', b.expires_at)
"

journalctl -u azom-cases-poll -n 100 --no-pager | grep -i -E 'oauth|invalid_grant|revoked'
# expect: bekräftar om gmail.json saknas eller om Google svarar med invalid_grant
```

## Åtgärd

1. **Rensa gammal eller korrupt tokenfil först (om den redan ligger kvar med fel):**

   ```bash
   # cwd: /opt/azom-agent (prod systemd)
   # env: AZOM_USE_MOCK=0
   sudo rm -f /var/lib/azom/oauth/gmail.json
   # expect: gammal tokenfil borttagen så ny auktorisering inte krockar
   ```

2. **Återauktorisera via webbpanelen:**
   - Öppna `https://<dashboard-host>/oauth/gmail/start` (inloggad i webbpanelen).
   - Logga in med rätt Google-konto → godkänn begärda Gmail-scopes.
   - Callbacken `/oauth/gmail/callback` sparar ny token i `/var/lib/azom/oauth/gmail.json` (respektive `/app/.azom-data/oauth/gmail.json` i Docker).

3. **Lokal test i mock-läge (endast dev/verifiering, inte produktion):**

   ```bash
   # cwd: repo root (dev)
   # env: AZOM_USE_MOCK=1
   python -c "
   from ecom_ops.oauth.gmail import GmailOAuthStore
   GmailOAuthStore().mock_connect()
   print('Mock tokens saved')
   "
   # expect: utskriften "Mock tokens saved" i lokal mock-datakatalog
   ```

4. **Starta om berörda tjänster (prod):**

   ```bash
   # cwd: /opt/azom-agent (prod systemd)
   # env: AZOM_USE_MOCK=0
   sudo systemctl restart azom-dashboard azom-cases-poll.timer
   # expect: exit 0 och båda enheterna aktiva
   ```

## Verifiering

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops cases poll
# expect: JSON med ok: true utan invalid_grant eller OAuth-fel
```

Kontrollera även `/ops/runtime` (Oscar) eller `python -m ecom_ops ops status` så att OAuth-TTL ser frisk ut.

## Förebyggande

- Google kan återkalla refresh-tokens i testläge (7 dagar) eller efter 6 månaders inaktivitet — håll OAuth-appen publicerad i produktion och bevaka OAuth-TTL i `/ops/runtime`.
