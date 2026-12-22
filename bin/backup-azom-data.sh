#!/usr/bin/env bash
# =============================================================================
# Azom Ops Agent — backup /var/lib/azom (cases.db + telemetry + oauth + escalations)
#
# Creates timestamped online SQLite backups of all runtime SQLite databases
# plus an agent-state tar without runtime databases or installed libraries.
# Finally packs the backup into ONE archive (+ .sha256 sidecar) in a local outbox
# directory so a separate piece of code can pick it up. This script itself has NO
# off-box/rsync step.
#
# Usage (as root or the azom user):
#   bash bin/backup-azom-data.sh
#   bash bin/backup-azom-data.sh --outbox /var/lib/azom/backups/outbox
#   bash bin/backup-azom-data.sh --keep 14        # retain 14 days of backups locally
#   bash bin/backup-azom-data.sh --dry-run        # print the plan, change nothing
#
# Env overrides:
#   AZOM_DATA_DIR (default /var/lib/azom)
#   AZOM_BACKUP_DIR (default /var/lib/azom/backups)
#   AZOM_BACKUP_OUTBOX (default ${AZOM_BACKUP_DIR}/outbox; archive + .sha256 land here)
#   AZOM_BACKUP_MIN_FREE_KB (extra free-space floor in KiB, default 0)
#
# Crash safety: the backup is built in <ts>.partial and renamed to <ts> only after
# integrity checks and the manifest are written. The outbox archive and sidecar are
# built as .partial files and moved into place (sidecar first, archive last).
# =============================================================================
set -euo pipefail
umask 077

DATA_DIR="${AZOM_DATA_DIR:-/var/lib/azom}"
BACKUP_DIR="${AZOM_BACKUP_DIR:-${DATA_DIR}/backups}"
OUTBOX="${AZOM_BACKUP_OUTBOX:-}"
KEEP=30
DRY_RUN=0
MIN_FREE_KB="${AZOM_BACKUP_MIN_FREE_KB:-0}"

