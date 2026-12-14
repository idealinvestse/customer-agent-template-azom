# Driftmanual: WordPress Staging-kopia (`staging.azom.no`) och Promotion-flöde

**Syfte:** Komplett steg-för-steg-guide för att sätta upp en isolerad staging-kopia av `azom.no` (`staging.azom.no`), synka produktionsdata säkert, skydda staging med proxy- och WooCommerce-spärrar samt köra det obligatoriska arbetsflödet *Sandbox → Staging → Mänsklig kontroll & godkännande → Promovera till produktion*.  
**Målgrupp:** Oscar (`full_admin`, drift/provisionering/promotion) och Jonatan (`viewer`, granskning och staging-godkännande).  
**Läs först:** [`CURRENT_STATE.md`](../CURRENT_STATE.md), [`WORDPRESS_OPS.md`](../WORDPRESS_OPS.md), [`WP_LIVE_BRIDGE_ARCHITECTURE.md`](../WP_LIVE_BRIDGE_ARCHITECTURE.md) och [`wp-ops-bridge-and-deploy.md`](wp-ops-bridge-and-deploy.md).

> **Läs detta först:** Koden, synkskriptet (`bin/wp-staging-sync.sh`), proxy-mallarna och säkerhetsspärrarna är levererade i repot. Själva provisioneringen av värdmiljön `staging.azom.no`, DNS/TLS och aktivering av live-flaggor i `/opt/azom-agent/.env` är en **mänsklig driftgate som ägs av Oscar**.

## Ordlista

- **Staging-kopia (`azom-no-staging`):** En fullständig men helt isolerad kopia av `azom.no` på `https://staging.azom.no` med egen databas, egna hemligheter och avväpnad e-post/betalning/webhook.
- **Sandbox (`wr-*`):** Lokal granskningsarbetsyta hos Azom-agenten där ändringar tas fram, diffas och testas innan de skickas till `staging.azom.no`.
- **Fail-closed:** Säkerhetsprincip där systemet alltid vägrar åtgärden om en förutsättning, miljöflagga eller säkerhetskontroll saknas.
- **`WP_ENVIRONMENT_TYPE`:** WordPress inbyggda miljökonstant i `wp-config.php`; måste vara `'staging'` på `staging.azom.no`.
- **Change Vault (`wp_change_ledger.sqlite3`):** Spårbar ändringslogg med SHA-256-hashade före-/efter-snapshots för återställning (`rollback`) per ändring eller batch.
- **Hash-låst godkännande:** Godkännande som binds till exakt `base_sha256` och `work_sha256` — om någon fil ändras efter staging-testning ogiltigförklaras godkännandet automatiskt.
- **`AZOM_DATA_DIR`:** Datakatalog för Azom-agentens tillstånd — `/var/lib/azom` under systemd (kod i `/opt/azom-agent`, loggar i `/var/log/azom`) respektive `/app/.azom-data` under Docker Compose.

## Gör / Gör inte (säkerhetsregler)

**Gör:**
- Använd alltid `bin/wp-staging-sync.sh --dry-run` först och granska utskriften innan du kör `--execute`.
- Skapa helt separata hemligheter för `staging.azom.no` (`WP_SECRET_AZOM_NO_STAGING`, `WP_BRIDGE_SECRET_AZOM_NO_STAGING`, `WOO_SECRET_AZOM_NO_STAGING`).
- Behåll `AZOM_WP_STAGING_FIRST_REQUIRED=1` och `AZOM_WP_STAGING_SAFETY_REQUIRED=1` i produktionsmiljön.
- Testa synliga ändringar manuellt i webbläsaren på `https://staging.azom.no` (startsida, produktsida, varukorg, kassa) innan `wp staging-approve`.

