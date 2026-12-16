#!/usr/bin/env bash
# =============================================================================
# Azom Ops Agent — release deploy with atomic symlink swap and auto-revert
#
# DRY-RUN BY DEFAULT. Nothing is changed unless --execute is given.
# This script is never run by agents; Oscar runs it on the host (see
# docs/runbooks/deploy-rollback.md).
#
# Flow (--execute): preflight (app-link, shared .env, tracked runtime files) ->
#   lock -> backup -> copy source to a temporary release directory ->
#   link shared/.env + write RELEASE_SHA -> rename -> build & verify .venv ->
#   atomic `current` symlink swap -> restart services -> verify active &
#   strict JSON /live + /ready (release_sha, telegram_alive, post-restart timestamps) ->
#   auto-revert (symlink + restart) when a step or the health poll fails.
#
# Never copies source/.env into a release and never reads secret values.
# Never deploys to WordPress production; it only manages the Azom app tree.
#
# Usage:
#   bash bin/deploy.sh --source /path/to/checkout --sha abc1234            # dry-run
#   bash bin/deploy.sh --source /path/to/checkout --sha abc1234 --execute
#
# Options:
#   --source DIR               built checkout to release (required)
#   --sha ID                   release id, [A-Za-z0-9._-]+ (required)
#   --root DIR                 deploy root (default: AZOM_DEPLOY_ROOT or /opt/azom-releases)
#   --service NAME             systemd unit to restart; repeatable (default azom-dashboard + azom-bot)
#   --health-url URL           base URL for /live and /ready (default http://127.0.0.1:8080)
#   --health-timeout SEC       total poll budget per endpoint (default 60)
#   --env-file PATH            persistent shared .env file (default <root>/shared/.env)
#   --app-link PATH            live app symlink that must point to <root>/current
#   --python BIN               Python binary used for venv build and JSON checks
#   --skip-venv                skip building/verifying <release>/.venv
#   --allow-unlinked-app-dir   allow --app-link to be absent/non-symlink (not recommended)
#   --allow-missing-env        allow missing shared .env (not recommended)
#   --allow-untracked          allow deploying git checkout with untracked runtime files
#   --allow-dirty              allow deploying git checkout with uncommitted tracked edits
#   --allow-stale-mail-poll    do not fail /ready solely due to stale last_case_poll marker
#   --skip-release-verify      do not require /ready to report strict release_sha alignment
#   --execute                  actually deploy
#
# Env overrides:
#   AZOM_DEPLOY_ROOT, AZOM_BACKUP_SCRIPT (default: bin/backup-azom-data.sh),
#   AZOM_DEPLOY_POLL_INTERVAL (seconds, default 2), AZOM_SHARED_ENV,
#   AZOM_DEPLOY_APP_LINK, AZOM_DEPLOY_PYTHON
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
SHARED_ENV="${AZOM_SHARED_ENV:-}"
ENV_FILE_EXPLICIT=0
APP_LINK="${AZOM_DEPLOY_APP_LINK:-}"
APP_LINK_EXPLICIT=0
PYTHON_BIN="${AZOM_DEPLOY_PYTHON:-}"
BUILD_VENV=1
ALLOW_UNLINKED_APP_DIR=0
ALLOW_MISSING_ENV=0
ALLOW_UNTRACKED=0
ALLOW_DIRTY=0
ALLOW_STALE_MAIL_POLL=0
EXECUTE=0
VERIFY_RELEASE=1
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
    --env-file) [[ $# -ge 2 ]] || die "--env-file kräver ett argument"; SHARED_ENV="$2"; ENV_FILE_EXPLICIT=1; shift 2 ;;
    --app-link) [[ $# -ge 2 ]] || die "--app-link kräver ett argument"; APP_LINK="$2"; APP_LINK_EXPLICIT=1; shift 2 ;;
    --python) [[ $# -ge 2 ]] || die "--python kräver ett argument"; PYTHON_BIN="$2"; shift 2 ;;
    --skip-venv) BUILD_VENV=0; shift ;;
    --allow-unlinked-app-dir) ALLOW_UNLINKED_APP_DIR=1; shift ;;
    --allow-missing-env) ALLOW_MISSING_ENV=1; shift ;;
    --allow-untracked) ALLOW_UNTRACKED=1; shift ;;
    --allow-dirty) ALLOW_DIRTY=1; shift ;;
    --allow-stale-mail-poll) ALLOW_STALE_MAIL_POLL=1; shift ;;
    --skip-release-verify) VERIFY_RELEASE=0; shift ;;
    --execute) EXECUTE=1; shift ;;
    -h|--help) sed -n '2,42p' "$0" | sed 's/^# \?//'; exit 0 ;;
    *) die "Okänt argument: $1 (prova --help)" ;;
  esac
