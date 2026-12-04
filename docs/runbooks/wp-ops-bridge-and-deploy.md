# Driftmanual: Azom Ops Bridge, Change Vault och säker live-deploy

**Syfte:** Steg-för-steg-guide för Oscar att aktivera WordPress-tillägget `azom-ops-bridge` (`v2.2.0`), valfritt härdat deploy-SFTP-konto (`*-wp-deployer`) och per-ändring-återställning i webbpanelen (`/wp/<site_id>/changes`).  
**Målgrupp:** Oscar (`full_admin`) och driftsansvarig.  
**Läs först:** [`WP_LIVE_BRIDGE_ARCHITECTURE.md`](../WP_LIVE_BRIDGE_ARCHITECTURE.md), [`wp-ops-staging-mirror.md`](wp-ops-staging-mirror.md) och [`wordpress-plugin/azom-ops-bridge/README.md`](../../wordpress-plugin/azom-ops-bridge/README.md).

## Ordlista

| Term | Betydelse |
|------|-----------|
| **`azom-ops-bridge`** | WordPress-plugin (`2.2.0`, `schema_version: 2`, 47 metodhanterare över 43 REST-sökvägar och 12 PHP-filer) som signerar alla anrop med HMAC-SHA256. |
| **Change Vault (`wp_change_ledger.sqlite3`)** | Spårbar SQLite WAL-logg under `AZOM_DATA_DIR` med SHA-256-hashade före-/efter-snapshots för återställning per `change_id` (`chg-*`) eller batch. |
| **`*-wp-deployer`** | Valfritt out-of-band SFTP-konto för filåterställning vid PHP-krasch/WSOD (separat från 100 % skrivskyddade `*-wp-reader`). |
| **`AZOM_DATA_DIR`** | `/var/lib/azom` under systemd (kod i `/opt/azom-agent`, loggar i `/var/log/azom`) respektive `/app/.azom-data` under Docker Compose. |

## Gör / Gör inte

**Gör:**
- Håll `*-wp-reader` (`wp_ssh.json`) 100 % skrivskyddat och använd separata SSH-nycklar för `*-wp-deployer` (`wp_deploy_ssh.json`).
- Kör alltid 4-stegsflödet (*Sandbox → Staging → Mänskligt godkännande → Promovera till prod*) innan kod når produktion.

**Gör inte:**
- Lägg aldrig hemligheter eller live-flaggor (`PROTECTED_OVERLAY_KEYS`) i git eller i webbformulärs-overlay.
- Lagra aldrig `azom-ops-vault` öppet under `uploads/` eller utan Nginx/Caddy `deny all`-blockering.

## Översikt

- Befintligt läs-SSH (`*-wp-reader` / `wp_ssh.json`) förblir **100 % skrivskyddat**.
- Normala tema-/pluginändringar, översättningsläsning (WPML/Polylang/TranslatePress), cache-rensning och hälsokontroller går via WordPress-pluginet **`azom-ops-bridge`** (`azom-ops/v1`, HMAC-SHA256).
- Om en PHP-ändring orsakar WSOD (kritiskt fel där WordPress REST slutar svara) kan ett separat **out-of-band SFTP-konto (`*-wp-deployer`)** återställa filerna direkt på disk.
- Varje ändring via bot eller webbpanel sparas före och efter med SHA-256 i **Change Vault** (`/wp/<site_id>/changes`).

## 1. Bygg och verifiera pluginpaketet

```bash
# cwd: repo root (dev) eller /opt/azom-agent (prod)
# env: AZOM_USE_MOCK=1 (lokal kontroll) eller AZOM_USE_MOCK=0
python bin/build-wp-bridge-plugin.py --check
# expect: JSON med "ok": true och 0 otillåtna PHP-funktioner
```

Du kan bygga `azom-ops-bridge.zip` lokalt med `python bin/build-wp-bridge-plugin.py --out azom-ops-bridge.zip` eller ladda ner paketet direkt som **Oscar** via webbpanelen:

