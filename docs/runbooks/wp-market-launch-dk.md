# Driftmanual: Lansering av dansk butik (`azom.dk`) från `azom.no`

**Syfte:** Steg-för-steg-guide för att provisionera `staging.azom.dk`, klona och nollställa produktionsdata från `azom.no` (hård radering av norska ordrar/PII och hemligheter), installera danska språkpaket, verifiera dansk e-handels- och Omnibus-efterlevnad samt genomföra en kontrollerad go-live cutover till `azom.dk`.  
**Målgrupp:** Oscar (`full_admin`, drift, hemligheter, kloning, cutover) och Jonatan (`viewer`, verifiering av översättning och dansk butiksupplevelse på `staging.azom.dk`).  
**Läs först:** [`CURRENT_STATE.md`](../CURRENT_STATE.md), [`WORDPRESS_OPS.md`](../WORDPRESS_OPS.md), [`wp-ops-staging-mirror.md`](wp-ops-staging-mirror.md) och [`COMPLIANCE.md`](../COMPLIANCE.md).

> **Läs detta först:** Skripten (`bin/wp-market-clone.sh`, `bin/wp-i18n-sync.sh`), Nginx-mallen (`infrastructure/nginx/staging.azom.dk.conf`) och exempelregistret (`config/wp_sites.dk.example.yaml`) är levererade i repot. Själva provisioneringen av DK-värden, DNS/TLS, hemligheter i `/opt/azom-agent/.env`, aktivering av danska betalväxlar och go-live cutover är en **mänsklig driftgate som ägs av Oscar**.

## Ordlista

- **Marknadskloning (`bin/wp-market-clone.sh`):** Kloning från `azom.no` till en isolerad dansk staging-miljö (`staging.azom.dk`) med **hård radering** (inte enbart anonymisering) av norska ordrar, kunder, recensioner, webhooks, API-nycklar och spårningstaggar.
- **Staging-kopia (`azom-dk-staging`):** Isolerad dansk staging-miljö på `https://staging.azom.dk` bakom Basic Auth, `X-Robots-Tag: noindex, nofollow, noarchive` och MU-pluginet `azom-staging-guard.php`.
- **Fail-closed:** Säkerhetsprincip där skript och tjänster alltid avbryter om en miljöflagga, värdmatchning eller godkännandeflagga saknas.
- **Omnibus-direktivet (Markedsføringsloven § 9a):** EU-/dansk lagregel som kräver att rea- och "før"-priser baseras på lägsta pris de senaste 30 dagarna; norska reapriser och prishistorik får inte föras över blint till `azom.dk`.
- **Cutover (`--unharden-for-prod`):** Kontrollerad övergång från härdad `staging.azom.dk` till publik `azom.dk`, låst med `--confirm-host` och `--i-verified-dk-readiness`.
- **`AZOM_DATA_DIR`:** Datakatalog för Azom-agentens lokala tillstånd — `/var/lib/azom` under systemd (`/opt/azom-agent` för kod, `/var/log/azom` för loggar) respektive `/app/.azom-data` under Docker Compose.

## Gör / Gör inte (säkerhetsregler)

**Gör:**
- Kör alltid `bin/wp-market-clone.sh --dry-run` och `bin/wp-i18n-sync.sh --dry-run` först och granska planen innan `--execute`.
- Använd helt isolerade hemligheter för DK (`WP_SECRET_AZOM_DK{,_STAGING}`, `WOO_SECRET_AZOM_DK{,_STAGING}`, `WP_BRIDGE_SECRET_AZOM_DK{,_STAGING}`).
- Använd en dedikerad WordPress-värd (host-managed eller separat VPS på minst **Hetzner CPX31: 4 vCPU, 8 GB RAM** — aldrig Azom-agentens 4 GB CX22/CPX21).
- Kontrollera att norska ordrar, kundtabeller, webhooks och analytics/pixlar är helt tömda innan översättning och testning startar.
- Låt Jonatan och Oscar granska hela den danska butiken manuellt på `https://staging.azom.dk` (startsida, produkt, `/butik/`, `/kurv/`, `/kasse/`, juridiska sidor) innan cutover.