**Gör inte:**
- Kopiera aldrig produktionens `wp-config.php` rakt av till staging utan att byta databasuppgifter, `AZOM_BRIDGE_SECRET`, `AZOM_BRIDGE_ENV='staging'` och `WP_ENVIRONMENT_TYPE='staging'`.
- Lägg aldrig MariaDB + WordPress staging på den befintliga 4 GB agent-VPS:en (Hetzner CX22/CPX21).
- Öppna aldrig `staging.azom.no` utan `X-Robots-Tag: noindex, nofollow, noarchive` och HTTP Basic Auth.
- Godkänn aldrig produktionspromotion från fritext i chatt; använd alltid explicit hash-låst CLI/Dashboard/knapp.

**Bra exempel:**
- `staging.azom.no` har `define('WP_ENVIRONMENT_TYPE', 'staging');`, `blog_public = 0`, `azom-staging-guard.php` i `mu-plugins/`, pausade webhooks, avväpnade betalgateways och egen 64-teckens `AZOM_BRIDGE_SECRET`.

**Dåligt exempel:**
- `staging.azom.no` delar databas eller `AZOM_BRIDGE_SECRET` med `azom.no`, eller har aktiva Klarna/Vipps/Stripe-nycklar och utgående `wp_mail` så att testordrar mejlar riktiga kunder.

---

## 1. Arkitektur

Alla ändringar på WordPress/WooCommerce går igenom en strikt fyrstegs-kedja där produktion aldrig kan nås utan föregående staging-verifiering och mänskligt godkännande:

```text
Sandbox (wr-*)
   │  (kod-/sid-/produktändring i isolerad arbetsyta + lokala kontroller)
   ▼
Staging-kopia (staging.azom.no)
   │  (wp staging-deploy via azom-ops-bridge + canary-kontroll + Change Vault)
   ▼
Mänsklig kontroll & godkännande (Jonatan eller Oscar)
   │  (manuell testning på https://staging.azom.no -> wp staging-approve)
   ▼
Promovera till produktion (azom.no)
      (endast Oscar: wp promote -> färsk prod-snapshot -> canary -> Change Vault)
```

**Rollfördelning (RBAC):**
- **Jonatan (`viewer`):** Kan inspektera staging-status, granska `staging.azom.no` och ge mänskligt staging-godkännande (`wp staging-approve`). Kan inte köra produktionspromotion eller ändra hemligheter.
- **Oscar (`full_admin`):** Äger provisionering, `.env`-flaggor, `wp staging-deploy`, `wp staging-approve`, `wp promote` till produktion samt `wp rollback` och nödstopp (`AZOM_WP_DEPLOY_KILL=1`).
- **Agent (`operator`):** Får aldrig självgodkänna staging eller köra produktionspromotion.

---

## 2. Förutsättningar och val av hosting

### Alternativ A (rekommenderat): Host-managed `staging.azom.no`

Skapa subdomänen `staging.azom.no` hos samma WordPress-hosting som kör `azom.no`.

- **Fördelar:** Exakt samma PHP-version, databasversion, webbserver/caching (t.ex. LiteSpeed/Nginx) och nätverksbeteende som produktion.
- **Krav:** Isolerad databas + databasanvändare för staging, egen dokumentrot (t.ex. `/var/www/staging.azom.no`), TLS-certifikat för `staging.azom.no` samt WP-CLI och `rsync`-åtkomst.

### Alternativ B (självhostad): Separat Hetzner-server med Docker Compose

Om värden inte erbjuder en separat staging-miljö kan du köra `infrastructure/docker-compose.staging-wp.yml` på en **dedikerad staging-VPS** (rekommenderat minst **Hetzner CPX31: 4 vCPU, 8 GB RAM** och separat diskbudget för media/databas).

> **Varning — resursgräns:** Lägg **inte** MariaDB + WordPress + WooCommerce-uploads på Azom-agentens 4 GB VPS (Hetzner CX22/CPX21). En tung WooCommerce-import eller PHP-FPM-spik på samma 4 GB-värd riskerar OOM-krasch på dashboard, bot och mail-poll.

Starta valfri Docker-stack på den dedikerade staging-värden (binder enbart på `127.0.0.1:8088`, aldrig publikt):