- **`/wp`** → kortet *Azom Ops Bridge (WordPress-plugin)* → **Ladda ner azom-ops-bridge.zip** (global endpoint `GET /wp/bridge/download-zip`)
- **Versionsmärkt nedladdning:** `GET /wp/bridge/download-zip?versioned=1` (laddar ner `azom-ops-bridge-2.2.0.zip`; gäller även `/wp/<site_id>/bridge/download-zip?versioned=1`)
- **Sajtspecifika sidor:** knapp **Ladda ner azom-ops-bridge.zip** på `/wp/<site_id>`, `/wp/<site_id>/plugins` och `/wp/<site_id>/changes` (samt i varningsbanner vid versionsdrift)
- **Paketmetadata (JSON, läsbehörighet för Jonatan & Oscar):** `GET /wp/bridge/package-info` (visar version, storlek, SHA-256 och PHP/WP-krav utan hemligheter)

## 2. Installera eller uppgradera `azom-ops-bridge` på WordPress-sidan

1. Öppna *wp-admin → Tillägg → Lägg till nytt → Ladda upp tillägg*, välj den nedladdade `azom-ops-bridge.zip` (`2.2.0`, `schema_version: 2`, 47 metodhanterare över 43 endpoints och 12 PHP-filer med inbäddad `manifest.json`) och klicka **Installera nu**.
   - **Vid uppgradering:** WordPress frågar om du vill ersätta befintligt tillägg — klicka **Ersätt nuvarande med uppladdad**.
   - Klicka **Aktivera tillägg** (vid avaktivering rensar pluginet automatiskt sitt egna underhållsläge `azom_ops_maintenance_until`, lås och schemalagda jobb utan att röra WordPress `.maintenance`).
2. Generera en 64-teckens hemlighet på Azom-värden:

   ```bash
   # cwd: /opt/azom-agent (prod) eller repo root (dev)
   # env: ingen (lokal slumpgenerator)
   python3 -c "import secrets; print(secrets.token_hex(32))"
   # expect: 64 gemena hex-tecken (spara aldrig i git)
   ```

3. Lägg in hemligheten (och valfritt IP-allowlist) ovanför `"That's all, stop editing!"` i sidans `wp-config.php`:

   ```php
   define('AZOM_BRIDGE_SECRET', '<64-teckens-hemlighet>');
   // Valfritt vid noll-avbrotts nyckelrotation:
   // define('AZOM_BRIDGE_SECRET_PREVIOUS', '<tidigare-64-teckens-hemlighet>');
   define('AZOM_BRIDGE_ALLOWED_IPS', '<azom-agent-ipv4>/32');
   ```

   > **Nginx-härdning av valv:** Nginx ignorerar `.htaccess`. Från och med `v2.1.0` lägger pluginet automatiskt valvet utanför webroot (`dirname(ABSPATH)/azom-ops-vault/` eller `AZOM_OPS_VAULT_DIR`) när katalogen är skrivbar. Om valvet någonsin ligger under `wp-content/azom-ops-vault/`, lägg alltid till i sajtens Nginx server-block:
   >
   > ```nginx
   > location ^~ /wp-content/azom-ops-vault/ {
   >     deny all;
   >     return 404;
   > }
   > ```

4. Öppna **Inställningar & Status** i tilläggslistan (eller *wp-admin → Verktyg → Azom Ops Bridge*) och verifiera att `AZOM_BRIDGE_SECRET` är konfigurerad, att `ZipArchive` är tillgänglig (saknas `ZipArchive` varnar `/wp/<site_id>` och `/wp/<site_id>/changes`), att `vault_in_uploads` inte varnar och att pluginet inte loggar hemligheter i `debug.log`.
5. **Nyckelrotation utan avbrott (`AZOM_BRIDGE_SECRET_PREVIOUS`):** Flytta gammal hemlighet till `AZOM_BRIDGE_SECRET_PREVIOUS`, sätt ny i `AZOM_BRIDGE_SECRET`, uppdatera `WP_BRIDGE_SECRET_<SITE>` i Azoms `.env`, kontrollera att svarsheadern `X-Azom-Key-Slot` visar `primary` (även synligt i granskningsloggen i wp-admin), och ta därefter bort `AZOM_BRIDGE_SECRET_PREVIOUS`.

