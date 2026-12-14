#!/usr/bin/env bash
# =============================================================================
# Azom Ops Agent — restore /var/lib/azom state from a published backup
#
# DRY-RUN BY DEFAULT. Nothing is changed unless --execute is given.
# Never run by agents; Oscar runs it on the host (docs/runbooks/deploy-rollback.md).
#
# Restores ONLY Azom's own data directory (SQLite databases + agent-state tar).
# It never restores or touches WordPress production, .env, model_oauth or ssh-keys.
#
# Verifies before touching anything: manifest.txt exists, tarball sha256 matches
# the manifest, tar -tzf succeeds, every SQLite copy passes PRAGMA integrity_check.
# Existing databases are copied to <data>/restore-safety/<ts>/ before overwrite.
# Services must be stopped first (the script refuses if a --service is active).
#
# Usage:
#   bash bin/restore-azom-data.sh --backup /var/lib/azom/backups/20261205T120000Z
#   bash bin/restore-azom-data.sh --backup <dir> --execute
#
# Options:
#   --backup DIR      published backup directory containing manifest.txt (required)
#   --data-dir DIR    target data dir (default: AZOM_DATA_DIR or /var/lib/azom)
#   --service NAME    unit that must be inactive; repeatable (default azom-dashboard, azom-bot)
#   --execute         actually restore
# =============================================================================
set -euo pipefail
umask 077

DATA_DIR="${AZOM_DATA_DIR:-/var/lib/azom}"
BACKUP=""
EXECUTE=0
SERVICES=()

log()  { echo -e "\n\033[1;32m==>\033[0m $*"; }
die()  { echo -e "\033[1;31mERROR:\033[0m $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --backup) [[ $# -ge 2 ]] || die "--backup kräver ett argument"; BACKUP="$2"; shift 2 ;;
    --data-dir) [[ $# -ge 2 ]] || die "--data-dir kräver ett argument"; DATA_DIR="$2"; shift 2 ;;
    --service) [[ $# -ge 2 ]] || die "--service kräver ett argument"; SERVICES+=("$2"); shift 2 ;;
    --execute) EXECUTE=1; shift ;;
    -h|--help) sed -n '2,24p' "$0" | sed 's/^# \?//'; exit 0 ;;
    *) die "Okänt argument: $1 (prova --help)" ;;
  esac
done

