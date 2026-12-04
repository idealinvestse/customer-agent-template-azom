# Driftmanual: `cases.db` korrupt eller SQLite I/O-fel

**Syfte:** Återställa eller ersätta en korrupt `cases.db` utan dataförlust eller inkonsekvent WAL-tillstånd.  
**Målgrupp:** Oscar (`full_admin`) och driftsansvarig.  
**Läs först:** [`PILOT_OPS.md`](../PILOT_OPS.md), [`CASES.md`](../CASES.md) och [`CURRENT_STATE.md`](../CURRENT_STATE.md).

## Ordlista

| Term | Betydelse |
|------|-----------|
| **`cases.db`** | Huvuddatabasen i SQLite WAL-läge för kundärenden, utkast och meddelandetrådar under `AZOM_DATA_DIR`. |
| **WAL (`-wal` / `-shm`)** | Write-Ahead Logging i SQLite; måste checkas av (`PRAGMA wal_checkpoint(TRUNCATE);`) eller kopieras med SQLite online backup (`bin/backup-azom-data.sh`) för att ge en hel kopia. |
| **Systemd vs Docker-sökväg** | Under Ubuntu systemd ligger data i `/var/lib/azom` (kod i `/opt/azom-agent`, loggar i `/var/log/azom`). Under Docker Compose ligger data i `/app/.azom-data`. |

## Gör / Gör inte

**Gör:**
- Stoppa `azom-cases-poll.timer` (och pausa skrivande tjänster) innan du ersätter `cases.db` på disk.
- Ta alltid en säkerhetskopia av den korrupta filen (inklusive `-wal` och `-shm`) innan återställning.

**Gör inte:**
- Kopiera aldrig en aktiv SQLite-fil utan `wal_checkpoint` eller online backup API.
- Radera aldrig `-wal`-filen ensam medan en process fortfarande håller databasen öppen.

## Symptom

- `sqlite3.DatabaseError: database disk image is malformed`
- `sqlite3.OperationalError: disk I/O error`
- Ärende-pollen (`azom-cases-poll`) kraschar; webbpanelen `/cases` returnerar HTTP `500`

## Diagnos

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0 (AZOM_DATA_DIR=/var/lib/azom; i Docker Compose: /app/.azom-data)
sudo -u azom sqlite3 /var/lib/azom/cases.db "PRAGMA integrity_check;"
# expect: "ok" — annars felbeskrivning från SQLite

df -h /var/lib/azom
ls -la /var/lib/azom/cases.db*
# expect: ledigt diskutrymme och ägarskap azom:azom (mode 600/644)
```

## Åtgärd

1. **Om disken är full (kör städning och GC):**

   ```bash
   # cwd: /opt/azom-agent (prod systemd)
   # env: AZOM_USE_MOCK=0
   sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops --actor oscar ops gc --dry-run
   sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops --actor oscar ops gc
   sudo -u azom /opt/azom-agent/.venv/bin/python -c "
   from ecom_ops.telemetry import rotate_telemetry
   print(rotate_telemetry(retention_days=30))
   "
   # expect: JSON/utskrift med frigjorda byte, rensade utgångna wr-*/pv-* och roterade loggar
   ```

   I webbpanelen kan Oscar även inspektera diskutrymme och köra GC via **`/ops/runtime`** (`POST /ops/runtime/gc`). Äldre datumstämplade backuper i `/var/lib/azom/backups/20*` hanteras automatiskt av `bin/backup-azom-data.sh --keep 14` (standard retention 30 dagar).

2. **Om `cases.db` är korrupt (återställ från senaste online-backup):**

   `bin/backup-azom-data.sh` använder SQLite online backup API och skapar konsekventa snapshots i `/var/lib/azom/backups/<UTC-timestamp>/cases.db` (utan `-wal`-inkonsistens).

   ```bash
   # cwd: /opt/azom-agent (prod systemd)
   # env: AZOM_USE_MOCK=0
   sudo systemctl stop azom-cases-poll.timer azom-cases-poll.service azom-dashboard

   LATEST=$(ls -td /var/lib/azom/backups/20* | head -1)
   echo "Restoring from: $LATEST"

   TS=$(date +%s)
   sudo -u azom cp /var/lib/azom/cases.db "/var/lib/azom/cases.db.corrupt.${TS}"
   [ -f /var/lib/azom/cases.db-wal ] && sudo -u azom mv /var/lib/azom/cases.db-wal "/var/lib/azom/cases.db-wal.corrupt.${TS}"
   [ -f /var/lib/azom/cases.db-shm ] && sudo -u azom mv /var/lib/azom/cases.db-shm "/var/lib/azom/cases.db-shm.corrupt.${TS}"

   sudo cp "$LATEST/cases.db" /var/lib/azom/cases.db
   sudo chown azom:azom /var/lib/azom/cases.db
   sudo chmod 600 /var/lib/azom/cases.db

   sudo -u azom sqlite3 /var/lib/azom/cases.db "PRAGMA integrity_check;"
   sudo systemctl start azom-dashboard azom-cases-poll.timer
   # expect: PRAGMA integrity_check svarar "ok" och tjänsterna blir active
   ```

3. **Om filrättigheterna är fel:**

   ```bash
   # cwd: /opt/azom-agent (prod systemd)
   # env: AZOM_USE_MOCK=0
   sudo chown azom:azom /var/lib/azom/cases.db*
   sudo chmod 600 /var/lib/azom/cases.db
   # expect: azom:azom äger filerna med läs-/skrivrätt för azom
   ```

## Verifiering

```bash
# cwd: /opt/azom-agent (prod systemd)
# env: AZOM_USE_MOCK=0
sudo -u azom sqlite3 /var/lib/azom/cases.db "SELECT COUNT(*) FROM cases;"
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops cases list --status open,escalated
sudo -u azom /opt/azom-agent/.venv/bin/python -m ecom_ops ops status
# expect: heltal från SQLite, JSON med ok: true från cases list och frisk ops status
```