```bash
# cwd: repo root på dedikerad staging-värd
# env: separat icke-committad staging-.env med STAGING_DB_PASSWORD, STAGING_DB_ROOT_PASSWORD, AZOM_BRIDGE_SECRET_STAGING, AZOM_BRIDGE_ALLOWED_IPS (ej Azom prod agent)
docker compose -f infrastructure/docker-compose.staging-wp.yml up -d
# expect: staging-db (healthy) och staging-wp lyssnar på 127.0.0.1:8088
```

---

## 3. Skapa isolerade hemligheter och konfiguration (Oscar)

Staging och produktion får **aldrig** dela hemligheter eller valv-katalog.

### 3.1 I staging-sajtens `wp-config.php`

Placera ovanför `"That's all, stop editing!"` i `staging.azom.no` `wp-config.php`:

```php
define('WP_ENVIRONMENT_TYPE', 'staging');
define('AZOM_BRIDGE_ENV', 'staging');
define('AZOM_OPS_VAULT_DIR', '/var/azom-ops-vault');
define('AZOM_BRIDGE_SECRET', '<64-teckens-hemlighet-endast-staging>');
define('AZOM_BRIDGE_ALLOWED_IPS', '<AZOM_AGENT_IP>/32');
// Valfritt bakom Basic-Auth-proxy/Docker: låt Bridge canary-prober anropa upstream direkt med Host-header
define('AZOM_BRIDGE_PROBE_BASE_URL', 'http://127.0.0.1:8088');
```

Generera en unik 64-teckens hemlighet på agent-värden:

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: ingen (lokal slumpgenerator)
python3 -c "import secrets; print(secrets.token_hex(32))"
# expect: 64 gemena hex-tecken (spara aldrig i git)
```

### 3.2 Skapa separata WP- och WooCommerce-nycklar på `staging.azom.no`

1. **WP Application Password:** Skapa ett nytt applikationslösenord i `https://staging.azom.no/wp-admin/authorize-application.php` (efter första synken, eftersom synken raderar produktionens kopierade `_application_passwords`). Format: `användarnamn:applikationslösenord`.
2. **WooCommerce REST-nyckel (valfritt om produktändringar ska testas):** Skapa en separat REST-nyckel i staging wp-admin (`WooCommerce → Inställningar → Avancerat → REST API`). Format: `<staging-ck>:<staging-cs>`.

### 3.3 Konfigurera `/opt/azom-agent/.env` (systemd)

Lägg in hemligheter och flaggor i `/opt/azom-agent/.env` (under Docker Compose motsvarande miljöfil utanför git; data ligger i `/var/lib/azom` under systemd respektive `/app/.azom-data` under Docker). Alla live-skrivflaggor är skyddade processmiljövariabler och kan inte ändras via dashboardens formulär:

```dotenv
# Isolerade staging-hemligheter (aldrig samma som prod)
WP_SECRET_AZOM_NO_STAGING=<staging-wp-user:staging-app-password>
WP_BRIDGE_SECRET_AZOM_NO=<64-teckens-hemlighet-prod>
WP_BRIDGE_SECRET_AZOM_NO_STAGING=<64-teckens-hemlighet-endast-staging>
WOO_SECRET_AZOM_NO_STAGING=<staging-ck:staging-cs>

# Spärrar (slå på stegvis när staging.azom.no är verifierad)
AZOM_WP_BRIDGE_ENABLED=1
AZOM_WP_STAGING_DEPLOY_ENABLED=1
AZOM_WP_LIVE_DEPLOY_ENABLED=0
AZOM_WP_STAGING_FIRST_REQUIRED=1
AZOM_WP_STAGING_SAFETY_REQUIRED=1
AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=0
AZOM_WP_DEPLOY_KILL=0
```

> Sätt `AZOM_WP_LIVE_DEPLOY_ENABLED=1` först när `wp staging-status` rapporterar grönt och minst en fullständig staging-deploy + mänsklig granskning har verifierats.