# Maintenance mode: every service/timer that can write during a restore
# must be stopped (long-lived services plus scheduled poll/retention/backup jobs).
[[ ${#SERVICES[@]} -gt 0 ]] || SERVICES=(
  "azom-dashboard" "azom-bot"
  "azom-cases-poll.timer" "azom-cases-poll.service"
  "azom-retention-purge.timer" "azom-retention-purge.service"
  "azom-shop-intel.timer" "azom-shop-intel.service"
  "azom-backup.timer" "azom-backup.service"
)
[[ -n "$BACKUP" ]] || die "--backup saknas"
[[ -d "$BACKUP" ]] || die "Backupkatalogen finns inte: ${BACKUP}"
[[ -n "$DATA_DIR" && "$DATA_DIR" != "/" ]] || die "Ogiltig --data-dir"
[[ -d "$DATA_DIR" ]] || die "Datakatalogen finns inte: ${DATA_DIR}"
[[ "$BACKUP" != *.partial ]] || die "Ofullständig backup (.partial) kan inte återställas."

MANIFEST="${BACKUP}/manifest.txt"
TARBALL="${BACKUP}/azom-data.tar.gz"
[[ -f "$MANIFEST" ]] || die "manifest.txt saknas i ${BACKUP} — inte en komplett backup."
[[ -f "$TARBALL" ]] || die "azom-data.tar.gz saknas i ${BACKUP}."

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

expected="$(grep '^tarball_sha256=' "$MANIFEST" | head -n1 | cut -d= -f2)"
[[ -n "$expected" ]] || die "tarball_sha256 saknas i manifestet — backupen kan inte verifieras."
actual="$(sha256_of "$TARBALL")"
[[ "$expected" == "$actual" ]] || die "Checksumman stämmer inte för ${TARBALL} (manifest ${expected}, faktisk ${actual}). Återställning avbruten."
tar -tzf "$TARBALL" >/dev/null || die "tar -tzf misslyckades — tarballen är skadad."

manifest_value() {
  grep "^$1=" "$MANIFEST" | head -n1 | cut -d= -f2 || true
}

# --- declared-database completeness (manifest v2 + legacy byte counts) ----
# A manifest that declares a database whose file is missing, truncated, or
# altered must refuse BEFORE any live data is touched.
MANIFEST_VERSION="$(manifest_value manifest_version)"
declare -A _DECLARED_FILES_BY_DB=()
while IFS= read -r _line; do
  [[ -n "$_line" ]] || continue
  _key="${_line%%=*}"
  _fname="${_line#*=}"
  [[ -n "$_fname" && "$_fname" != */* && "$_fname" != "." && "$_fname" != ".." ]] \
    || die "Ogiltigt databasfilnamn i manifestet: ${_fname}"
  _db_name="${_key#db_}"
  _db_name="${_db_name%_file}"
  _DECLARED_FILES_BY_DB["$_db_name"]="${_fname}"
  [[ -f "${BACKUP}/${_fname}" ]] || die "Databas saknas i backupen: ${_fname}"
  _declared_bytes="$(manifest_value "db_${_db_name}_bytes")"
  _declared_sha="$(manifest_value "db_${_db_name}_sha256")"
  [[ "$_declared_bytes" =~ ^[0-9]+$ ]] \
    || die "Databasens storlek saknas eller är ogiltig för ${_fname}"
  [[ "$_declared_sha" =~ ^[0-9a-f]{64}$ ]] \
    || die "Databasens SHA-256 saknas eller är ogiltig för ${_fname}"
  _actual_bytes="$(stat -c%s "${BACKUP}/${_fname}")"
  [[ "$_declared_bytes" == "$_actual_bytes" ]] \
    || die "Databasens storlek stämmer inte för ${_fname}: manifest=${_declared_bytes} faktisk=${_actual_bytes}"
  [[ "$_declared_sha" == "$(sha256_of "${BACKUP}/${_fname}")" ]] \
    || die "Databasens SHA-256 stämmer inte för ${_fname}"
done < <(grep -E '^db_[a-z0-9_]+_file=' "$MANIFEST" || true)

_expected_dbs="$(manifest_value expected_databases)"
if [[ -n "$_expected_dbs" && "$_expected_dbs" != "none" ]]; then
  IFS=',' read -r -a _exp_list <<< "$_expected_dbs"
  for _exp_db in "${_exp_list[@]}"; do
    [[ -n "$_exp_db" ]] || continue
    [[ -n "${_DECLARED_FILES_BY_DB[$_exp_db]:-}" ]] \
      || die "Förväntad databas saknar filpost i manifestet: ${_exp_db}"
  done
fi

declare -A _LEGACY_DB_FILES=(
  [cases_db]="cases.db"
  [telegram_jobs_db]="telegram_jobs.sqlite3"
  [research_jobs_db]="research_jobs.sqlite3"
  [messenger_jobs_db]="messenger_jobs.sqlite3"
  [messenger_proposals_db]="messenger_proposals.sqlite3"
  [wp_change_ledger_db]="wp_change_ledger.sqlite3"
  [seo_studio_db]="seo_studio.sqlite3"
  [shop_intel_db]="shop_intel.sqlite3"
  [market_sync_db]="market_sync.sqlite3"
  [i18n_db]="i18n.sqlite3"
)
for _key in "${!_LEGACY_DB_FILES[@]}"; do
  _declared="$(manifest_value "${_key}_bytes")"
  case "$_declared" in
    ''|*[!0-9]*) continue ;;
  esac
  if (( _declared > 0 )); then
    [[ -f "${BACKUP}/${_LEGACY_DB_FILES[$_key]}" ]] \
      || die "Databas saknas i backupen: ${_LEGACY_DB_FILES[$_key]}"
    if [[ "$MANIFEST_VERSION" == "2" ]]; then
      _v2_name="${_key%_db}"
      [[ -n "${_DECLARED_FILES_BY_DB[$_v2_name]:-}" ]] \
        || die "Manifest v2 saknar db_${_v2_name}_file/sha256 för ${_LEGACY_DB_FILES[$_key]}"
    fi
  fi
done
_tarball_declared="$(manifest_value tarball_bytes)"
case "$_tarball_declared" in
  ''|*[!0-9]*) ;;
  *)
    if (( _tarball_declared > 0 )); then
      [[ "$(stat -c%s "$TARBALL")" == "$_tarball_declared" ]] \
        || die "Tarballens storlek stämmer inte: manifest=${_tarball_declared}"
    fi
    ;;
esac

DBS=()
for db in "$BACKUP"/*.db "$BACKUP"/*.sqlite3; do
  [[ -f "$db" ]] && DBS+=("$db")
done

verify_db() {
  local db="$1" result
  command -v sqlite3 >/dev/null 2>&1 || die "sqlite3 krävs för att verifiera ${db}."
  result="$(sqlite3 "$db" "PRAGMA integrity_check;")" || die "integrity_check kunde inte köras på ${db}"
  [[ "$result" == "ok" ]] || die "SQLite integrity_check misslyckades för ${db}: ${result}"
}
for db in "${DBS[@]}"; do
  verify_db "$db"
done

if [[ "$EXECUTE" != "1" ]]; then
  log "DRY-RUN: backupen är verifierad men inga ändringar görs (lägg till --execute)"
  echo "backup=${BACKUP}"
  echo "data_dir=${DATA_DIR}"
  echo "databases=${#DBS[@]}"
  echo "tarball_sha256=${actual}"
  exit 0
fi

for svc in "${SERVICES[@]}"; do
  if systemctl is-active --quiet "$svc" 2>/dev/null; then
    die "Tjänsten ${svc} körs. Stoppa den innan återställning (systemctl stop ${svc})."
  fi
done

MAINT_LOCK="${DATA_DIR}/.maintenance.lock"
MAINT_CREATED=0
STAGE_DIR=""
cleanup_restore() {
  rm -rf "${STAGE_DIR:-/nonexistent}" 2>/dev/null || true
  if [[ "${MAINT_CREATED:-0}" -eq 1 ]]; then
    rm -f "${MAINT_LOCK:-/nonexistent}" 2>/dev/null || true
  fi
}
trap cleanup_restore EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

(
  set -o noclobber
  printf 'restore pid=%s ts=%s\n' "$$" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$MAINT_LOCK"
) 2>/dev/null || die "Underhållsläge redan aktivt (${MAINT_LOCK}). Avbryter för att undvika samtidig ändring."
MAINT_CREATED=1

STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/azom-restore-stage.XXXXXX")" || die "Kunde inte skapa temporär uppackningskatalog."
log "Packar upp och verifierar tarball i temporär katalog ${STAGE_DIR}"
tar -xzf "$TARBALL" -C "$STAGE_DIR" --strip-components=1 || die "Tar-uppackning till staging misslyckades; live-data har inte rörts."
rm -f "${STAGE_DIR}/.maintenance.lock" "${STAGE_DIR}/"*-wal "${STAGE_DIR}/"*-shm 2>/dev/null || true

TS="$(date -u +%Y%m%dT%H%M%SZ)"
SAFETY="${DATA_DIR}/restore-safety/${TS}"
mkdir -p "$SAFETY"

log "Sparar befintliga databaser i ${SAFETY}"
for db in "${DBS[@]}"; do
  name="$(basename "$db")"
  for suffix in "" "-wal" "-shm"; do
    if [[ -f "${DATA_DIR}/${name}${suffix}" ]]; then
      cp -p "${DATA_DIR}/${name}${suffix}" "${SAFETY}/${name}${suffix}"
    fi
  done
done

log "Aktiverar återställt agenttillstånd från staging till ${DATA_DIR}"
cp -a "${STAGE_DIR}/." "${DATA_DIR}/" || die "Aktivering från staging misslyckades; säkerhetskopior finns i ${SAFETY}."

log "Återställer databaser"
for db in "${DBS[@]}"; do
  name="$(basename "$db")"
  rm -f "${DATA_DIR}/${name}-wal" "${DATA_DIR}/${name}-shm"
  cp "$db" "${DATA_DIR}/${name}.restoring"
  mv -f "${DATA_DIR}/${name}.restoring" "${DATA_DIR}/${name}"
  verify_db "${DATA_DIR}/${name}"
done

log "Återställning klar. Starta tjänsterna manuellt och verifiera (/ready, ops status). Säkerhetskopia: ${SAFETY}"
