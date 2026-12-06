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

[[ ${#SERVICES[@]} -gt 0 ]] || SERVICES=("azom-dashboard" "azom-bot")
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

log "Återställer agentens tillstånd (tar) till ${DATA_DIR}"
tar -xzf "$TARBALL" -C "$DATA_DIR" --strip-components=1 || die "Tar-uppackning misslyckades; säkerhetskopior finns i ${SAFETY}."

log "Återställer databaser"
for db in "${DBS[@]}"; do
  name="$(basename "$db")"
  rm -f "${DATA_DIR}/${name}-wal" "${DATA_DIR}/${name}-shm"
  cp "$db" "${DATA_DIR}/${name}.restoring"
  mv -f "${DATA_DIR}/${name}.restoring" "${DATA_DIR}/${name}"
  verify_db "${DATA_DIR}/${name}"
done

log "Återställning klar. Starta tjänsterna manuellt och verifiera (/ready, ops status). Säkerhetskopia: ${SAFETY}"