---

## 4. Synka produktion → staging med `bin/wp-staging-sync.sh`

Synkskriptet `bin/wp-staging-sync.sh` är **fail-closed** och kör alltid i `--dry-run` som standard.

### Inbyggda förhandsspärrar (avbryter direkt vid fel)
- Vägrar om `PROD_URL == STAGING_URL` eller om `STAGING_URL` saknar `staging`, `.test` eller `.local` (såvida inte `ALLOW_CUSTOM_STAGING_HOST=1`).
- Vägrar om `PROD_WP_PATH == STAGING_WP_PATH` eller om `PROD_DB_NAME == STAGING_DB_NAME`.
- Vägrar om `${STAGING_WP_PATH}/wp-config.php` saknar `define('WP_ENVIRONMENT_TYPE', 'staging')`.

### Skapa en icke-committad synk-konfiguration (exempel `/etc/azom/staging-sync.env`, `chmod 600`)

```dotenv
SYNC_MODE=local
# Vid separat server: SYNC_MODE=ssh och PROD_SSH_TARGET=azom-reader@prod-host
PROD_WP_PATH=/var/www/azom.no
STAGING_WP_PATH=/var/www/staging.azom.no
PROD_URL=https://azom.no
STAGING_URL=https://staging.azom.no
PROD_DB_NAME=azom_prod_db
STAGING_DB_NAME=azom_staging_db
```

### Steg 1: Torrkör synken (obligatoriskt först)

```bash
# cwd: repo root (dev) eller /opt/azom-agent (prod)
# env: konfiguration laddas via --config /etc/azom/staging-sync.env (dry-run gör inga ändringar)
bash bin/wp-staging-sync.sh --config /etc/azom/staging-sync.env --dry-run
# expect: alla pre-flight-kontroller passerar och steg 1-5 skrivs ut med [DRY-RUN] utan ändringar
```

### Steg 2: Kör synk och säkerhetshärdning

```bash
# cwd: repo root (dev) eller /opt/azom-agent (prod)
# env: konfiguration laddas via --config /etc/azom/staging-sync.env (körs på staging-värden)
# Standard (GDPR-anonymisering av kunddata/ordrar på staging samt efterverifiering körs alltid som standard):
bash bin/wp-staging-sync.sh --config /etc/azom/staging-sync.env --execute

# Bakåtkompatibel flagga (--anonymize-customers) eller utan uploads:
bash bin/wp-staging-sync.sh --config /etc/azom/staging-sync.env --execute --anonymize-customers --skip-uploads
# expect: "Staging sync and safety hardening complete (https://staging.azom.no, synced_at=...)"
```