log()  { echo -e "\n\033[1;32m==>\033[0m $*"; }
warn() { echo -e "\033[1;33mWARN:\033[0m $*" >&2; }
die()  { echo -e "\033[1;31mERROR:\033[0m $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --outbox) [[ $# -ge 2 ]] || die "--outbox requires an argument"; OUTBOX="$2"; shift 2 ;;
    --dest) die "--dest är borttaget: backupen har inget rsync-steg längre (använd --outbox)" ;;
    --keep) [[ $# -ge 2 ]] || die "--keep requires an argument"; KEEP="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help)
      sed -n '2,28p' "$0" | sed 's/^# \?//'
      exit 0 ;;
    *) die "Unknown arg: $1 (try --help)" ;;
  esac
done

[[ "$KEEP" =~ ^[0-9]+$ ]] || die "--keep must be a non-negative integer (got: ${KEEP})"

[[ -n "$OUTBOX" ]] || OUTBOX="${BACKUP_DIR}/outbox"
if [[ -n "${AZOM_BACKUP_DEST:-}" ]]; then
  warn "AZOM_BACKUP_DEST ignoreras: rsync/off-box-steget är borttaget ur backupskriptet."
fi
[[ "$MIN_FREE_KB" =~ ^[0-9]+$ ]] || die "AZOM_BACKUP_MIN_FREE_KB must be an integer (got: ${MIN_FREE_KB})"

[[ -d "$DATA_DIR" ]] || die "AZOM_DATA_DIR not found: $DATA_DIR"

TS="$(date -u +%Y%m%dT%H%M%SZ)"
STAMP_DIR="${BACKUP_DIR}/${TS}"
BUILD_DIR="${STAMP_DIR}.partial"

if [[ "$DRY_RUN" == "1" ]]; then
  log "DRY-RUN: inga ändringar görs"
  echo "data_dir=${DATA_DIR}"
  echo "build_dir=${BUILD_DIR}"
  echo "final_dir=${STAMP_DIR}"
  echo "keep_days=${KEEP}"
  echo "outbox=${OUTBOX}"
  exit 0
fi

[[ ! -e "${DATA_DIR}/.maintenance.lock" ]] \
  || die "Underhållsläge aktivt (${DATA_DIR}/.maintenance.lock) — backup pausad tills återställning är klar."

mkdir -p "$BACKUP_DIR"

cleanup_partial() {
  local rc=$?
  rm -f "${ARCHIVE_PARTIAL:-/nonexistent}" "${SIDECAR_PARTIAL:-/nonexistent}" 2>/dev/null || true
  if [[ $rc -ne 0 && -d "$BUILD_DIR" ]]; then
    rm -rf "$BUILD_DIR"
    echo -e "\033[1;31mERROR:\033[0m Backup misslyckades (exit ${rc}); ofullständig katalog borttagen." >&2
  fi
}
trap cleanup_partial EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# --- 0) Preflight: free space (Swedish message on failure) ---
need_kb="$(du -sk "$DATA_DIR" 2>/dev/null | cut -f1 || echo 0)"
[[ "$need_kb" =~ ^[0-9]+$ ]] || need_kb=0
[[ "$MIN_FREE_KB" -gt "$need_kb" ]] && need_kb="$MIN_FREE_KB"
avail_kb="$(df -Pk "$BACKUP_DIR" | awk 'NR==2 {print $4}')"
[[ "$avail_kb" =~ ^[0-9]+$ ]] || die "Kunde inte avgöra ledigt diskutrymme för ${BACKUP_DIR}."
if [[ "$avail_kb" -lt "$need_kb" ]]; then
  die "För lite diskutrymme för backup: ${avail_kb} KiB ledigt, ${need_kb} KiB behövs i ${BACKUP_DIR}."
fi

[[ ! -e "$STAMP_DIR" ]] || die "Backupkatalogen finns redan: ${STAMP_DIR}"
mkdir -p "$BUILD_DIR"

backup_sqlite() {
  local source="$1" target="$2"
  if command -v sqlite3 >/dev/null 2>&1 && [[ "$target" != *"'"* ]]; then
    if sqlite3 "$source" ".timeout 10000" ".backup '${target}'"; then
      return 0
    fi
  fi
  local py_bin="python3"
  if ! command -v python3 >/dev/null 2>&1 && [[ -x "/opt/azom-agent/.venv/bin/python" ]]; then
    py_bin="/opt/azom-agent/.venv/bin/python"
  fi
  "$py_bin" - "$source" "$target" <<'PY'
import sqlite3
import sys

source = sqlite3.connect(sys.argv[1], timeout=10)
target = sqlite3.connect(sys.argv[2])
try:
    source.backup(target, pages=256, sleep=0.1)
finally:
    target.close()
    source.close()
PY
}

verify_sqlite() {
  local target="$1" result
  if command -v sqlite3 >/dev/null 2>&1; then
    result="$(sqlite3 "$target" "PRAGMA integrity_check;")" || die "integrity_check kunde inte köras på ${target}"
  else
    local py_bin="python3"
    if ! command -v python3 >/dev/null 2>&1 && [[ -x "/opt/azom-agent/.venv/bin/python" ]]; then
      py_bin="/opt/azom-agent/.venv/bin/python"
    fi
    result="$("$py_bin" -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print(c.execute("PRAGMA integrity_check").fetchone()[0])' "$target")" \
      || die "integrity_check kunde inte köras på ${target}"
  fi
  [[ "$result" == "ok" ]] || die "SQLite integrity_check misslyckades för ${target}: ${result}"
}

entry_sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

# SQLite's online backup API keeps each live database consistent under WAL writes.
declare -a MANIFEST_DB_ENTRIES=()
declare -a EXPECTED_DB_NAMES=()
for database in cases telegram_jobs research_jobs messenger_jobs messenger_proposals wp_change_ledger seo_studio shop_intel market_sync i18n i18n_jobs wp_repair_memory budget_ledger missions; do
  case "$database" in
    cases)
      SOURCE_DB="${DATA_DIR}/cases.db"
      TARGET_DB="${BUILD_DIR}/cases.db"
      ;;
    telegram_jobs)
      SOURCE_DB="${DATA_DIR}/telegram_jobs.sqlite3"
      TARGET_DB="${BUILD_DIR}/telegram_jobs.sqlite3"
      ;;
    research_jobs)
      SOURCE_DB="${DATA_DIR}/research_jobs.sqlite3"
      TARGET_DB="${BUILD_DIR}/research_jobs.sqlite3"
      ;;
    messenger_jobs)
      SOURCE_DB="${DATA_DIR}/messenger_jobs.sqlite3"
      TARGET_DB="${BUILD_DIR}/messenger_jobs.sqlite3"
      ;;
    messenger_proposals)
      SOURCE_DB="${DATA_DIR}/messenger_proposals.sqlite3"
      TARGET_DB="${BUILD_DIR}/messenger_proposals.sqlite3"
      ;;
    wp_change_ledger)
      SOURCE_DB="${DATA_DIR}/wp_change_ledger.sqlite3"
      TARGET_DB="${BUILD_DIR}/wp_change_ledger.sqlite3"
      ;;
    seo_studio)
      SOURCE_DB="${DATA_DIR}/seo_studio.sqlite3"
      TARGET_DB="${BUILD_DIR}/seo_studio.sqlite3"
      ;;
    shop_intel)
      SOURCE_DB="${DATA_DIR}/shop_intel.sqlite3"
      TARGET_DB="${BUILD_DIR}/shop_intel.sqlite3"
      ;;
    market_sync)
      SOURCE_DB="${DATA_DIR}/market_sync.sqlite3"
      TARGET_DB="${BUILD_DIR}/market_sync.sqlite3"
      ;;
    i18n)
      SOURCE_DB="${DATA_DIR}/i18n.sqlite3"
      TARGET_DB="${BUILD_DIR}/i18n.sqlite3"
      ;;
    i18n_jobs)
      SOURCE_DB="${DATA_DIR}/i18n_jobs.sqlite3"
      TARGET_DB="${BUILD_DIR}/i18n_jobs.sqlite3"
      ;;
    wp_repair_memory)
      SOURCE_DB="${DATA_DIR}/wp_repair_memory.sqlite3"
      TARGET_DB="${BUILD_DIR}/wp_repair_memory.sqlite3"
      ;;
    budget_ledger)
      SOURCE_DB="${DATA_DIR}/budget_ledger.sqlite3"
      TARGET_DB="${BUILD_DIR}/budget_ledger.sqlite3"
      ;;
    missions)
      SOURCE_DB="${DATA_DIR}/missions.sqlite3"
      TARGET_DB="${BUILD_DIR}/missions.sqlite3"
      ;;
  esac
  if [[ -f "$SOURCE_DB" ]]; then
    log "Creating online SQLite backup of ${database}"
    backup_sqlite "$SOURCE_DB" "$TARGET_DB"
    verify_sqlite "$TARGET_DB"
    EXPECTED_DB_NAMES+=("${database}")
    MANIFEST_DB_ENTRIES+=("${database}|$(basename "$TARGET_DB")|$(stat -c%s "$TARGET_DB")|$(entry_sha256_of "$TARGET_DB")")
  fi