> **Protokollnotis:** HMAC-SHA256 signerar exakt den kanoniska ordningen `TIMESTAMP\nNONCE\nMETHOD\nPATH?QUERY\nBODY_SHA256`.

## 3. Aktivera Bridge i Azoms processmiljö (`.env`)

Sätt aldrig hemligheter i repo-filer eller webbformulär för live-flaggor. Lägg till i `/opt/azom-agent/.env` (med `AZOM_USE_MOCK=0`):

```dotenv
WP_BRIDGE_SECRET_AZOM_NO=<samma-64-teckens-hemlighet>
AZOM_WP_BRIDGE_ENABLED=1
```

Verifiera read-only hälsokontroll i mock eller live:

```bash
# cwd: repo root (dev) eller /opt/azom-agent (prod)
# env: AZOM_USE_MOCK=1 (mock) eller AZOM_USE_MOCK=0 + AZOM_WP_BRIDGE_ENABLED=1 (live)
python -m ecom_ops --mock --actor oscar wp bridge-health --id mock-shop
# expect: "ok": true med wordpress_version, woocommerce_version, php_version, multilingual
```

> **Obs:** Pluginet (`2.2.0`, `schema_version: 2`, 47 metodhanterare över 43 endpoints) skapar databas-tabellen `<prefix>azom_ops_nonces` för HMAC replay-skydd, en rensad granskningslogg i `azom_ops_bridge_audit_log` (max 100 rader utan PII/hemligheter), IP-baserad rate limit (429 vid misslyckade HMAC-försök), lagrar snapshots/plugin-backuper i `AZOM_OPS_VAULT_DIR` / utanför webroot (fallback `wp-content/azom-ops-vault/`, `POST /maintenance/gc` för städning), och använder optionen `azom_ops_maintenance_until` (blockerar även WooCommerce Store API / REST / `wc-ajax=checkout` med 503 under aktivt underhållsläge). Vid avinstallation via wp-admin rensar `uninstall.php` tabellen och alla plugin-optioner (`azom_ops_*`). `AZOM_WP_DEPLOY_KILL=1` stoppar även `bridge-cache-flush` och `bridge-maintenance` utöver deploy och rollback.
>
> **v2.2.0-ytor (inkl. staging-kopia):** `GET /capabilities`, `GET /staging/safety`, `GET /files/manifest` (upp till 500 textfiler), `POST /pages/upsert`, `home_host`/`wp_environment_type`/`bridge_env`-pinnad `/health`, `POST /health/canary`, filutforskning och FSE (`GET /files/tree`, `POST /files/search`, `GET /theme/architecture`, `GET/POST /theme/custom-styles`), tillåtelselistade inställningar (`GET /options`, `POST /options/apply`), noll-PII diagnostik (`/woo/config`, `/woo/diagnostics`, `/diagnostics/performance`, `/diagnostics/log-summary`, `/cron/status`, `/security/audit`, `/shop-intel/bundle`), batch-SEO & omdirigeringar (`/seo/meta/batch`, `/seo/media/batch`, `/seo/redirects`, `/seo/diagnostics`) samt asynkrona jobb (`/jobs`, `/jobs/<job_id>`). För staging-kopian (`staging.azom.no`), installera även MU-pluginet `wordpress-plugin/azom-staging-guard/azom-staging-guard.php` enligt [`wp-ops-staging-mirror.md`](wp-ops-staging-mirror.md).

## 4. Valfritt: Härdat `*-wp-deployer` SFTP-konto (WSOD-skydd)

För out-of-band fildeploy och återställning om PHP skulle krascha:

1. Skapa ett dedikerat Linux-konto som slutar på **`-wp-deployer`** (t.ex. `azom-wp-deployer`) med egen SSH-nyckel (aldrig samma nyckel som `*-wp-reader`).
2. Begränsa kontot i `/etc/ssh/sshd_config`:

```sshconfig
Match User *-wp-deployer
    ForceCommand internal-sftp
    ChrootDirectory /var/www/azom
    PermitTunnel no
    AllowTcpForwarding no
    X11Forwarding no
    PasswordAuthentication no
```