done

SERVICES_DEFAULTED=0
if [[ ${#SERVICES[@]} -eq 0 ]]; then
  SERVICES=("azom-dashboard" "azom-bot")
  SERVICES_DEFAULTED=1
fi
[[ -n "$SOURCE" ]] || die "--source saknas"
[[ -n "$SHA" ]] || die "--sha saknas"
[[ "$SHA" =~ ^[A-Za-z0-9._-]+$ && "$SHA" != "." && "$SHA" != ".." ]] || die "Ogiltigt --sha: ${SHA}"
[[ "$HEALTH_TIMEOUT" =~ ^[0-9]+$ ]] || die "--health-timeout måste vara ett heltal"
[[ "$POLL_INTERVAL" =~ ^[0-9]+$ ]] || die "AZOM_DEPLOY_POLL_INTERVAL måste vara ett heltal"
[[ -d "$SOURCE" ]] || die "Källkatalogen finns inte: ${SOURCE}"
[[ -n "$ROOT" && "$ROOT" != "/" ]] || die "Ogiltig --root"

if [[ -z "$SHARED_ENV" ]]; then
  SHARED_ENV="${ROOT}/shared/.env"
fi
if [[ -z "$APP_LINK" && "$APP_LINK_EXPLICIT" -eq 0 && "$ROOT" == "/opt/azom-releases" ]]; then
  APP_LINK="/opt/azom-agent"
fi

resolve_python_bin() {
  if [[ -n "$PYTHON_BIN" ]]; then
    command -v "$PYTHON_BIN" >/dev/null 2>&1 || [[ -x "$PYTHON_BIN" ]] || die "Angiven --python saknas: ${PYTHON_BIN}"
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
  elif command -v python >/dev/null 2>&1; then
    PYTHON_BIN="python"
  else
    die "Hittar varken python3 eller python för venv och /ready-verifiering."
  fi
}
resolve_python_bin

RELEASES="${ROOT}/releases"
RELEASE_DIR="${RELEASES}/${SHA}"
CURRENT="${ROOT}/current"
PREVIOUS=""
if [[ -L "$CURRENT" ]]; then
  PREVIOUS="$(readlink "$CURRENT")"
fi

_telegram_disabled_in_env() {
  local raw="${AZOM_TELEGRAM_BOT_DISABLED:-}"
  if [[ -z "$raw" && -n "$SHARED_ENV" && -f "$SHARED_ENV" ]]; then
    raw="$(grep -E '^[[:space:]]*AZOM_TELEGRAM_BOT_DISABLED=' "$SHARED_ENV" | tail -n1 | cut -d= -f2- | tr -d '[:space:]"'\''' || true)"
  fi
  case "${raw,,}" in
    1|true|yes|on) return 0 ;;
    *) return 1 ;;
  esac
}
if [[ "$SERVICES_DEFAULTED" == "1" ]] && _telegram_disabled_in_env; then
  SERVICES=("azom-dashboard")
fi

if [[ "$EXECUTE" != "1" ]]; then
  log "DRY-RUN: inga ändringar görs (lägg till --execute för att köra)"
  echo "root=${ROOT}"
  echo "source=${SOURCE}"
  echo "release_dir=${RELEASE_DIR}"
  echo "previous=${PREVIOUS:-none}"
  echo "shared_env=${SHARED_ENV}"
  echo "app_link=${APP_LINK:-none}"
  echo "build_venv=${BUILD_VENV}"
  echo "services=${SERVICES[*]}"
  echo "steps=preflight(app_link,shared_env,git_tracked) -> backup(${BACKUP_SCRIPT}) -> copy(rsync,exclude .env) -> link shared/.env -> prepare .venv -> symlink swap -> restart -> verify active + strict /live,/ready (${HEALTH_TIMEOUT}s) -> auto-revert on failure"
  exit 0
fi

[[ ! -e "$RELEASE_DIR" ]] || die "Releasen finns redan: ${RELEASE_DIR} (välj ny --sha)"
[[ -f "$BACKUP_SCRIPT" ]] || die "Backupskriptet saknas: ${BACKUP_SCRIPT}"

_canon_path() {
  local target="$1"
  if command -v readlink >/dev/null 2>&1 && readlink -f "$target" >/dev/null 2>&1; then
    readlink -f "$target"
    return 0
  fi
  "$PYTHON_BIN" -c "import os, sys; print(os.path.realpath(sys.argv[1]))" "$target"
}

check_app_link_and_env() {
  if [[ -n "$APP_LINK" ]]; then
    if [[ -L "$APP_LINK" ]]; then
      local raw_target canon_link canon_cur
      raw_target="$(readlink "$APP_LINK")"
      if [[ "$raw_target" != "$CURRENT" ]]; then
        canon_link="$(_canon_path "$APP_LINK")"
        canon_cur="$(_canon_path "$CURRENT")"
        if [[ "$canon_link" != "$canon_cur" ]]; then
          if [[ "$ALLOW_UNLINKED_APP_DIR" == "1" ]]; then
            warn "${APP_LINK} pekar på ${raw_target} istället för ${CURRENT} — fortsätter p.g.a. --allow-unlinked-app-dir."
          else
            die "${APP_LINK} pekar på ${raw_target} istället för ${CURRENT} — åtgärda symlänken först (annars kör systemd gammal kod)."
          fi
        fi
      fi
    elif [[ -e "$APP_LINK" ]]; then
      if [[ "$ALLOW_UNLINKED_APP_DIR" == "1" ]]; then
        warn "${APP_LINK} är inte en symlänk mot ${CURRENT} — fortsätter p.g.a. --allow-unlinked-app-dir."
      else
        die "${APP_LINK} är en vanlig katalog/fil och inte en symlänk till ${CURRENT} — systemd-tjänster hade annars kört gammal kod."
      fi
    elif [[ "$ALLOW_UNLINKED_APP_DIR" != "1" ]]; then
      die "${APP_LINK} saknas — skapa symlänken ${APP_LINK} -> ${CURRENT} före deploy."
    fi
  fi

  if [[ "$ALLOW_MISSING_ENV" != "1" && ( -n "$APP_LINK" || "$ENV_FILE_EXPLICIT" -eq 1 ) ]]; then
    [[ -f "$SHARED_ENV" ]] || die "Permanent .env saknas på ${SHARED_ENV} — flytta/skapa den innan deploy."
  fi
}

check_source_tracked() {
  if [[ -e "${SOURCE}/.git" ]]; then
    local source_status untracked dirty
    source_status="$(git -C "$SOURCE" status --porcelain --untracked-files=all -- skills infrastructure bin config)" \
      || die "Kunde inte kontrollera Git-status för källkatalogen."
    untracked="$(printf '%s\n' "$source_status" | grep -E '^\?\?' || true)"
    dirty="$(printf '%s\n' "$source_status" | grep -vE '^\?\?' | grep -v '^$' || true)"
    if [[ -n "$untracked" && "$ALLOW_UNTRACKED" != "1" ]]; then
      die "Källkatalogen innehåller ospårade filer under skills/infrastructure/bin/config — kör git add innan release:"$'\n'"${untracked}"
    fi
    if [[ -n "$dirty" && "$ALLOW_DIRTY" != "1" ]]; then
      die "Källkatalogen har ocommittade ändringar under skills/infrastructure/bin/config — committa eller kör med --allow-dirty:"$'\n'"${dirty}"
    fi
  fi
}

check_app_link_and_env
check_source_tracked

(umask 022; mkdir -p "$ROOT" "$RELEASES" "${ROOT}/shared")
chmod 0750 "${ROOT}/shared" 2>/dev/null || true
if [[ "$(id -u)" -eq 0 ]]; then
  SVC_GROUP="${AZOM_SERVICE_GROUP:-azom}"
  if getent group "$SVC_GROUP" >/dev/null 2>&1; then
    chgrp "$SVC_GROUP" "$ROOT" "$RELEASES" "${ROOT}/shared" 2>/dev/null || true
    [[ -f "$SHARED_ENV" ]] && chmod 0640 "$SHARED_ENV" 2>/dev/null && chgrp "$SVC_GROUP" "$SHARED_ENV" 2>/dev/null || true
  fi
fi
LOCK_DIR="${ROOT}/.deploy.lock"
mkdir "$LOCK_DIR" 2>/dev/null || die "En annan deploy pågår (lås: ${LOCK_DIR}). Ta bort låset först om det är kvar efter en krasch."
BUILDING_RELEASE=0
PARTIAL_RELEASE=""
cleanup() {
  rm -f "${CURRENT}.new" 2>/dev/null || true
  if [[ -n "$PARTIAL_RELEASE" ]]; then
    rm -rf "$PARTIAL_RELEASE"
  fi
  if [[ "$BUILDING_RELEASE" == "1" ]]; then
    rm -rf "$RELEASE_DIR"
  fi
  rmdir "$LOCK_DIR" 2>/dev/null || true
}
trap cleanup EXIT

swap_symlink() {
  local target="$1"
  ln -sfn "$target" "${CURRENT}.new"
  mv -T "${CURRENT}.new" "$CURRENT"
}

prepare_and_verify_venv() {
  local rel_dir="$1"
  local venv_dir="${rel_dir}/.venv"
  local venv_py=""
  local import_check="import ecom_ops"
  log "Bygger och verifierar Python-miljö i ${venv_dir}"
  "$PYTHON_BIN" -m venv "$venv_dir" || die "Kunde inte skapa .venv i ${rel_dir} — nuvarande release orörd."
  if [[ -x "${venv_dir}/bin/python" ]]; then
    venv_py="${venv_dir}/bin/python"
  elif [[ -x "${venv_dir}/Scripts/python.exe" ]]; then
    venv_py="${venv_dir}/Scripts/python.exe"
  elif [[ -x "${venv_dir}/bin/python3" ]]; then
    venv_py="${venv_dir}/bin/python3"
  else
    die "Python-binär saknas i ${venv_dir}."
  fi
  if [[ -f "${rel_dir}/requirements.txt" ]]; then
    "$venv_py" -m pip install --no-input -r "${rel_dir}/requirements.txt" \
      || die "pip install requirements.txt misslyckades i ${rel_dir} — nuvarande release orörd."
  fi
  if [[ -f "${rel_dir}/pyproject.toml" ]]; then
    "$venv_py" -m pip install --no-input --no-deps -e "${rel_dir}" \
      || die "pip install -e misslyckades i ${rel_dir} — nuvarande release orörd."
    import_check="import ecom_ops.bot.handlers, ecom_ops.wp_ops.rollback_service"
  fi
  if [[ -d "${rel_dir}/skills/ecom_ops" || -f "${rel_dir}/pyproject.toml" ]]; then
    PYTHONPATH="${rel_dir}/skills${PYTHONPATH:+:$PYTHONPATH}" "$venv_py" -c \
      "$import_check" >/dev/null \
      || die "Importverifiering (import ecom_ops) misslyckades i ${venv_dir} — nuvarande release orörd."
  else
    "$venv_py" -c "import sys; print(sys.version_info[:2])" >/dev/null \
      || die "Python-verifiering misslyckades i ${venv_dir}."
  fi
}

stop_services() {
  local svc
  for svc in "${SERVICES[@]}"; do
    systemctl stop "$svc" 2>/dev/null || true
  done
}

restart_services() {
  local svc
  for svc in "${SERVICES[@]}"; do
    systemctl restart "$svc" || return 1
  done
}

verify_services_active() {
  local svc
  for svc in "${SERVICES[@]}"; do
    systemctl is-active --quiet "$svc" || return 1
  done
}

REQUIRE_BOT=0
for svc in "${SERVICES[@]}"; do
  if [[ "$svc" == "azom-bot" ]]; then
    REQUIRE_BOT=1
    break
  fi
done

DEPLOY_RESTART_EPOCH=0

verify_ready_json() {
  local body="$1"
  printf '%s' "$body" | "$PYTHON_BIN" -c '
import json, sys
from datetime import UTC, datetime

expected_sha = sys.argv[1]
require_bot = sys.argv[2] == "1"
restart_epoch = int(sys.argv[3])
allow_stale_mail_poll = sys.argv[4] == "1"

try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(1)

if not isinstance(data, dict):
    sys.exit(1)
db_ok = data.get("database_ready") is True
cfg_ok = data.get("configuration_valid") is True
if not db_ok or not cfg_ok:
    sys.exit(1)
if data.get("telegram_disabled") is True:
    require_bot = False
if data.get("ok") is not True:
    rd = data.get("readiness")
    poll_ok = (
        data.get("poll_ready")
        if "poll_ready" in data
        else (isinstance(rd, dict) and rd.get("ok") is True)
    )
    if not (
        allow_stale_mail_poll
        and data.get("releases_aligned") is True
        and db_ok
        and cfg_ok
        and not poll_ok
    ):
        sys.exit(1)
if data.get("release_sha") != expected_sha:
    sys.exit(1)
if data.get("dashboard_release") != expected_sha:
    sys.exit(1)
if data.get("dashboard_alive") is not True:
    sys.exit(1)
if data.get("releases_aligned") is not True:
    sys.exit(1)

def parse_ts(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()

dash_ts = parse_ts(data.get("dashboard_started_at"))
if dash_ts is None or dash_ts < (restart_epoch - 2):
    sys.exit(1)

if require_bot:
    if data.get("telegram_release") != expected_sha:
        sys.exit(1)
    if data.get("telegram_alive") is not True:
        sys.exit(1)
    bot_ts = parse_ts(data.get("telegram_started_at"))
    if bot_ts is None or bot_ts < (restart_epoch - 2):
        sys.exit(1)
' "$SHA" "$REQUIRE_BOT" "$DEPLOY_RESTART_EPOCH" "$ALLOW_STALE_MAIL_POLL"
}

poll_endpoint() {
  local path="$1" waited=0 body="" curl_ok=0
  while true; do
    curl_ok=0
    if [[ "$path" == "/ready" && "$ALLOW_STALE_MAIL_POLL" == "1" ]]; then
      if body="$(curl -sS --max-time 5 "${HEALTH_URL}${path}" 2>/dev/null)"; then
        curl_ok=1
      fi
    elif body="$(curl -fsS --max-time 5 "${HEALTH_URL}${path}" 2>/dev/null)"; then
      curl_ok=1
    fi
    if [[ "$curl_ok" == "1" ]]; then
      if [[ "$path" != "/ready" || "$VERIFY_RELEASE" != "1" ]]; then
        return 0
      fi
      if verify_ready_json "$body"; then
        return 0
      fi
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
    verify_services_active || warn "Tjänst ej aktiv efter återställning till ${PREVIOUS} — åtgärda manuellt!"
    die "Deploy misslyckades (${reason}); återställd till ${PREVIOUS}."
  fi
  stop_services
  rm -f "$CURRENT"
  die "Deploy misslyckades (${reason}); ingen tidigare release fanns — ${CURRENT} borttagen, tjänster stoppade, åtgärda manuellt."
}

log "Backup före deploy"
bash "$BACKUP_SCRIPT" || die "Backup misslyckades — deploy avbruten, inget ändrat."

log "Kopierar ${SOURCE} -> ${RELEASE_DIR} (.env exkluderas)"
PARTIAL_RELEASE="$(mktemp -d "${RELEASE_DIR}.partial.XXXXXX")"
rsync -a --exclude=.env --exclude=.git --exclude=.venv --exclude=__pycache__ \
  --exclude=/.azom-data --exclude=/.azom-data-test --exclude=/logs --exclude=/RELEASE_SHA \
  "${SOURCE}/" "${PARTIAL_RELEASE}/" \
  || die "Kopieringen av releasen misslyckades — inget ändrat."
rm -f "${PARTIAL_RELEASE}/.env"
printf '%s\n' "$SHA" > "${PARTIAL_RELEASE}/RELEASE_SHA"
chmod 644 "${PARTIAL_RELEASE}/RELEASE_SHA"

if [[ -f "$SHARED_ENV" ]]; then
  ln -sfn "$SHARED_ENV" "${PARTIAL_RELEASE}/.env"
fi

[[ ! -e "$RELEASE_DIR" && ! -L "$RELEASE_DIR" ]] || die "Releasen finns redan: ${RELEASE_DIR}"
mv "${PARTIAL_RELEASE}" "$RELEASE_DIR"
PARTIAL_RELEASE=""
BUILDING_RELEASE=1
chmod a+rx "$RELEASE_DIR"
# Existing systemd units require this mount path. Persistent data lives in AZOM_DATA_DIR.
(umask 022; mkdir -p "${RELEASE_DIR}/.azom-data"; chmod 0755 "${RELEASE_DIR}/.azom-data")
if [[ "$BUILD_VENV" == "1" ]]; then
  # Venv scripts and editable package metadata reference the absolute build path.
  (umask 022; prepare_and_verify_venv "$RELEASE_DIR") || die "Python-miljön kunde inte förberedas."
fi
BUILDING_RELEASE=0

log "Byter current -> ${RELEASE_DIR}"
swap_symlink "$RELEASE_DIR" || die "Symlänksbyte misslyckades."

DEPLOY_RESTART_EPOCH="$("$PYTHON_BIN" -c 'import time; print(int(time.time()))')"

log "Startar om: ${SERVICES[*]}"
restart_services || revert "omstart misslyckades"
verify_services_active || revert "tjänst ej aktiv efter omstart"

for endpoint in /live /ready; do
  log "Väntar på ${HEALTH_URL}${endpoint}"
  poll_endpoint "$endpoint" || revert "${endpoint} blev inte friskt inom ${HEALTH_TIMEOUT}s"
done

verify_services_active || revert "tjänst kraschade efter hälsokontroll"

log "Deploy klar: ${RELEASE_DIR} (föregående: ${PREVIOUS:-none})"