done

# Fail closed if an unregistered SQLite DB exists under DATA_DIR (would miss online backup / WAL consistency).
for _found_db in "${DATA_DIR}"/*.db "${DATA_DIR}"/*.sqlite "${DATA_DIR}"/*.sqlite3; do
  [[ -e "$_found_db" ]] || continue
  _base_db="$(basename "$_found_db")"
  case "$_base_db" in
    cases.db|telegram_jobs.sqlite3|research_jobs.sqlite3|messenger_jobs.sqlite3|messenger_proposals.sqlite3|wp_change_ledger.sqlite3|seo_studio.sqlite3|shop_intel.sqlite3|market_sync.sqlite3|i18n.sqlite3|i18n_jobs.sqlite3|wp_repair_memory.sqlite3|budget_ledger.sqlite3|missions.sqlite3|web_search_cache.sqlite3)
      ;;
    *)
      die "Oregistrerad SQLite-databas i ${DATA_DIR}: ${_base_db}. Lägg till den i backup- och återställningsregistret."
      ;;
  esac
done

# --- 2) Tar agent state only; omit runtime databases copied above and libraries ---
log "Creating tarball of Azom agent state under ${DATA_DIR}"
TARBALL="${BUILD_DIR}/azom-data.tar.gz"
# model_oauth holds ChatGPT refresh tokens.
# ssh-keys holds per-site private keys for the WordPress file transport.
# wp_file_payloads holds theme and plugin review copies outside the plan record.
# wp_workspaces holds copied source, diffs, and check artifacts; it is excluded.
# wp_review_plans.json metadata is included. A restored plan without its workspace
# is marked not_resumable by the application and cannot resume checks or staging.
# research_artifacts holds rendered per-job briefs/sources; excluded from the tarball
# because research_jobs.sqlite3 is backed up separately and artifacts can grow large.
# On restore without research_artifacts, get_brief() reports artifacts unavailable.
# Take a separate encrypted copy if Oscar needs an off-box restore.
# agent-workspaces and agent-repositories hold real Git checkouts for agent sessions.
# Their branches live in the source repositories, outside AZOM_DATA_DIR, so they are
# excluded like wp_workspaces. missions.sqlite3 keeps the session history. A restored
# session whose checkout is missing needs operator inspection before it can continue.
tar -czf "$TARBALL" \
  --exclude="${BACKUP_DIR}" \
  --exclude="$(basename "$BACKUP_DIR")" \
  --exclude="*/$(basename "$BACKUP_DIR")" \
  --exclude="*/$(basename "$BACKUP_DIR")/*" \
  --exclude="*/__pycache__" \
  --exclude="*/.pytest_cache" \
  --exclude="*/.mypy_cache" \
  --exclude="*/.ruff_cache" \
  --exclude="*/.cache" \
  --exclude="*/.cache/*" \
  --exclude="*/node_modules" \
  --exclude="*/node_modules/*" \
  --exclude="*/.venv" \
  --exclude="*/.venv/*" \
  --exclude="*/venv" \
  --exclude="*/venv/*" \
  --exclude="*/site-packages" \
  --exclude="*/site-packages/*" \
  --exclude="*/cases.db" \
  --exclude="*/cases.db-wal" \
  --exclude="*/cases.db-shm" \
  --exclude="*/telegram_jobs.sqlite3" \
  --exclude="*/telegram_jobs.sqlite3-wal" \
  --exclude="*/telegram_jobs.sqlite3-shm" \
  --exclude="*/research_jobs.sqlite3" \
  --exclude="*/research_jobs.sqlite3-wal" \
  --exclude="*/research_jobs.sqlite3-shm" \
  --exclude="*/messenger_jobs.sqlite3" \
  --exclude="*/messenger_jobs.sqlite3-wal" \
  --exclude="*/messenger_jobs.sqlite3-shm" \
  --exclude="*/messenger_proposals.sqlite3" \
  --exclude="*/messenger_proposals.sqlite3-wal" \
  --exclude="*/messenger_proposals.sqlite3-shm" \
  --exclude="*/wp_change_ledger.sqlite3" \
  --exclude="*/wp_change_ledger.sqlite3-wal" \
  --exclude="*/wp_change_ledger.sqlite3-shm" \
  --exclude="*/seo_studio.sqlite3" \
  --exclude="*/seo_studio.sqlite3-wal" \
  --exclude="*/seo_studio.sqlite3-shm" \
  --exclude="*/shop_intel.sqlite3" \
  --exclude="*/shop_intel.sqlite3-wal" \
  --exclude="*/shop_intel.sqlite3-shm" \
  --exclude="*/market_sync.sqlite3" \
  --exclude="*/market_sync.sqlite3-wal" \
  --exclude="*/market_sync.sqlite3-shm" \
  --exclude="*/i18n.sqlite3" \
  --exclude="*/i18n.sqlite3-wal" \
  --exclude="*/i18n.sqlite3-shm" \
  --exclude="*/i18n_jobs.sqlite3" \
  --exclude="*/i18n_jobs.sqlite3-wal" \
  --exclude="*/i18n_jobs.sqlite3-shm" \
  --exclude="*/wp_repair_memory.sqlite3" \
  --exclude="*/wp_repair_memory.sqlite3-wal" \
  --exclude="*/wp_repair_memory.sqlite3-shm" \
  --exclude="*/budget_ledger.sqlite3" \
  --exclude="*/budget_ledger.sqlite3-wal" \
  --exclude="*/budget_ledger.sqlite3-shm" \
  --exclude="*/missions.sqlite3" \
  --exclude="*/missions.sqlite3-wal" \
  --exclude="*/missions.sqlite3-shm" \
  --exclude="*/web_search_cache.sqlite3*" \
  --exclude="*/model_oauth" \
  --exclude="*/model_oauth/*" \
  --exclude="*/ssh-keys" \
  --exclude="*/ssh-keys/*" \
  --exclude="*/ssh-deploy-keys" \
  --exclude="*/ssh-deploy-keys/*" \
  --exclude="*/wp_file_payloads" \
  --exclude="*/wp_file_payloads/*" \
  --exclude="*/wp_workspaces" \
  --exclude="*/wp_workspaces/*" \
  --exclude="*/agent-workspaces" \
  --exclude="*/agent-workspaces/*" \
  --exclude="*/agent-repositories" \
  --exclude="*/agent-repositories/*" \
  --exclude="*/research_artifacts*" \
  --exclude="*/wp_ssh.lock" \
  --exclude="*/search_router_health.lock" \
  --exclude="*/.maintenance.lock" \
  -C "$(dirname "$DATA_DIR")" \
  "$(basename "$DATA_DIR")"