**Gör inte:**
- Dela aldrig databas, `AZOM_BRIDGE_SECRET`, `AZOM_OPS_VAULT_DIR` eller `/wp-content/uploads/` permanent mellan `azom.no` och `azom.dk`.
- Behåll aldrig norska kundordrar, norska betalnycklar (Vipps/Klarna NO/Stripe NO) eller norska GA4/GTM/Meta-ID:n på `azom.dk`.
- Aktivera aldrig `support_dk` i `config/mailboxes.yaml` innan Oscar har lagt in fungerande danska mejluppgifter och godkänt aktivering skriftligen.
- Lämna aldrig `azom-staging-guard.php`, `WP_ENVIRONMENT_TYPE='staging'`, `blog_public=0` eller Nginx `Basic Auth`/`X-Robots-Tag: noindex` kvar efter go-live cutover till `azom.dk`.

**Bra exempel:**
- `staging.azom.dk` kör på egen databas med `WP_ENVIRONMENT_TYPE='staging'`, tomma HPOS-ordrar, rensade `wc_webhooks`, `da_DK`/`DK`/`DKK`, egen `AZOM_BRIDGE_SECRET` och Nginx Basic Auth tills hela den danska översättningen är godkänd.

**Dåligt exempel:**
- Man kopierar `azom.no` direkt till publik `azom.dk` med `blog_public=1`, aktiva norska webhooks och norska Meta/GA4-pixlar så att dansk testtrafik förorenar `azom.no`-attribution och skickar norska kundmejl.

---

## 1. Arkitektur och rollfördelning

Lanseringen följer samma isoleringsprincip som staging-speglingen men lägger till en hård marknadsrensning för att separera norsk och dansk juridisk enhet:

```text
azom.no (läskälla, orörd)
   │  bin/wp-market-clone.sh (--dry-run -> --execute)
   ▼
staging.azom.dk (härdad DK-staging: 0 NO-ordrar, da_DK, DK/DKK, Basic Auth + staging-guard)
   │  bin/wp-i18n-sync.sh + översättningspipeline (Bridge i18n / SEO / Woo)
   ▼
Mänsklig kontroll & godkännande (Jonatan + Oscar)
   │  Verifiering av språk, priser i DKK, Omnibus, juridik, /kurv/ & /kasse/
   ▼
azom.dk (publik produktion — endast Oscar: --unharden-for-prod + DNS/TLS/betalning/frakt)
```

- **Oscar (`full_admin`):** Äger serverprovisionering, DNS/TLS, `AZOM_DATA_DIR/wp_sites.yaml`, hemligheter i `/opt/azom-agent/.env`, `bin/wp-market-clone.sh --execute`, `bin/wp-i18n-sync.sh --execute`, live-flaggor och `--unharden-for-prod` cutover.
- **Jonatan (`viewer`):** Granskar `https://staging.azom.dk`, verifierar danskt språk, produktpriser och juridiska sidor samt lämnar staging-godkännande (`wp staging-approve`).
- **Agent (`operator`):** Får aldrig självgodkänna staging eller köra produktionscutover.

---

## 2. Provisionera `staging.azom.dk`, proxy och hemligheter (Oscar)

### Steg 1: Registrera DK-paret i `AZOM_DATA_DIR/wp_sites.yaml`

Kopiera och slå ihop posterna från `config/wp_sites.dk.example.yaml` (`azom-dk` ↔ `azom-dk-staging`) till agentens runtime-register `/var/lib/azom/wp_sites.yaml` (under systemd) eller `/app/.azom-data/wp_sites.yaml` (under Docker). Behåll `azom-no` och `azom-no-staging` i samma fil så att alla fyra sajter är registrerade i två symmetriska 1:1-par.

### Steg 2: Konfigurera `wp-config.php` på `staging.azom.dk`

Lägg in ovanför `"That's all, stop editing!"` i `staging.azom.dk` `wp-config.php` (egen databas + egen 64-teckens hemlighet):

```php
define('WP_ENVIRONMENT_TYPE', 'staging');
define('AZOM_BRIDGE_ENV', 'staging');
define('AZOM_OPS_VAULT_DIR', '/var/azom-ops-vault');
define('AZOM_BRIDGE_SECRET', '<64-teckens-hemlighet-endast-dk-staging>');
define('AZOM_BRIDGE_ALLOWED_IPS', '<AZOM_AGENT_IP>/32');
```