### Vad skriptet gör automatiskt vid `--execute`
1. **Konsekvent DB-dump:** `wp db export --skip-plugins --skip-themes --single-transaction --quick` under isolerad `umask 077` till temporär fil (`chmod 600`, rensas automatiskt via `trap`), verifierar `table_prefix`-paritet och importerar till den isolerade staging-databasen.
2. **Omedelbar DB-härdning & URL-omskrivning (före `rsync` och MU-plugin):**
   - Sätter `blog_public = 0` direkt via SQL + `wp option update blog_public 0 --skip-plugins --skip-themes` (innan `azom-staging-guard.php` laddas så att `pre_option_blog_public` inte döljer SQL-uppdateringen)
   - Raderar kopierade `_application_passwords`, tömmer `<prefix>woocommerce_api_keys` och `<prefix>azom_ops_nonces`, pausar `<prefix>wc_webhooks`, rensar väntande produktionsjobb i `<prefix>actionscheduler_actions` samt verifierar alla härdningssteg efteråt med fail-closed SQL-kontroller (`HARDENING_VERIFICATION_FAILED` vid fel eller `null`-svar)
   - Avväpnar nordiska och WooCommerce-betalgateways (`stripe`, `kco`, `klarna_payments`, `vipps` inkl. `developermode`, `svea_checkout` inkl. `testmode_no/se/fi/dk`, `paypal`, `ppcp-gateway`/`woocommerce-ppcp-settings` med `sandbox_on`, `dibs_easy`, `nets_easy`, `woocommerce_payments`) till testläge/`enabled=no` och rensar live-API-nycklar
   - Kör serialiseringssäker `wp search-replace --skip-plugins --skip-themes --all-tables --precise --skip-columns=guid` för både vanlig URL och JSON-escapad Elementor-URL (`https:\/\/azom.no` → `https:\/\/staging.azom.no`)
   - **Automatisk GDPR-anonymisering (standard ON) + fail-closed efterverifiering:** Anonymiserar icke-admin-användare (`user_login`, `user_pass`, e-post, namn), bred `usermeta`-PII samt `session_tokens` och sparade kundvagnar, `wc_customer_lookup`, `wc_order_addresses` (inkl. stad/postnummer/telefon), `wc_orders` (inkl. `ip_address`, `user_agent`, `customer_note`), `wc_orders_meta`, äldre WooCommerce `wp_posts.post_excerpt` och `postmeta`, `wp_comments` (inkl. gästkommentarer även när adminlistan är tom och `order_note`), tömmer `woocommerce_sessions` samt eventuella formulär-/loggtabeller, och verifierar med strikta fail-closed SQL-frågor (inkl. `last_error` och typkontroll så misslyckade frågor aldrig tolkas som `0` samt schema-skanning efter anpassade e-postkolumner) att ingen PII återstår (kräver både `ALLOW_UNMASKED_STAGING_PII=1` och `--allow-unmasked-customers` för att hoppas över). `--anonymize-customers` accepteras fortsatt som explicit flagga.
3. **Installerar staging-guard:** Kopierar `wordpress-plugin/azom-staging-guard/azom-staging-guard.php` till `wp-content/mu-plugins/azom-staging-guard.php` (`0755`/`0644` under `umask 022`; blockerar utgående e-post, injicerar `noindex`, visar staging-banner).
4. **Filsynk (`rsync -a --delete`):** Synkar `wp-content/{themes,plugins,mu-plugins,languages}` (+ `uploads` utan `--skip-uploads`, med SSH-kontroll av fjärrkataloger i `SYNC_MODE=ssh`) med förankrade exkluderingar (`/azom-ops-vault/`, `/cache/`, `/w3tc-config/`, `/wflogs/`, `debug.log`, `wp-config.php`, `azom-staging-guard.php`).
5. **Synk-metadata och cache-rensning:** Skriver synk-metadata (`azom_staging_synced_at`, `azom_staging_source_host`, `azom_staging_sync_version=1`) som läses av `azom-ops-bridge` `GET /staging/safety`, och tömmer omskrivningsregler (`rewrite flush --hard`), Elementor CSS (om aktivt) och cache.

---

## 5. Proxy-skydd (`noindex`, Basic Auth & Azom VPS-IP-undantag)

Staging får aldrig indexeras av sökmotorer och får aldrig ligga öppen publikt. Samtidigt använder WordPress Application Passwords och WooCommerce REST API headern `Authorization: Basic ...`, vilket krockar med proxyns HTTP Basic Auth om man inte undantar Azom-agentens statiska IP-adress på REST-sökvägarna.

Använd färdig mall från repot och byt ut `<AZOM_AGENT_IP>` mot Azom-agentens fasta IPv4-adress:

- **Nginx:** `infrastructure/nginx/staging.azom.no.conf`
- **Caddy:** `infrastructure/caddy/Caddyfile.staging.example`

