# Driftmanual: Deploy, rollback och återställning av Azom-data

**Syfte:** Steg-för-steg-guide för att släppa en ny release av Azom-appen med atomiskt symlänksbyte och automatisk återställning (`bin/deploy.sh`), samt för att återställa Azoms egen datakatalog från en verifierad backup (`bin/restore-azom-data.sh`).  
**Målgrupp:** Oscar (`full_admin`, drift). Agenter får läsa den men **aldrig köra** skripten mot en riktig värd.  
**Läs först:** [`CURRENT_STATE.md`](../CURRENT_STATE.md), [`DOC_STYLE.md`](../DOC_STYLE.md), [`ubuntu26-hetzner-deploy.md`](ubuntu26-hetzner-deploy.md) och [`cases-db-corrupt.md`](cases-db-corrupt.md).

> **Status:** Skripten är levererade och testade med falska binärer (`tests/test_deploy_restore_scripts.py`, `tests/test_backup_script.py`). Skripten **körs av Oscar** (godkänt ägarskap). **Deploy-rot och systemd-enheternas `WorkingDirectory` (`current`-layout) är fortfarande Oscars val** — se avsnittet *Oscar-beslut*. Ingen deploy eller restore har körts mot en riktig värd.

## Ordlista

- **Release:** En kopia av appträdet i `<root>/releases/<sha>`.
- **`current`:** Symlänk `<root>/current` som pekar på aktiv release. Byts atomiskt (`ln -sfn` + `mv -T`).
- **Dry-run:** Standardläge. Skriptet skriver ut planen och ändrar ingenting. `--execute` krävs för att agera.
- **Auto-revert:** Om omstart eller hälsokontroll (`/live`, `/ready`) misslyckas återställs symlänken och tjänsterna startas om.
- **`manifest.txt`:** Slutmärke i en komplett backup. En katalog utan manifest (eller med `.partial`) är aldrig en giltig backup.

## Gör / Gör inte

**Gör:**
- Kör alltid utan `--execute` först och läs utskriften.
- Ta backup via `bin/backup-azom-data.sh` (deploy-skriptet gör det automatiskt och avbryter om den misslyckas).
- Stoppa alla 12 tjänster och timers innan restore (se steg 4).

**Gör inte:**
- Rör aldrig `/opt/azom-agent/.env`. Skripten läser, kopierar och skriver det aldrig (`rsync --exclude=.env`).
- Kör aldrig restore för WordPress-produktion. `restore-azom-data.sh` rör bara `AZOM_DATA_DIR`; WP-prod-restore är fortsatt **nekad** (`WP_OPS_RESTORE`).
- Låt aldrig en agent köra `--execute`.
- Lägg inte till rsync/`--delete` i `backup-azom-data.sh`; uppsamling av outbox-arkivet är separat kod.

## 1. Backup (förutsättning)

```bash
# cwd: /opt/azom-agent (prod) · env: AZOM_USE_MOCK=0
bash bin/backup-azom-data.sh --dry-run
sudo -u azom bash bin/backup-azom-data.sh
# expect: "Backup complete: /var/lib/azom/backups/<ts>; outbox: .../outbox/azom-backup-<ts>.tar.gz"
```

Backupen byggs i `<ts>.partial`, verifieras (`PRAGMA integrity_check`, `tar -tzf`, diskutrymme) och döps om atomiskt först när manifestet (med `tarball_sha256=`) är skrivet. Vid fel städas `.partial` bort och exitkoden är ≠ 0. Därefter packas hela backupen till **ett** arkiv `azom-backup-<ts>.tar.gz` plus `.sha256`-sidecar i en lokal outbox (`AZOM_BACKUP_OUTBOX`, standard `<AZOM_BACKUP_DIR>/outbox`); båda byggs som `.partial` och flyttas på plats (sidecar först, arkiv sist). **Skriptet har inget rsync-/off-box-steg** — separat kod hämtar filerna från outboxen. `--dest` är borttaget och `AZOM_BACKUP_DEST` ignoreras med varning.

## 2. Deploy

```bash
# cwd: /opt/azom-agent (prod) · skriptet byter inte .env
bash bin/deploy.sh --source /srv/build/azom-agent --sha abc1234
# expect: "DRY-RUN: inga ändringar görs" + plan (release_dir, previous, services)

sudo bash bin/deploy.sh --source /srv/build/azom-agent --sha abc1234 --execute
# expect: "Deploy klar: <root>/releases/abc1234 (föregående: ...)"
```

Flöde med `--execute`: förkontroll (`--app-link` symlänkad till `current`, permanent `shared/.env`, inga ospårade runtime-filer i källrepot) → lås (`<root>/.deploy.lock`) → backup → kopiera till `releases/<sha>.partial.*` (`rsync --exclude=.env/.git/.venv`) → länka `shared/.env` till releasen & skriv `RELEASE_SHA` → döp om till slutlig sökväg → bygg och verifiera `<release>/.venv` där (`pip install` + `import ecom_ops`) → atomiskt `current`-byte → `systemctl restart` (standard `azom-dashboard` och `azom-bot`, anpassas med `--service`) + `systemctl is-active` → strikt JSON-poll av `<health-url>/live` och `/ready` (`release_sha`, `dashboard_release`, `telegram_release`, `telegram_alive: true`, `releases_aligned: true` och tidsstämplar efter omstart; standard `http://127.0.0.1:8080`, `--health-timeout 60`) → auto-revert vid fel.