Generera unika 64-teckens hemligheter (en för `staging.azom.dk`, en separat senare för live `azom.dk`):

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: ingen (lokal slumpgenerator)
python3 -c "import secrets; print(secrets.token_hex(32))"
# expect: 64 gemena hex-tecken (spara aldrig i git)
```

### Steg 3: Lägg in Nginx-skydd för `staging.azom.dk`

Använd `infrastructure/nginx/staging.azom.dk.conf`, ersätt `<AZOM_AGENT_IP>` med Azom-agentens fasta IPv4-adress och skapa `/etc/nginx/htpasswd-staging-azom-dk`. Mallen blockerar indexering (`X-Robots-Tag: noindex, nofollow, noarchive`), kräver Basic Auth för mänskliga granskare, undantar `<AZOM_AGENT_IP>/32` på `/wp-json/{azom-ops/v1,wp/v2,wc/v3}/`, saknar permanent proxy-fallback till `azom.no`-uploads och markerar danska WooCommerce-sökvägar (`/kurv/`, `/kasse/`, `/min-konto/`) som `no-cache`.

### Steg 4: Konfigurera isolerade DK-hemligheter i `/opt/azom-agent/.env`

Lägg in DK-hemligheterna i `/opt/azom-agent/.env` (skyddade processflaggor som `AZOM_WP_STAGING_DEPLOY_ENABLED`, `AZOM_WP_STAGING_FIRST_REQUIRED`, `AZOM_WP_STAGING_SAFETY_REQUIRED` och `AZOM_WP_ALLOW_PROD_PAGE_PUBLISH` kan inte ändras via dashboardens formulär):

```dotenv
WP_SECRET_AZOM_DK_STAGING=<dk-staging-wp-user:dk-staging-app-password>
WP_BRIDGE_SECRET_AZOM_DK_STAGING=<64-teckens-hemlighet-dk-staging>
WOO_SECRET_AZOM_DK_STAGING=<dk-staging-ck:dk-staging-cs>

# Fylls i först vid go-live cutover (aldrig samma som staging eller NO)
WP_SECRET_AZOM_DK=
WP_BRIDGE_SECRET_AZOM_DK=
WOO_SECRET_AZOM_DK=
```

---

## 3. Klona `azom.no` → `staging.azom.dk` med hård nollställning (`bin/wp-market-clone.sh`)

Skapa en icke-committad konfigurationsfil `/etc/azom/dk-clone.env` (`chmod 600`):

```dotenv
SYNC_MODE=ssh
SOURCE_SSH_TARGET=azom-reader@no-host.example
SOURCE_WP_PATH=/var/www/azom.no
TARGET_WP_PATH=/var/www/staging.azom.dk
SOURCE_URL=https://azom.no
TARGET_URL=https://staging.azom.dk
SOURCE_DB_NAME=azom_no_prod_db
TARGET_DB_NAME=azom_dk_staging_db
TARGET_LOCALE=da_DK
TARGET_COUNTRY=DK
TARGET_CURRENCY=DKK
TARGET_ADMIN_EMAIL=staging-noreply@azom.dk
PROD_TARGET_URL=https://azom.dk
```

### Steg 1: Torrkör kloningen (obligatoriskt först)

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: konfiguration laddas via --config /etc/azom/dk-clone.env (dry-run gör inga ändringar)
bash bin/wp-market-clone.sh --config /etc/azom/dk-clone.env --dry-run
# expect: alla pre-flight-kontroller passerar och steg 1-5 skrivs ut med [DRY-RUN]
```