Båda mallarna garanterar:
1. **TLS** med `X-Robots-Tag: noindex, nofollow, noarchive` på varje svar.
2. **HTTP Basic Auth** för mänskliga granskare (Oscar och Jonatan) på hela sajten, samt borttagning av proxyns `Authorization`-header (`proxy_set_header Authorization "";` / `header_up -Authorization`) mot WordPress så Gutenberg, WP Admin och WooCommerce Admin REST inte får HTTP 401.
3. **Explicit IP-undantag** (`<AZOM_AGENT_IP>/32`) från proxyns Basic Auth enbart på `/wp-json/azom-ops/v1/`, `/wp-json/wp/v2/` och `/wp-json/wc/v3/` — där Bridge HMAC-SHA256 + `AZOM_BRIDGE_ALLOWED_IPS`, staging WP Application Password respektive staging WooCommerce REST-nyckel fortsatt krävs.
4. **Loopback-undantag för canary-prober:** `127.0.0.1` / `::1` undantas från Basic Auth i proxyn och `AZOM_BRIDGE_PROBE_BASE_URL` (t.ex. `http://127.0.0.1:8088` eller `http://127.0.0.1` i Docker) kan sättas i staging `wp-config.php` så Bridge canary-prober (`wp_remote_get`) aldrig får HTTP 401.
5. **Hård blockering (`deny all` / 403 / 404)** på `/wp-content/azom-ops-vault/` och `wp-config.php`.
6. **Valfri skrivskyddad fallback** för `/wp-content/uploads/` mot `https://azom.no` om `--skip-uploads` används.

Verifiera efter aktivering att en publik klient utan Basic Auth får `401 Unauthorized` och headern `X-Robots-Tag: noindex, nofollow, noarchive`:

```bash
# cwd: valfri host utanför <AZOM_AGENT_IP>
# env: ingen (publik HTTP-probe)
curl -sI https://staging.azom.no/ | grep -iE 'HTTP/|x-robots-tag|www-authenticate'
# expect: HTTP/2 401, X-Robots-Tag: noindex, nofollow, noarchive, WWW-Authenticate: Basic
```

---

## 6. Dagligt arbetsflöde (CLI, Dashboard & Telegram/Messenger)

### Steg 1: Kontrollera staging-säkerhet och synkstatus

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: AZOM_USE_MOCK=1 (lokal test) eller AZOM_USE_MOCK=0 (live)
python -m ecom_ops --mock --actor jonatan wp staging-status --id mock-shop
# expect: JSON med länkad staging-sajt, staging_safety.safe_for_staging_deploy: true, blog_public: 0, webhooks pausade och synced_at
```

I webbpanelen visas samma status under **`/wp/<site_id>`** (`POST /wp/<site_id>/staging/check`) och på granskningsvyn **`/wp/<site_id>/reviews/<plan_id>`**. I Telegram/Messenger används `/wp staging [site-id]`.

### Steg 2: Deploya verifierad sandbox-plan (`wr-*`) till `staging.azom.no`

När en ändring i sandboxen passerat lokala kontroller (`status: tests_passed`):

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: AZOM_USE_MOCK=1 (mock) eller AZOM_USE_MOCK=0 + AZOM_WP_BRIDGE_ENABLED=1 + AZOM_WP_STAGING_DEPLOY_ENABLED=1
python -m ecom_ops --mock --actor oscar wp staging-deploy --id mock-shop --plan wr-xxxxxxxxxxxx --base-sha256 <64-hex> --work-sha256 <64-hex>
# expect: ändringen appliceras på kopplad staging-sajt med canary-kontroll, Change Vault-post och preview-länk
```

### Steg 3: Mänsklig testning på `staging.azom.no`

Jonatan och/eller Oscar öppnar `https://staging.azom.no` (med Basic Auth) och kontrollerar:
- Layout och responsivitet på påverkade sidor (dator + mobil).
- Produktsidor, varukorg och kassa (kontrollera att betalgateways är i testläge/inaktiverade).
- Inga PHP-varningar, konsolfel eller trasiga bilder.