# --- 3) Verify the tarball is readable end to end ---
log "Verifying tarball"
tar -tzf "$TARBALL" >/dev/null || die "tar -tzf misslyckades: ${TARBALL} är inte läsbar."

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

# --- 4) Manifest (written before the atomic rename) ---
{
  echo "backup_ts=${TS}"
  echo "data_dir=${DATA_DIR}"
  echo "backup_dir=${STAMP_DIR}"
  echo "manifest_version=2"
  EXPECTED_DB_CSV="$(IFS=,; echo "${EXPECTED_DB_NAMES[*]:-none}")"
  [[ -n "$EXPECTED_DB_CSV" ]] || EXPECTED_DB_CSV="none"
  echo "expected_databases=${EXPECTED_DB_CSV}"
  for _entry in "${MANIFEST_DB_ENTRIES[@]:-}"; do
    [[ -n "$_entry" ]] || continue
    IFS='|' read -r _db_name _db_file _db_bytes _db_sha <<< "$_entry"
    echo "db_${_db_name}_file=${_db_file}"
    echo "db_${_db_name}_bytes=${_db_bytes}"
    echo "db_${_db_name}_sha256=${_db_sha}"
  done
  echo "cases_db_bytes=$(stat -c%s "${BUILD_DIR}/cases.db" 2>/dev/null || echo 0)"
  echo "telegram_jobs_db_bytes=$(stat -c%s "${BUILD_DIR}/telegram_jobs.sqlite3" 2>/dev/null || echo 0)"
  echo "research_jobs_db_bytes=$(stat -c%s "${BUILD_DIR}/research_jobs.sqlite3" 2>/dev/null || echo 0)"
  echo "messenger_jobs_db_bytes=$(stat -c%s "${BUILD_DIR}/messenger_jobs.sqlite3" 2>/dev/null || echo 0)"
  echo "messenger_proposals_db_bytes=$(stat -c%s "${BUILD_DIR}/messenger_proposals.sqlite3" 2>/dev/null || echo 0)"
  echo "wp_change_ledger_db_bytes=$(stat -c%s "${BUILD_DIR}/wp_change_ledger.sqlite3" 2>/dev/null || echo 0)"
  echo "seo_studio_db_bytes=$(stat -c%s "${BUILD_DIR}/seo_studio.sqlite3" 2>/dev/null || echo 0)"
  echo "shop_intel_db_bytes=$(stat -c%s "${BUILD_DIR}/shop_intel.sqlite3" 2>/dev/null || echo 0)"
  echo "market_sync_db_bytes=$(stat -c%s "${BUILD_DIR}/market_sync.sqlite3" 2>/dev/null || echo 0)"
  echo "i18n_db_bytes=$(stat -c%s "${BUILD_DIR}/i18n.sqlite3" 2>/dev/null || echo 0)"
  echo "i18n_jobs_db_bytes=$(stat -c%s "${BUILD_DIR}/i18n_jobs.sqlite3" 2>/dev/null || echo 0)"
  echo "wp_repair_memory_db_bytes=$(stat -c%s "${BUILD_DIR}/wp_repair_memory.sqlite3" 2>/dev/null || echo 0)"
  echo "budget_ledger_db_bytes=$(stat -c%s "${BUILD_DIR}/budget_ledger.sqlite3" 2>/dev/null || echo 0)"
  echo "missions_db_bytes=$(stat -c%s "${BUILD_DIR}/missions.sqlite3" 2>/dev/null || echo 0)"
  echo "tarball_bytes=$(stat -c%s "$TARBALL" 2>/dev/null || echo 0)"
  echo "tarball_sha256=$(sha256_of "$TARBALL")"
  echo "outbox=${OUTBOX}"
} > "${BUILD_DIR}/manifest.txt"

