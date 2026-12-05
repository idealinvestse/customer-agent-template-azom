#!/usr/bin/env bash
# =============================================================================
# Azom Ops Agent — release deploy with atomic symlink swap and auto-revert
#
# DRY-RUN BY DEFAULT. Nothing is changed unless --execute is given.
# This script is never run by agents; Oscar runs it on the host (see
# docs/runbooks/deploy-rollback.md).
#
# Flow (--execute): lock -> backup -> copy source to releases/<sha> ->
#   atomic `current` symlink swap -> restart services -> poll /live and /ready ->
#   auto-revert (symlink + restart) when a step or the health poll fails.
#
# Never touches .env (it is excluded from the release copy and never read).
# Never deploys to WordPress production; it only manages the Azom app tree.
#
# Usage:
#   bash bin/deploy.sh --source /path/to/checkout --sha abc1234            # dry-run
#   bash bin/deploy.sh --source /path/to/checkout --sha abc1234 --execute
#
# Options:
#   --source DIR           built checkout to release (required)
#   --sha ID               release id, [A-Za-z0-9._-]+ (required)
#   --root DIR             deploy root (default: AZOM_DEPLOY_ROOT or /opt/azom-releases)
#   --service NAME         systemd unit to restart; repeatable (default azom-dashboard)
#   --health-url URL       base URL for /live and /ready (default http://127.0.0.1:8080)
#   --health-timeout SEC   total poll budget per endpoint (default 60)
#   --execute              actually deploy
#
# Env overrides:
#   AZOM_DEPLOY_ROOT, AZOM_BACKUP_SCRIPT (default: bin/backup-azom-data.sh),
#   AZOM_DEPLOY_POLL_INTERVAL (seconds, default 2)
# =============================================================================
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${AZOM_DEPLOY_ROOT:-/opt/azom-releases}"
BACKUP_SCRIPT="${AZOM_BACKUP_SCRIPT:-${SCRIPT_DIR}/backup-azom-data.sh}"
POLL_INTERVAL="${AZOM_DEPLOY_POLL_INTERVAL:-2}"
SOURCE=""
SHA=""
HEALTH_URL="http://127.0.0.1:8080"
HEALTH_TIMEOUT=60
EXECUTE=0
SERVICES=()