### Steg 4: Ge hash-låst staging-godkännande (Jonatan eller Oscar)

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: AZOM_USE_MOCK=1 (mock) eller AZOM_USE_MOCK=0 (live)
python -m ecom_ops --mock --actor jonatan wp staging-approve --id mock-shop --plan wr-xxxxxxxxxxxx --work-sha256 <64-hex> --note "Verifierad i mobil och desktop"
# expect: planens status uppdateras med hash-låst staging_approval (knutet till aktuell work_sha256)
```

> **Obs:** Om någon ändrar en fil i `wr-*` efter godkännandet ogiltigförklaras `staging_approval` automatiskt och stegen 2–4 måste köras om.

### Steg 5: Promovera till produktion `azom.no` (endast Oscar)

```bash
# cwd: /opt/azom-agent (prod) eller repo root (dev)
# env: AZOM_USE_MOCK=1 (mock) eller AZOM_USE_MOCK=0 + AZOM_WP_BRIDGE_ENABLED=1 + AZOM_WP_LIVE_DEPLOY_ENABLED=1 + AZOM_WP_STAGING_FIRST_REQUIRED=1
python -m ecom_ops --mock --actor oscar wp promote --id mock-shop --plan wr-xxxxxxxxxxxx --base-sha256 <64-hex> --work-sha256 <64-hex>
# expect: färsk prod-snapshot i Change Vault (länkad till staging_change_id), atomisk apply + canary-kontroll
```

- I webbpanelen finns samma flöde som separata, hash-låsta knappar på **`/wp/<site_id>/reviews/<plan_id>`** (Jonatan ser granskning och **Godkänn staging**; Oscar ser dessutom **Deploya till staging** och **Promovera till produktion**).
- I Telegram/Messenger används motsvarande callback-knappar med hash-låsning (`wpreview:stg_push:<wr-*>`, `wpreview:stg_ok:<wr-*>`, `wpreview:stg_no:<wr-*>`, samt tvåstegspromovering `wpreview:prod_prep:<wr-*>` → `prod_promote`/`prod_prom_g` för sidutkast som `draft` eller `prod_prom_p`/`prod_prom_gp` för publicering när `AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=1`; ingen fritext-promotion tillåts).
- För paritetskontroll mellan staging och produktion via CLI: `python -m ecom_ops --mock --actor jonatan wp staging-status --id azom-no --compare-parity`. Companion Bridge tillhandahåller även `GET /azom-ops/v1/pages/read`, CAS-låst `POST /azom-ops/v1/products/conditional-update` och den strikt staging-isolerade syntetiska orderbekräftelsesviten `POST /azom-ops/v1/staging/order-confirmation-test` (vägras med 403 i produktion).
- **Kvarstående mänsklig driftgate:** Provisionering av live `staging.azom.no`, isolerade hemligheter (`WP_SECRET_AZOM_NO_STAGING`, `WOO_SECRET_AZOM_NO_STAGING`) och live-synk via `bin/wp-staging-sync.sh --execute` är fortsatt Oscars driftansvar.

### Steg 6: Återställning (rollback) och nödstopp vid fel

Om något går fel efter staging-deploy eller produktionspromotion:

1. **Återställ specifik ändring via Change Vault** (kräver Oscar + exakt snapshot-hash; `AZOM_WP_RESTORE_ENABLED=1` i live):

   ```bash
   # cwd: /opt/azom-agent (prod) eller repo root (dev)
   # env: AZOM_USE_MOCK=1 (mock) eller AZOM_USE_MOCK=0 + AZOM_WP_BRIDGE_ENABLED=1 + AZOM_WP_RESTORE_ENABLED=1
   python -m ecom_ops --mock --actor oscar wp rollback --id mock-shop --change chg-xxxxxxxxxxxx --execute --expected-sha256 <64-hex>
   # expect: föregående filer återställs atomiskt och canary-kontroll passerar
   ```

2. **Nödstopp (Kill-Switch):** Sätt `AZOM_WP_DEPLOY_KILL=1` i `/opt/azom-agent/.env` och starta om tjänsterna (`sudo systemctl restart azom-dashboard azom-bot`). Alla staging-/live-deploys, promotioner och bridge-skrivningar stoppas omedelbart fail-closed.