# --- 5) Atomic publish: a directory without manifest.txt is never a valid backup ---
mv "$BUILD_DIR" "$STAMP_DIR" || die "Kunde inte publicera backupen: ${STAMP_DIR}"

# --- 6) Retention: only complete backups (with manifest.txt) older than KEEP days ---
log "Pruning backups older than ${KEEP} days"
while IFS= read -r old_dir; do
  [[ -n "$old_dir" && "$old_dir" != "$STAMP_DIR" && -f "${old_dir}/manifest.txt" ]] || continue
  rm -rf "$old_dir"
done < <(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20*' ! -name '*.partial' -mtime "+${KEEP}")
# Stale partial directories from a hard-killed run (older than one day).
find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20*.partial' -mtime +1 -exec rm -rf {} + 2>/dev/null || true

# --- 7) Pack ONE archive + .sha256 sidecar into the local outbox (atomic, archive last) ---
log "Packing outbox archive in ${OUTBOX}"
mkdir -p "$OUTBOX"
ARCHIVE_NAME="azom-backup-${TS}.tar.gz"
ARCHIVE_PARTIAL="${OUTBOX}/${ARCHIVE_NAME}.partial"
SIDECAR_PARTIAL="${OUTBOX}/${ARCHIVE_NAME}.sha256.partial"
tar -czf "$ARCHIVE_PARTIAL" -C "$BACKUP_DIR" "$TS" || die "Kunde inte paketera backupen till ${ARCHIVE_PARTIAL} (lokal backup finns: ${STAMP_DIR})."
tar -tzf "$ARCHIVE_PARTIAL" >/dev/null || die "tar -tzf misslyckades för outbox-arkivet (lokal backup finns: ${STAMP_DIR})."
echo "$(sha256_of "$ARCHIVE_PARTIAL")  ${ARCHIVE_NAME}" > "$SIDECAR_PARTIAL"
mv "$SIDECAR_PARTIAL" "${OUTBOX}/${ARCHIVE_NAME}.sha256" || die "Kunde inte publicera sidecar."
mv "$ARCHIVE_PARTIAL" "${OUTBOX}/${ARCHIVE_NAME}" || die "Kunde inte publicera outbox-arkivet."
if [[ "$(id -u)" -eq 0 ]]; then
  _bak_owner=""
  if [[ -n "${AZOM_SERVICE_USER:-}" ]]; then
    _bak_owner="${AZOM_SERVICE_USER}:${AZOM_SERVICE_GROUP:-${AZOM_SERVICE_USER}}"
  elif _data_ug="$(stat -c '%u:%g' "$DATA_DIR" 2>/dev/null)" && [[ "$_data_ug" != "0:0" ]]; then
    _bak_owner="$_data_ug"
  elif id -u azom >/dev/null 2>&1; then
    _bak_owner="azom:azom"
  fi
  if [[ -n "$_bak_owner" ]]; then
    chown -R "$_bak_owner" "$STAMP_DIR" "$OUTBOX" "${BACKUP_DIR}" 2>/dev/null || true
  fi
fi
# Prune old outbox archives that have a sidecar (pick-up code may remove them earlier).
while IFS= read -r old_archive; do
  [[ -f "${old_archive}.sha256" ]] || continue
  rm -f "$old_archive" "${old_archive}.sha256"
done < <(find "$OUTBOX" -mindepth 1 -maxdepth 1 -type f -name 'azom-backup-*.tar.gz' -mtime "+${KEEP}")

ok_size="$(du -sh "$STAMP_DIR" | cut -f1)"
log "Backup complete: ${STAMP_DIR} (${ok_size}); outbox: ${OUTBOX}/${ARCHIVE_NAME}"