### Steg 2: Kör kloning och hård rensning

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: konfiguration laddas via --config /etc/azom/dk-clone.env (körs på DK-staging-värden)
bash bin/wp-market-clone.sh --config /etc/azom/dk-clone.env --execute
# expect: "Market clone and safety hardening complete (https://staging.azom.dk, locale=da_DK, cloned_at=...)"
```

**Vad `bin/wp-market-clone.sh --execute` garanterar (före `rsync` och MU-plugin):**
1. **Hård radering av norsk PII och ordrar (GDPR Art. 5(1)(c)):** Tömer HPOS-tabeller (`wc_orders`, `wc_order_addresses`, `wc_orders_meta`, `wc_order_operational_data`, `wc_order_stats`, `wc_order_*_lookup`, `wc_customer_lookup`), `woocommerce_order_items*`, `woocommerce_sessions`, `woocommerce_payment_tokens*`, legacy `shop_order*`, ordernoteringar/recensioner (om inte `--keep-reviews`), alla icke-admin-användare, kopierade `_application_passwords` samt formulärinlägg (Flamingo/Elementor/WPForms).
2. **Hård radering av API-nycklar, webhooks och köer:** Raderar `woocommerce_api_keys`, `wc_webhooks` (helt raderade, inte pausade), `actionscheduler_actions`/`logs`, `azom_ops_nonces` och `cron`.
3. **Avväpning av NO + DK betalväxlar och frakt/ERP:** Avväpnar alla 11 befintliga nordiska betalväxlar plus danska betalväxlar (`MobilePay`, `QuickPay`, `PensoPay`, `AltaPay`, `Bambora`, `Anyday`, `ViaBill`) samt frakt-/ERP-tillägg (`Bring`, `PostNord`, `Shipmondo`, `Webshipper`, `Tripletex`, `Fiken`, `e-conomic`).
4. **Rensning av analytics, pixlar, samtycke och SMTP:** Tar bort `gtm4wp-options`, `woocommerce_google_analytics_settings`, `pys_*`, `wc_facebook_*`, `cookiebot-*`, `cmplz_*`, `wp_mail_smtp`, `fluentmail-settings`, `klaviyo_settings` och pekar om `admin_email` + Woo-mejl till `TARGET_ADMIN_EMAIL`.
5. **URL-omskrivning och dansk baslinje:** Serialiseringssäker `search-replace` (`azom.no` → `staging.azom.dk` inkl. Elementor-JSON), installerar `da_DK`, sätter `DK`/`DKK`/`right_space`/`.`/`,`, nollställer kopierade norska fraktzoner och momssatser samt installerar `azom-staging-guard.php`.

---

## 4. Språkpaket och bulk-kompilering (`bin/wp-i18n-sync.sh`)

Efter kloning (eller när stora `.po`-kataloger > 512 KiB uppdaterats) installeras och kompileras danska gettext-kataloger (`.mo`, WP 6.5+ `.l10n.php` och Jed `.json --no-purge`):

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: ingen (torrkörning)
bash bin/wp-i18n-sync.sh --path /var/www/staging.azom.dk --locale da_DK --dry-run
# expect: [DRY-RUN]-rader för core/plugin/theme language install samt make-mo/make-php/make-json --no-purge
```

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: körs på DK-staging-värden
bash bin/wp-i18n-sync.sh --path /var/www/staging.azom.dk --locale da_DK --execute
# expect: "Bulk i18n sync complete (/var/www/staging.azom.dk, locale=da_DK)."
```

Verifiera därefter att staging-kopian rapporterar grönt innan agent- eller översättningsjobb körs:

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: AZOM_USE_MOCK=0
python -m ecom_ops --actor jonatan wp staging-status --id azom-dk
# expect: JSON med staging_site_id="azom-dk-staging" och staging_safety.safe_for_staging_deploy=true
```

---

## 5. Checklista: Dansk e-handel, Omnibus-regler & cache-bypass

Innan `--unharden-for-prod` får köras måste Oscar och Jonatan verifiera samtliga punkter på `https://staging.azom.dk`:

1. **Valuta, moms och företagsidentitet:**
   - Alla priser konverterade till **DKK** (`woocommerce_currency=DKK`, `woocommerce_default_country=DK`, `25%` dansk moms konfigurerad i WooCommerce Tax).
   - Danskt **CVR-nr**, dansk bolags-/returadress och `@azom.dk`-kontaktadresser ersätter alla norska `org.nr`/`MVA`/`azom.no`-referenser i sidfot, villkor, integritetspolicy och e-postmallar.
2. **Dansk konsumenträtt & EU Omnibus-direktivet (Markedsføringsloven § 9a):**
   - Handelsbetingelser och retursidor följer dansk rätt (**14 dages fortrydelsesret** enligt Forbrugeraftaleloven och **2 års reklamationsret** enligt Købeloven — inte norsk Angrerettloven/Forbrukerkjøpsloven).
   - **Omnibus 30-dagarsregel:** Rensa eller verifiera alla kopierade `sale_price`-fält innan lansering så att nya danska produkter inte visar falska "før"-priser utan 30 dagars historiskt lägsta pris på `azom.dk`.
3. **Betalning, frakt och e-post:**
   - Aktivera danska betalväxlar (t.ex. **MobilePay**, **Klarna DK**, **Stripe/Dankort**) med egna DK-nycklar; kontrollera att **Vipps** och norska nycklar är borttagna.
   - Konfigurera danska fraktzoner och speditörer (**GLS**, **PostNord**, **DAO**) i DKK.
   - Konfigurera dansk SMTP från `@azom.dk` med verifierad **SPF, DKIM och DMARC**.
   - Lämna `support_dk` i `config/mailboxes.yaml` på `enabled: false` tills Oscar har lagt in mejluppgifter och godkänt aktivering.