3. Öppna webbpanelen `/wp/<site_id>/ssh`, fyll i sektionen **Deploy SFTP (`*-wp-deployer`)** och spara den separata privata nyckeln (sparas isolerat i `wp_deploy_ssh.json` och `AZOM_DATA_DIR/ssh-deploy-keys/<site_id>`).
4. Aktivera i `/opt/azom-agent/.env`:

```dotenv
AZOM_WP_DEPLOY_SSH=1
```

## 5. Slå på staging-first deploy, promotion och återställning (Oscar)

Alla live-flaggor är avstängda som standard (`0`), medan staging-skydden är påslagna som standard (`1`):

```dotenv
AZOM_WP_STAGING_DEPLOY_ENABLED=1
AZOM_WP_STAGING_FIRST_REQUIRED=1
AZOM_WP_STAGING_SAFETY_REQUIRED=1
AZOM_WP_ALLOW_PROD_PAGE_PUBLISH=0
AZOM_WP_LIVE_DEPLOY_ENABLED=1
AZOM_WP_RESTORE_ENABLED=1
```

> **Obligatoriskt 4-stegsflöde för produktion (`AZOM_WP_STAGING_FIRST_REQUIRED=1`):** Direkt produktionsdeploy via `/deploy-live`, `/push-draft` eller `fe-*` vägras fail-closed (`StagingApprovalRequired`) tills ändringen har verifierats på den parade staging-kopian (`staging.azom.no`) och godkänts av Jonatan eller Oscar. Fullständig setup av `staging.azom.no` och `bin/wp-staging-sync.sh` finns i [`wp-ops-staging-mirror.md`](wp-ops-staging-mirror.md).

- Öppna en verifierad `wr-*`-plan under `/wp/<site_id>/reviews/<plan_id>` och följ 4-stegsflödet:
  1. **Steg 1 (`tests_passed`):** Kör och verifiera lokala sandlådekontroller.
  2. **Steg 2 (`staging_deployed` — Oscar):** Klicka **Deploya till staging** (`POST /wp/<site_id>/reviews/<plan_id>/deploy-staging` eller `wp staging-deploy`) med låst `base_sha256` + `work_sha256`.
  3. **Steg 3 (`staging_approved` — Jonatan eller Oscar, aldrig agent):** Kontrollera ändringen live på `https://staging.azom.no` och klicka **Godkänn staging** (`POST .../staging-approve` eller `wp staging-approve`; vid fel klicka **Begär ändring** / `wp staging-reject`, Oscar kan lägga till `--rollback`). Varje ändring av `work_sha256` ogiltigförklarar godkännandet automatiskt.
  4. **Steg 4 (`deployed` — endast Oscar):** Klicka **Promovera till produktion** (`POST .../promote-prod` eller `wp promote`) med låst `base_sha256` + `work_sha256` → tar färsk prod-snapshot i Change Vault + canary + automatisk rollback vid fel.
- Öppna `/wp/<site_id>/changes` för att se alla Woo/WP/fil-ändringar, klicka på en post → **Verifiera snapshot** → **Torrkör återställning** → **Återställ ändring**.
- Återställning via CLI kräver också exakt hash:

```bash
# cwd: repo root (dev) eller /opt/azom-agent (prod)
# env: AZOM_USE_MOCK=1 (mock) eller AZOM_USE_MOCK=0 + AZOM_WP_BRIDGE_ENABLED=1 + AZOM_WP_RESTORE_ENABLED=1
python -m ecom_ops --mock --actor oscar wp rollback --id mock-staging --change chg-xxxxxxxxxxxx --execute --expected-sha256 <64-hex>
# expect: föregående filer återställs atomiskt och canary-kontroll passerar
```

## 6. Nödstopp (Kill-Switch)

Om något oväntat händer, stoppa omedelbart all live-deploy, bridge-skrivning, deploy-SFTP och återställning genom att sätta i `/opt/azom-agent/.env` och starta om tjänsterna (`sudo systemctl restart azom-dashboard azom-bot`):

```dotenv
AZOM_WP_DEPLOY_KILL=1
```

När `AZOM_WP_DEPLOY_KILL=1` är satt vägrar systemet fail-closed med `DeployKillSwitchActive` / `BridgeDisabled` / `SshDeployDisabled` oavsett andra miljöflaggor.