> **Symlänk & katalogstruktur för produktionsreleaser:**
> ```text
> /opt/azom-releases/
> ├── current -> /opt/azom-releases/releases/<sha>
> ├── releases/
> │   └── <sha>/
> │       ├── .venv/          # byggs och importeras före symlink-swap
> │       ├── .env -> /opt/azom-releases/shared/.env
> │       └── RELEASE_SHA
> └── shared/
>     └── .env                # permanent miljöfil som överlever releaser
>
> /opt/azom-agent -> /opt/azom-releases/current
> ```
> Båda systemd-enheterna använder `WorkingDirectory=/opt/azom-agent` samt `EnvironmentFile=-/opt/azom-agent/.env` och `EnvironmentFile=-/opt/azom-releases/shared/.env`. Med `bin/install-ubuntu26.sh --release-layout` initieras strukturen automatiskt.

Installationen skriver ett gemensamt release-ID för dashboarden och Telegramboten. Vid övergång från en vanlig installationskatalog sparas den föregående katalogen under `<app-dir>.pre-release-<tid>-<pid>`. Använd `bin/deploy.sh` för uppdateringar när `current` pekar på en senare release.

Lokala data och loggar kopieras inte in i releasen. Skriptet skapar en tom `.azom-data` för befintliga systemd-enheter. Deras beständiga driftdata ligger i `/var/lib/azom`.

Exempel på bra körning: `--sha` är en git-sha, källan är en färdigbyggd utcheckning. Dåligt: `--sha ../x` (nekas), en `--sha` som redan finns som release (nekas).

## 3. Rollback

- **Automatisk:** vid misslyckad omstart/hälsokontroll skriver skriptet `återställd till <föregående>` och exit ≠ 0. Verifiera: `readlink <root>/current` och `curl -fsS http://127.0.0.1:8080/ready`.
- **Manuell** (efter lyckad deploy som ändå visar sig vara dålig): byt symlänk för hand till en tidigare release (`deploy.sh` nekar en `--sha` som redan finns):

```bash
ln -sfn <root>/releases/<gammal-sha> <root>/current.new && mv -T <root>/current.new <root>/current
sudo systemctl restart azom-dashboard
# expect: /ready svarar 200
```

Om ingen tidigare release fanns tas `current` bort och skriptet ber om manuell åtgärd.

## 4. Restore av Azom-data

```bash
# cwd: /opt/azom-agent · alla 12 tjänster/timers stoppade
sudo systemctl stop azom-dashboard azom-bot \
  azom-cases-poll.timer azom-cases-poll.service \
  azom-retention-purge.timer azom-retention-purge.service \
  azom-shop-intel.timer azom-shop-intel.service \
  azom-daily-brief.timer azom-daily-brief.service \
  azom-backup.timer azom-backup.service
bash bin/restore-azom-data.sh --backup /var/lib/azom/backups/<ts>
# expect: "DRY-RUN: backupen är verifierad ..." (manifest, sha256, tar -tzf, integrity_check OK)

sudo bash bin/restore-azom-data.sh --backup /var/lib/azom/backups/<ts> --owner azom:azom --execute
# expect: "Återställning klar" + rätt ägarskap (azom:azom) före filbyte + läs/skriv-prov som tjänsteanvändare + säkerhetskopia i /var/lib/azom/restore-safety/<ts>/
sudo systemctl start azom-dashboard azom-bot \
  azom-cases-poll.timer azom-retention-purge.timer \
  azom-shop-intel.timer azom-daily-brief.timer azom-backup.timer
```

Skriptet nekar om `manifest.txt` saknas, checksumman inte stämmer, någon odeklarerad databas finns i backupen, `tar -tzf` eller `PRAGMA integrity_check` misslyckas, eller någon av de 12 enheterna är aktiv. Ägarskap (`--owner`, standard tjänsteägare/`azom:azom`) och rättigheter sätts före atomiskt namnbyte, och varje återställd databas testas därefter med skriv-/rollback-transaktion som tjänsteanvändaren. Befintliga databaser kopieras till `restore-safety/<ts>/` före överskrivning. `model_oauth/` och `ssh-keys/` ingår inte i backupen och rörs inte.

## 5. Verifiering

1. `curl -fsS http://127.0.0.1:8080/live` och `/ready` → 200 med förväntad `release_sha` och `"releases_aligned": true`.
2. `sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops ops status` → poller och köer friska.
3. Kontrollera Telegram, Messenger och dashboard enligt [`openclaw-upgrade.md`](openclaw-upgrade.md).

## Oscar-beslut

| Beslut | Standard i skripten |
|--------|---------------------|
| Deploy-rot och `WorkingDirectory` i systemd (`current`-layout) | `AZOM_DEPLOY_ROOT=/opt/azom-releases`; enheterna pekar på `/opt/azom-agent` (länkas till `/opt/azom-releases/current`) |
| Extern backupdestination | Beslutat: inget rsync-steg; arkiv + `.sha256` i lokal outbox |
| Ägare och körrättigheter för skripten | Beslutat: körs av Oscar; dry-run som standard, agenter kör aldrig `--execute` |