4. **Analytics, samtycke och SEO:**
   - Lägg in nya danska **GA4**, **GTM**, **Google Ads**, **Meta Pixel** och **Cookiebot/Complianz**-ID:n (aldrig `azom.no`-ID:n).
   - Verifiera danska WooCommerce-slugs (`/butik/`, `/kurv/`, `/kasse/`, `/min-konto/`) samt att kanoniska URL:er och `hreflang` pekar rätt.
5. **Cache-bypass för dansk WooCommerce (Nginx / LiteSpeed / Varnish / CDN):**
   - Bekräfta att sidcache **alltid förbigås** för `/kurv/`, `/kasse/`, `/min-konto/`, query-parametrarna `?wc-ajax=` / `?add-to-cart=` samt cookies `woocommerce_items_in_cart`, `woocommerce_cart_hash` och `wp_woocommerce_session_*`.

---

## 6. Go-live cutover till `azom.dk` (endast Oscar)

### Steg 1: Förbered `wp-config.php` på produktionsvärden `azom.dk`

1. Sätt `define('WP_ENVIRONMENT_TYPE', 'production');` och `define('AZOM_BRIDGE_ENV', 'production');` (och säkerställ att `AZOM_STAGING_GUARD_FORCE` inte är satt).
2. Rotera till en ny, unik 64-teckens `AZOM_BRIDGE_SECRET` för produktion (`WP_BRIDGE_SECRET_AZOM_DK`) och verifiera att `AZOM_OPS_VAULT_DIR` ligger utanför webroot (`/var/azom-ops-vault`).

### Steg 2: Torrkör cutover-kommandot

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: konfiguration laddas via --config /etc/azom/dk-clone.env (kräver WP_ENVIRONMENT_TYPE='production')
bash bin/wp-market-clone.sh --config /etc/azom/dk-clone.env \
  --unharden-for-prod --confirm-host azom.dk --i-verified-dk-readiness --dry-run
# expect: [DRY-RUN]-plan för borttagning av azom-staging-guard.php, URL-omskrivning staging.azom.dk -> azom.dk, blog_public=1 och cache-flush
```

### Steg 3: Kör cutover och växla Nginx till publik produktion

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: körs på produktionsvärden azom.dk av Oscar
bash bin/wp-market-clone.sh --config /etc/azom/dk-clone.env \
  --unharden-for-prod --confirm-host azom.dk --i-verified-dk-readiness --execute
# expect: "Cutover unharden complete (https://azom.dk)."
```

Slutför därefter de sista manuella stegen i produktion:
1. Ta bort HTTP Basic Auth och `X-Robots-Tag: noindex, nofollow, noarchive` i produktionens Nginx/Caddy-vhost för `azom.dk` (behåll alltid `deny all` på `/wp-content/azom-ops-vault/` och `wp-config.php` samt cache-bypass på `/kurv/`, `/kasse/`, `/min-konto/`).
2. Skapa produktionens WP Application Password (`WP_SECRET_AZOM_DK`) och WooCommerce REST-nyckel (`WOO_SECRET_AZOM_DK`) och spara i `/opt/azom-agent/.env`.
3. Verifiera publik tillgänglighet, `robots.txt` och Bridge-hälsa (värdpinning `home_host == "azom.dk"`):

```bash
# cwd: /opt/azom-agent (prod)
# env: AZOM_USE_MOCK=0
curl -sI https://azom.dk/ | grep -iE 'HTTP/|x-robots-tag|www-authenticate'
# expect: HTTP/2 200 utan WWW-Authenticate och utan X-Robots-Tag: noindex
```

```bash
# cwd: /opt/azom-agent (prod)
# env: AZOM_USE_MOCK=0, AZOM_WP_BRIDGE_ENABLED=1
python -m ecom_ops --actor oscar wp staging-status --id azom-dk
# expect: JSON med paired=true, production_site_id="azom-dk", staging_site_id="azom-dk-staging"
```

### Nödstopp (Kill-Switch)

Vid fel efter lansering, sätt `AZOM_WP_DEPLOY_KILL=1` (och vid behov `AZOM_SEO_KILL=1`) i `/opt/azom-agent/.env` och starta om tjänsterna (`sudo systemctl restart azom-dashboard azom-bot`). Alla live Bridge- och deploy-skrivningar stoppas omedelbart fail-closed.