log()  { echo -e "\n\033[1;32m==>\033[0m $*"; }
warn() { echo -e "\033[1;33mWARN:\033[0m $*" >&2; }
die()  { echo -e "\033[1;31mERROR:\033[0m $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --source) [[ $# -ge 2 ]] || die "--source kräver ett argument"; SOURCE="$2"; shift 2 ;;
    --sha) [[ $# -ge 2 ]] || die "--sha kräver ett argument"; SHA="$2"; shift 2 ;;
    --root) [[ $# -ge 2 ]] || die "--root kräver ett argument"; ROOT="$2"; shift 2 ;;
    --service) [[ $# -ge 2 ]] || die "--service kräver ett argument"; SERVICES+=("$2"); shift 2 ;;
    --health-url) [[ $# -ge 2 ]] || die "--health-url kräver ett argument"; HEALTH_URL="$2"; shift 2 ;;
    --health-timeout) [[ $# -ge 2 ]] || die "--health-timeout kräver ett argument"; HEALTH_TIMEOUT="$2"; shift 2 ;;
    --execute) EXECUTE=1; shift ;;
    -h|--help) sed -n '2,32p' "$0" | sed 's/^# \?//'; exit 0 ;;
    *) die "Okänt argument: $1 (prova --help)" ;;
  esac
done

[[ ${#SERVICES[@]} -gt 0 ]] || SERVICES=("azom-dashboard")
[[ -n "$SOURCE" ]] || die "--source saknas"
[[ -n "$SHA" ]] || die "--sha saknas"
[[ "$SHA" =~ ^[A-Za-z0-9._-]+$ && "$SHA" != "." && "$SHA" != ".." ]] || die "Ogiltigt --sha: ${SHA}"
[[ "$HEALTH_TIMEOUT" =~ ^[0-9]+$ ]] || die "--health-timeout måste vara ett heltal"
[[ "$POLL_INTERVAL" =~ ^[0-9]+$ ]] || die "AZOM_DEPLOY_POLL_INTERVAL måste vara ett heltal"
[[ -d "$SOURCE" ]] || die "Källkatalogen finns inte: ${SOURCE}"
[[ -n "$ROOT" && "$ROOT" != "/" ]] || die "Ogiltig --root"

RELEASES="${ROOT}/releases"
RELEASE_DIR="${RELEASES}/${SHA}"
CURRENT="${ROOT}/current"
PREVIOUS=""
if [[ -L "$CURRENT" ]]; then
  PREVIOUS="$(readlink "$CURRENT")"
fi

if [[ "$EXECUTE" != "1" ]]; then
  log "DRY-RUN: inga ändringar görs (lägg till --execute för att köra)"
  echo "root=${ROOT}"
  echo "source=${SOURCE}"
  echo "release_dir=${RELEASE_DIR}"
  echo "previous=${PREVIOUS:-none}"
  echo "services=${SERVICES[*]}"
  echo "steps=backup(${BACKUP_SCRIPT}) -> copy (rsync, exclude .env) -> symlink swap -> restart -> poll ${HEALTH_URL}/live,/ready (${HEALTH_TIMEOUT}s) -> auto-revert on failure"
  exit 0
fi

[[ ! -e "$RELEASE_DIR" ]] || die "Releasen finns redan: ${RELEASE_DIR} (välj ny --sha)"
[[ -f "$BACKUP_SCRIPT" ]] || die "Backupskriptet saknas: ${BACKUP_SCRIPT}"

mkdir -p "$RELEASES"
LOCK_DIR="${ROOT}/.deploy.lock"
mkdir "$LOCK_DIR" 2>/dev/null || die "En annan deploy pågår (lås: ${LOCK_DIR}). Ta bort låset först om det är kvar efter en krasch."
cleanup() {
  rm -rf "${RELEASE_DIR}.partial" "${CURRENT}.new" 2>/dev/null || true
  rmdir "$LOCK_DIR" 2>/dev/null || true
}
trap cleanup EXIT

swap_symlink() {
  local target="$1"
  ln -sfn "$target" "${CURRENT}.new"
  mv -T "${CURRENT}.new" "$CURRENT"
}

restart_services() {
  local svc
  for svc in "${SERVICES[@]}"; do
    systemctl restart "$svc" || return 1
  done
}

poll_endpoint() {
  local path="$1" waited=0
  while true; do
    if curl -fsS --max-time 5 "${HEALTH_URL}${path}" >/dev/null 2>&1; then
      return 0
    fi
    [[ "$waited" -lt "$HEALTH_TIMEOUT" ]] || return 1
    sleep "$POLL_INTERVAL"
    waited=$((waited + POLL_INTERVAL))
    [[ "$POLL_INTERVAL" -gt 0 ]] || waited=$((waited + 1))
  done
}

revert() {
  local reason="$1"
  warn "Återställer: ${reason}"
  if [[ -n "$PREVIOUS" ]]; then
    swap_symlink "$PREVIOUS" || warn "Kunde inte återställa symlänken till ${PREVIOUS} — åtgärda manuellt!"
    restart_services || warn "Omstart efter återställning misslyckades — åtgärda manuellt!"
    die "Deploy misslyckades (${reason}); återställd till ${PREVIOUS}."
  fi
  rm -f "$CURRENT"
  die "Deploy misslyckades (${reason}); ingen tidigare release fanns — ${CURRENT} borttagen, åtgärda manuellt."
}

log "Backup före deploy"
bash "$BACKUP_SCRIPT" || die "Backup misslyckades — deploy avbruten, inget ändrat."

log "Kopierar ${SOURCE} -> ${RELEASE_DIR} (.env exkluderas)"
mkdir -p "${RELEASE_DIR}.partial"
rsync -a --exclude=.env --exclude=.git --exclude=.venv --exclude=__pycache__ "${SOURCE}/" "${RELEASE_DIR}.partial/" \
  || die "Kopieringen av releasen misslyckades — inget ändrat."
mv "${RELEASE_DIR}.partial" "$RELEASE_DIR"

log "Byter current -> ${RELEASE_DIR}"
swap_symlink "$RELEASE_DIR" || die "Symlänksbyte misslyckades."

log "Startar om: ${SERVICES[*]}"
restart_services || revert "omstart misslyckades"

for endpoint in /live /ready; do
  log "Väntar på ${HEALTH_URL}${endpoint}"
  poll_endpoint "$endpoint" || revert "${endpoint} blev inte friskt inom ${HEALTH_TIMEOUT}s"
done

log "Deploy klar: ${RELEASE_DIR} (föregående: ${PREVIOUS:-none})"
