#!/usr/bin/env bash
# =============================================================================
# Azom Ops Agent — fully automatic install for Ubuntu 26.x (and 24.04 LTS)
#
# One-shot: installs OS deps, clones/copies the project, venv, systemd units,
# optional Caddy/Nginx HTTPS reverse proxy, firewall, logrotate, smoke tests,
# and starts services.
#
# Usage (as root on a fresh VPS):
#   curl -fsSL https://raw.githubusercontent.com/idealinvestse/customer-agent-template-azom/main/bin/install-ubuntu26.sh | sudo bash
#
# Or from a cloned repo:
#   sudo bash bin/install-ubuntu26.sh
#   sudo bash bin/install-ubuntu26.sh --domain dashboard.azom.no --proxy caddy --no-docker
#   sudo bash bin/install-ubuntu26.sh --repo https://github.com/idealinvestse/customer-agent-template-azom.git
#   sudo bash bin/install-ubuntu26.sh --mock --no-start   # CI / dry install
#
# Options:
#   --domain <fqdn>             Public dashboard FQDN (e.g. dashboard.azom.no)
#   --proxy <caddy|nginx|none>  Reverse proxy (default: caddy with --domain, else none)
#   --repo <url>                Git repository URL
#   --branch <name>             Git branch (default: main)
#   --app-dir <path>            Install directory (default: /opt/azom-agent)
#   --user <name>               Service user (default: azom)
#   --ssh-port <port>           SSH port for UFW (default: 22)
#   --release-layout            Use /opt/azom-releases/{releases/initial,current,shared/.env} with /opt/azom-agent symlink
#   --mock                      Install in mock mode (AZOM_USE_MOCK=1)
#   --no-docker                 Skip Docker Engine installation
#   --no-ufw                    Skip UFW configuration
#   --no-start                  Do not enable/start systemd services
#   --no-smoke                  Skip smoke tests
#
# Environment overrides:
#   AZOM_USER, AZOM_APP_DIR, AZOM_REPO_URL, AZOM_REPO_BRANCH, AZOM_SSH_PORT
#   AZOM_USE_MOCK, AZOM_DOMAIN, AZOM_PROXY, DASHBOARD_PASSWORD,
#   DASHBOARD_OSCAR_PASSWORD, DASHBOARD_SECRET_KEY, TELEGRAM_BOT_TOKEN,
#   SKIP_DOCKER=1, SKIP_UFW=1
# =============================================================================
set -euo pipefail

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------
APP_USER="${AZOM_USER:-azom}"
APP_DIR="${AZOM_APP_DIR:-/opt/azom-agent}"
DATA_DIR="${AZOM_DATA_DIR:-/var/lib/azom}"
LOG_DIR="${AZOM_LOG_DIR:-/var/log/azom}"
REPO_URL="${AZOM_REPO_URL:-https://github.com/idealinvestse/customer-agent-template-azom.git}"
REPO_BRANCH="${AZOM_REPO_BRANCH:-main}"
SSH_PORT="${AZOM_SSH_PORT:-22}"
USE_MOCK="${AZOM_USE_MOCK:-0}"
DOMAIN="${AZOM_DOMAIN:-}"
PROXY_MODE="${AZOM_PROXY:-}"
SKIP_DOCKER="${SKIP_DOCKER:-0}"
SKIP_UFW="${SKIP_UFW:-0}"
START_SERVICES=1
RUN_SMOKE=1
INSTALL_DOCKER=1
RELEASE_LAYOUT=0

log()  { echo -e "\n\033[1;32m==>\033[0m $*"; }
warn() { echo -e "\033[1;33mWARN:\033[0m $*" >&2; }
die()  { echo -e "\033[1;31mERROR:\033[0m $*" >&2; exit 1; }
ok()   { echo -e "\033[1;32mOK\033[0m  $*"; }

usage() {
  sed -n '2,42p' "$0" | sed 's/^# \?//'
  exit 0
}

# ---------------------------------------------------------------------------
# Args
# ---------------------------------------------------------------------------
while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) [[ $# -ge 2 ]] || die "--domain requires a value"; DOMAIN="${2:-}"; shift 2 ;;
    --proxy) [[ $# -ge 2 ]] || die "--proxy requires a value"; PROXY_MODE="${2:-}"; shift 2 ;;
    --repo) [[ $# -ge 2 ]] || die "--repo requires a value"; REPO_URL="${2:-}"; shift 2 ;;
    --branch) [[ $# -ge 2 ]] || die "--branch requires a value"; REPO_BRANCH="${2:-}"; shift 2 ;;
    --app-dir) [[ $# -ge 2 ]] || die "--app-dir requires a value"; APP_DIR="${2:-}"; shift 2 ;;
    --user) [[ $# -ge 2 ]] || die "--user requires a value"; APP_USER="${2:-}"; shift 2 ;;
    --ssh-port) [[ $# -ge 2 ]] || die "--ssh-port requires a value"; SSH_PORT="${2:-}"; shift 2 ;;
    --release-layout) RELEASE_LAYOUT=1; shift ;;
    --mock) USE_MOCK=1; shift ;;
    --no-docker) INSTALL_DOCKER=0; SKIP_DOCKER=1; shift ;;
    --no-ufw) SKIP_UFW=1; shift ;;
    --no-start) START_SERVICES=0; shift ;;
    --no-smoke) RUN_SMOKE=0; shift ;;
    -h|--help) usage ;;
    *) die "Unknown arg: $1 (try --help)" ;;
  esac
done

# Normalize and validate domain + proxy mode
DOMAIN="${DOMAIN#https://}"
DOMAIN="${DOMAIN#http://}"
DOMAIN="${DOMAIN%%/*}"
DOMAIN="$(printf '%s' "$DOMAIN" | tr '[:upper:]' '[:lower:]')"

if [[ -n "$DOMAIN" ]]; then
  if ! [[ "$DOMAIN" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$ ]]; then
    die "Invalid --domain FQDN: ${DOMAIN}"
  fi
fi

if [[ -z "$PROXY_MODE" ]]; then
  if [[ -n "$DOMAIN" ]]; then
    PROXY_MODE="caddy"
  else
    PROXY_MODE="none"
  fi
fi

case "$PROXY_MODE" in
  caddy|nginx|none) ;;
  *) die "Invalid --proxy mode '${PROXY_MODE}' (expected caddy, nginx, or none)" ;;
esac

if [[ "$PROXY_MODE" != "none" && -z "$DOMAIN" ]]; then
  die "--proxy ${PROXY_MODE} requires --domain <fqdn>"
fi

# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
[[ "$(id -u)" -eq 0 ]] || die "Run as root: sudo bash $0"

if [[ ! -f /etc/os-release ]]; then
  die "/etc/os-release missing — not a supported Linux distro"
fi
# shellcheck disable=SC1091
. /etc/os-release
OS_ID="${ID:-unknown}"
OS_VERSION="${VERSION_ID:-unknown}"
OS_CODENAME="${VERSION_CODENAME:-unknown}"

case "$OS_ID" in
  ubuntu)
    case "$OS_VERSION" in
      26.*|26) ok "Ubuntu $OS_VERSION ($OS_CODENAME) — primary target" ;;
      24.04|24.*) warn "Ubuntu $OS_VERSION detected — supported (same install path as 26)" ;;
      22.04) warn "Ubuntu 22.04 works but is not the primary target" ;;
      *) warn "Ubuntu $OS_VERSION is untested; continuing" ;;
    esac
    ;;
  *)
    warn "Distro is $OS_ID $OS_VERSION (expected Ubuntu 26/24). Continuing carefully."
    ;;
esac

export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a

# Resolve script / source root (when run from a checkout)
SCRIPT_PATH="${BASH_SOURCE[0]:-$0}"
if [[ -f "$SCRIPT_PATH" ]]; then
  SCRIPT_ROOT="$(cd "$(dirname "$SCRIPT_PATH")/.." && pwd)"
else
  SCRIPT_ROOT=""
fi

# ---------------------------------------------------------------------------
# 1) System packages
# ---------------------------------------------------------------------------
log "Updating apt and installing base packages"
apt-get update -qq
apt-get install -y -qq \
  ca-certificates curl gnupg lsb-release git rsync \
  python3 python3-pip python3-venv python3-dev python3-full \
  build-essential openssh-client \
  ufw fail2ban unattended-upgrades \
  jq logrotate openssl acl \
  sqlite3 libffi-dev libssl-dev

if apt-cache show dnsutils >/dev/null 2>&1; then
  apt-get install -y -qq dnsutils || true
elif apt-cache show bind9-dnsutils >/dev/null 2>&1; then
  apt-get install -y -qq bind9-dnsutils || true
fi

# Ensure python3 is available
command -v python3 >/dev/null || die "python3 not installed"
PY_VER="$(python3 -c 'import sys; print("%d.%d"%sys.version_info[:2])')"
ok "Python $PY_VER"

# ---------------------------------------------------------------------------
# 2) Docker (optional)
# ---------------------------------------------------------------------------
if [[ "$INSTALL_DOCKER" == "1" && "$SKIP_DOCKER" != "1" ]]; then
  log "Installing Docker Engine"
  if ! command -v docker >/dev/null 2>&1; then
    install -m 0755 -d /etc/apt/keyrings
    if [[ ! -f /etc/apt/keyrings/docker.gpg ]]; then
      curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
        | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
      chmod a+r /etc/apt/keyrings/docker.gpg
    fi
    ARCH="$(dpkg --print-architecture)"
    DOCKER_CODENAME="$OS_CODENAME"
    if [[ -z "$DOCKER_CODENAME" || "$DOCKER_CODENAME" == "unknown" ]]; then
      DOCKER_CODENAME="noble"
    elif ! curl -fsIL "https://download.docker.com/linux/ubuntu/dists/${DOCKER_CODENAME}/Release" >/dev/null 2>&1; then
      warn "Docker repo has no Release for codename=${DOCKER_CODENAME}; falling back to noble"
      DOCKER_CODENAME="noble"
    fi
    echo "deb [arch=${ARCH} signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu ${DOCKER_CODENAME} stable" \
      > /etc/apt/sources.list.d/docker.list
    apt-get update -qq || {
      warn "Docker apt repo failed for codename=${DOCKER_CODENAME}; retrying with noble"
      echo "deb [arch=${ARCH} signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu noble stable" \
        > /etc/apt/sources.list.d/docker.list
      apt-get update -qq || true
    }
    apt-get install -y -qq docker-ce docker-ce-cli containerd.io \
      docker-buildx-plugin docker-compose-plugin || {
      warn "Docker install failed — continuing without Docker (venv path still works)"
      INSTALL_DOCKER=0
    }
  fi
  if command -v docker >/dev/null 2>&1; then
    systemctl enable --now docker
    ok "Docker $(docker --version 2>/dev/null | head -1)"
  fi
else
  log "Skipping Docker install"
fi

# ---------------------------------------------------------------------------
# 3) App user + directories
# ---------------------------------------------------------------------------
log "Creating user ${APP_USER} and directories"
if ! id -u "$APP_USER" >/dev/null 2>&1; then
  useradd --system --create-home --shell /bin/bash \
    --home-dir "/home/${APP_USER}" "$APP_USER"
fi
if command -v docker >/dev/null 2>&1; then
  usermod -aG docker "$APP_USER" || true
fi

if [[ "$RELEASE_LAYOUT" == "1" ]]; then
  RELEASES_ROOT="${AZOM_DEPLOY_ROOT:-/opt/azom-releases}"
  CODE_DIR="${RELEASES_ROOT}/releases/initial"
  SHARED_DIR="${RELEASES_ROOT}/shared"
  if [[ -L "${RELEASES_ROOT}/current" && "$(readlink -f "${RELEASES_ROOT}/current")" != "$CODE_DIR" ]]; then
    die "An active release already exists. Use bin/deploy.sh to update it."
  fi
  mkdir -p "${RELEASES_ROOT}/releases" "$SHARED_DIR" "$CODE_DIR" "$DATA_DIR" "$LOG_DIR" \
    "${DATA_DIR}/oauth" "${DATA_DIR}/model_oauth" "${CODE_DIR}/logs" "${CODE_DIR}/.azom-data"
  ln -sfn "$CODE_DIR" "${RELEASES_ROOT}/current"
  if [[ -e "$APP_DIR" && ! -L "$APP_DIR" ]]; then
    warn "${APP_DIR} exists as a regular path; preserving existing .env into ${SHARED_DIR}/.env before symlinking ${APP_DIR}"
    if [[ -f "${APP_DIR}/.env" && ! -f "${SHARED_DIR}/.env" ]]; then
      cp "${APP_DIR}/.env" "${SHARED_DIR}/.env"
    fi
    PREVIOUS_APP_DIR="${APP_DIR}.pre-release-$(date -u +%Y%m%dT%H%M%SZ)-$$"
    mv -T -- "$APP_DIR" "$PREVIOUS_APP_DIR"
    warn "Previous installation preserved at ${PREVIOUS_APP_DIR}"
  fi
  ln -sfn "${RELEASES_ROOT}/current" "$APP_DIR"
  chown -R "${APP_USER}:${APP_USER}" "$RELEASES_ROOT" "$DATA_DIR" "$LOG_DIR"
  chmod 750 "$SHARED_DIR" "$DATA_DIR" "$LOG_DIR"
  APP_WRITE_DIR="$CODE_DIR"
else
  mkdir -p "$APP_DIR" "$DATA_DIR" "$LOG_DIR" \
    "${DATA_DIR}/oauth" "${DATA_DIR}/model_oauth" "${APP_DIR}/logs" "${APP_DIR}/.azom-data"
  chown -R "${APP_USER}:${APP_USER}" "$APP_DIR" "$DATA_DIR" "$LOG_DIR"
  chmod 750 "$DATA_DIR" "$LOG_DIR"
  APP_WRITE_DIR="$APP_DIR"
fi

# ---------------------------------------------------------------------------
# 4) Project code
# ---------------------------------------------------------------------------
log "Installing project into ${APP_DIR}"

deploy_from_checkout() {
  local src="$1"
  log "Syncing from local checkout: $src"
  rsync -a --delete \
    --exclude .git \
    --exclude .venv \
    --exclude .azom-data \
    --exclude .azom-data-test \
    --exclude '__pycache__' \
    --exclude '*.pyc' \
    --exclude .env \
    --exclude logs \
    "${src}/" "${APP_WRITE_DIR}/"
}

if [[ -n "$SCRIPT_ROOT" && -f "${SCRIPT_ROOT}/pyproject.toml" ]]; then
  deploy_from_checkout "$SCRIPT_ROOT"
elif [[ -f "${APP_WRITE_DIR}/pyproject.toml" && -d "${APP_WRITE_DIR}/.git" ]]; then
  log "Updating existing git checkout"
  sudo -u "$APP_USER" git -C "$APP_WRITE_DIR" fetch --all --prune
  sudo -u "$APP_USER" git -C "$APP_WRITE_DIR" checkout "$REPO_BRANCH"
  sudo -u "$APP_USER" git -C "$APP_WRITE_DIR" pull --ff-only origin "$REPO_BRANCH" || true
elif [[ -n "$REPO_URL" ]]; then
  if [[ -d "${APP_WRITE_DIR}/.git" ]]; then
    log "Pulling ${REPO_URL} (${REPO_BRANCH})"
    sudo -u "$APP_USER" git -C "$APP_WRITE_DIR" remote set-url origin "$REPO_URL" || true
    sudo -u "$APP_USER" git -C "$APP_WRITE_DIR" fetch origin
    sudo -u "$APP_USER" git -C "$APP_WRITE_DIR" checkout "$REPO_BRANCH"
    sudo -u "$APP_USER" git -C "$APP_WRITE_DIR" pull --ff-only origin "$REPO_BRANCH" || true
  else
    # Empty or non-git dir — re-clone cleanly
    if [[ -n "$(ls -A "$APP_WRITE_DIR" 2>/dev/null || true)" ]]; then
      # Keep existing .env if present
      if [[ -f "${APP_WRITE_DIR}/.env" ]]; then
        cp "${APP_WRITE_DIR}/.env" /tmp/azom-env.backup
      fi
      find "$APP_WRITE_DIR" -mindepth 1 -maxdepth 1 ! -name '.env' -exec rm -rf {} +
    fi
    log "Cloning ${REPO_URL} @ ${REPO_BRANCH}"
    sudo -u "$APP_USER" git clone --branch "$REPO_BRANCH" --depth 1 "$REPO_URL" "$APP_WRITE_DIR"

    # --- Supply-chain: verify commit signature or pin (P6.4) ---
    PINNED_SHA="${AZOM_REPO_COMMIT_SHA:-}"
    if [[ -n "$PINNED_SHA" ]]; then
      log "Verifying commit pin: ${PINNED_SHA}"
      ACTUAL_SHA="$(cd "$APP_WRITE_DIR" && git rev-parse HEAD)"
      if [[ "${ACTUAL_SHA}" != "${PINNED_SHA}"* ]]; then
        die "Commit SHA mismatch: expected ${PINNED_SHA}, got ${ACTUAL_SHA}"
      fi
      ok "Commit pin verified"
    fi
    if [[ "${AZOM_REPO_VERIFY_GPG:-0}" == "1" ]]; then
      log "Verifying GPG signature on HEAD"
      if ! (cd "$APP_WRITE_DIR" && git log -1 --pretty='%GP' | grep -q .); then
        warn "HEAD commit has no GPG signature — continuing (set AZOM_REPO_VERIFY_GPG_STRICT=1 to fail)"
      fi
      if [[ "${AZOM_REPO_VERIFY_GPG_STRICT:-0}" == "1" ]]; then
        (cd "$APP_WRITE_DIR" && git verify-commit HEAD) || die "GPG signature verification failed"
        ok "GPG signature verified"
      fi
    fi

    if [[ -f /tmp/azom-env.backup ]]; then
      mv /tmp/azom-env.backup "${APP_WRITE_DIR}/.env"
      chown "${APP_USER}:${APP_USER}" "${APP_WRITE_DIR}/.env"
    fi
  fi
else
  die "No source: set AZOM_REPO_URL or run from a project checkout"
fi

[[ -f "${APP_WRITE_DIR}/pyproject.toml" ]] || die "pyproject.toml missing in ${APP_WRITE_DIR}"
# Both services must report the same release identity, including on fresh installs.
release_identity="install-$(date -u +%Y%m%dT%H%M%SZ)-$$"
release_marker="$(mktemp "${APP_WRITE_DIR}/.release-sha.XXXXXX")"
printf '%s\n' "$release_identity" > "$release_marker"
chmod 644 "$release_marker"
mv -Tf -- "$release_marker" "${APP_WRITE_DIR}/RELEASE_SHA"
chown -R "${APP_USER}:${APP_USER}" "$APP_WRITE_DIR"
chmod +x "${APP_WRITE_DIR}/bin/"*.sh 2>/dev/null || true

# ---------------------------------------------------------------------------
# 5) Python venv + package
# ---------------------------------------------------------------------------
log "Creating venv and installing Python package"
sudo -u "$APP_USER" bash <<EOF
set -euo pipefail
cd "$APP_WRITE_DIR"
python3 -m venv .venv
.venv/bin/pip install -U pip wheel setuptools
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e .
.venv/bin/python -c "import ecom_ops; print('ecom_ops', ecom_ops.__version__)"
EOF
ok "Package installed in ${APP_DIR}/.venv"

# ---------------------------------------------------------------------------
# 6) .env configuration
# ---------------------------------------------------------------------------
log "Configuring environment (.env)"
ENV_FILE="${APP_DIR}/.env"
EXAMPLE="${APP_DIR}/.env.example"
if [[ "$RELEASE_LAYOUT" == "1" ]]; then
  ENV_FILE="${SHARED_DIR}/.env"
fi

gen_password() {
  openssl rand -base64 24 | tr -d '/+=' | head -c 24
}

gen_secret_key() {
  openssl rand -hex 32
}

if [[ ! -f "$ENV_FILE" ]]; then
  if [[ -f "$EXAMPLE" ]]; then
    cp "$EXAMPLE" "$ENV_FILE"
  else
    touch "$ENV_FILE"
  fi
fi

# Safe key=value write (uses ENVIRON to avoid awk/sed escape issues with secrets)
set_env() {
  local key="$1" val="$2" force="${3:-0}"
  local tmp
  tmp="$(mktemp)"
  if grep -qE "^${key}=" "$ENV_FILE" 2>/dev/null; then
    local cur
    cur="$(grep -E "^${key}=" "$ENV_FILE" | head -1 | cut -d= -f2-)"
    if [[ "$force" == "1" || -z "$cur" || "$key" == AZOM_* || "$key" == DASHBOARD_HOST || "$key" == DASHBOARD_PORT ]]; then
      AZOM_ENV_KEY="$key" AZOM_ENV_VAL="$val" awk '
        BEGIN { k = ENVIRON["AZOM_ENV_KEY"]; v = ENVIRON["AZOM_ENV_VAL"] }
        {
          idx = index($0, "=")
          if (idx > 0 && substr($0, 1, idx - 1) == k) {
            print k "=" v
            next
          }
          print $0
        }
      ' "$ENV_FILE" > "$tmp" && mv "$tmp" "$ENV_FILE"
    else
      rm -f "$tmp"
    fi
  else
    printf '%s=%s\n' "$key" "$val" >> "$ENV_FILE"
    rm -f "$tmp"
  fi
}

set_env AZOM_USE_MOCK "$USE_MOCK"
set_env AZOM_CONFIG_DIR "${APP_DIR}/config"
set_env AZOM_DATA_DIR "$DATA_DIR"
set_env DASHBOARD_HOST "127.0.0.1"
set_env DASHBOARD_PORT "8080"
set_env DASHBOARD_USER "jonatan"

if [[ -n "$DOMAIN" ]]; then
  set_env AZOM_DASHBOARD_PUBLIC_URL "https://${DOMAIN}" 1
  set_env TRUSTED_PROXY_COUNT "1" 1
  set_env MAIL_OAUTH_REDIRECT_URI "https://${DOMAIN}/oauth/gmail/callback" 0
  set_env GOOGLE_OAUTH_REDIRECT_URI "https://${DOMAIN}/oauth/google/callback" 0
fi

# Auto-generate dashboard passwords and session secret if empty (written once)
ensure_secret() {
  local key="$1" kind="${2:-password}"
  local cur
  cur="$(grep -E "^${key}=" "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2- || true)"
  if [[ -z "$cur" ]]; then
    local external="${!key:-}"
    if [[ -n "$external" ]]; then
      set_env "$key" "$external" 1
      echo "$external"
    else
      local gen
      if [[ "$kind" == "hex" ]]; then
        gen="$(gen_secret_key)"
      else
        gen="$(gen_password)"
      fi
      set_env "$key" "$gen" 1
      echo "$gen"
    fi
  else
    echo "$cur"
  fi
}

DASH_PW="$(ensure_secret DASHBOARD_PASSWORD password)"
OSCAR_PW="$(ensure_secret DASHBOARD_OSCAR_PASSWORD password)"
ensure_secret DASHBOARD_SECRET_KEY hex >/dev/null

# Optional secrets/settings from installer environment (overwrite when provided)
for KEY in TELEGRAM_BOT_TOKEN TELEGRAM_ALLOWED_CHAT_IDS TELEGRAM_ACTOR_MAP \
           WOO_CONSUMER_KEY WOO_CONSUMER_SECRET WOO_WEBHOOK_SECRET \
           OPENROUTER_API_KEY MAIL_PASSWORD SMTP_PASSWORD \
           MAIL_USERNAME MAIL_FROM WOO_BASE_URL \
           MESSENGER_PAGE_ACCESS_TOKEN MESSENGER_APP_SECRET MESSENGER_VERIFY_TOKEN \
           MESSENGER_ALLOWED_PSIDS MESSENGER_ACTOR_MAP \
           METRICS_SCRAPE_TOKEN TRUSTED_PROXY_COUNT \
           MAIL_OAUTH_REDIRECT_URI GOOGLE_OAUTH_REDIRECT_URI \
           AZOM_DASHBOARD_PUBLIC_URL AZOM_TELEGRAM_BOT_DISABLED; do
  if [[ -n "${!KEY:-}" ]]; then
    set_env "$KEY" "${!KEY}" 1
  fi
done

chown "${APP_USER}:${APP_USER}" "$ENV_FILE"
chmod 600 "$ENV_FILE"
if [[ "$RELEASE_LAYOUT" == "1" ]]; then
  ln -sfn "$ENV_FILE" "${APP_WRITE_DIR}/.env"
fi
ok ".env ready at ${ENV_FILE}"

# Save generated credentials and non-secret URLs for operator (root only)
PUBLIC_BASE_URL="http://127.0.0.1:8080"
if [[ -n "$DOMAIN" ]]; then
  PUBLIC_BASE_URL="https://${DOMAIN}"
fi

CREDS_FILE="/root/azom-install-credentials.txt"
{
  echo "# Generated by install-ubuntu26.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "# Restrict: chmod 600 $CREDS_FILE"
  echo "APP_DIR=${APP_DIR}"
  echo "DASHBOARD_URL=${PUBLIC_BASE_URL}"
  echo "LOCAL_DASHBOARD_URL=http://127.0.0.1:8080"
  echo "MESSENGER_WEBHOOK_URL=${PUBLIC_BASE_URL}/webhooks/messenger"
  echo "WOO_WEBHOOK_URL=${PUBLIC_BASE_URL}/webhooks/woo"
  echo "GMAIL_OAUTH_CALLBACK_URL=${PUBLIC_BASE_URL}/oauth/gmail/callback"
  echo "GOOGLE_OAUTH_CALLBACK_URL=${PUBLIC_BASE_URL}/oauth/google/callback"
  echo "OPENAI_SIWC_CALLBACK_URL=${PUBLIC_BASE_URL}/oauth/openai/callback"
  echo "DASHBOARD_USER=jonatan"
  echo "DASHBOARD_PASSWORD=${DASH_PW}"
  echo "DASHBOARD_OSCAR_USER=oscar"
  echo "DASHBOARD_OSCAR_PASSWORD=${OSCAR_PW}"
  echo "AZOM_USE_MOCK=${USE_MOCK}"
} > "$CREDS_FILE"
chmod 600 "$CREDS_FILE"
ok "Credentials written to ${CREDS_FILE}"

# ---------------------------------------------------------------------------
# 7) systemd units
# ---------------------------------------------------------------------------
log "Installing systemd units"
UNIT_SRC="${APP_DIR}/infrastructure/systemd"
if [[ ! -d "$UNIT_SRC" ]]; then
  die "Missing ${UNIT_SRC}"
fi

for unit in azom-dashboard.service azom-bot.service \
            azom-daily-brief.service azom-daily-brief.timer \
            azom-cases-poll.service azom-cases-poll.timer \
            azom-backup.service azom-backup.timer \
            azom-retention-purge.service azom-retention-purge.timer \
            azom-shop-intel.service azom-shop-intel.timer; do
  [[ -f "${UNIT_SRC}/${unit}" ]] || die "Missing unit ${unit}"
  cp "${UNIT_SRC}/${unit}" /etc/systemd/system/
done

# Rewrite paths / user for non-defaults and apply --mock flag to unit defaults
for f in /etc/systemd/system/azom-*.service /etc/systemd/system/azom-*.timer; do
  [[ -f "$f" ]] || continue
  sed -i "s|/opt/azom-agent|${APP_DIR}|g" "$f"
  sed -i "s|/var/lib/azom|${DATA_DIR}|g" "$f"
  sed -i "s|/var/log/azom|${LOG_DIR}|g" "$f"
  sed -i "s|User=azom|User=${APP_USER}|g" "$f"
  sed -i "s|Group=azom|Group=${APP_USER}|g" "$f"
  sed -i "s|Environment=AZOM_USE_MOCK=0|Environment=AZOM_USE_MOCK=${USE_MOCK}|g" "$f"
done

# Ensure bin scripts executable in units
chmod +x "${APP_DIR}/bin/"*.sh

systemctl daemon-reload
ok "systemd units installed"

# ---------------------------------------------------------------------------
# 7b) Reverse proxy (optional: caddy | nginx | none)
# ---------------------------------------------------------------------------
install_caddy() {
  if command -v caddy >/dev/null 2>&1; then
    return 0
  fi
  if apt-cache show caddy >/dev/null 2>&1; then
    apt-get install -y -qq caddy && return 0
  fi
  log "Installing Caddy from official stable apt repository"
  apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https curl gnupg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
    | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
    > /etc/apt/sources.list.d/caddy-stable.list
  chmod a+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -qq
  apt-get install -y -qq caddy
}

if [[ "$PROXY_MODE" == "caddy" ]]; then
  log "Configuring Caddy HTTPS reverse proxy for ${DOMAIN}"
  install_caddy
  mkdir -p /etc/caddy
  CADDY_TMPL="${APP_DIR}/infrastructure/caddy/Caddyfile"
  [[ -f "$CADDY_TMPL" ]] || die "Missing ${CADDY_TMPL}"
  sed "s|dashboard\.azom\.no|${DOMAIN}|g" "$CADDY_TMPL" > /etc/caddy/Caddyfile
  chmod 644 /etc/caddy/Caddyfile
  caddy validate --config /etc/caddy/Caddyfile
  ok "Caddyfile validated for ${DOMAIN}"
elif [[ "$PROXY_MODE" == "nginx" ]]; then
  log "Configuring Nginx reverse proxy for ${DOMAIN}"
  apt-get install -y -qq nginx
  NGINX_TMPL="${APP_DIR}/infrastructure/nginx/dashboard.azom.no.conf"
  [[ -f "$NGINX_TMPL" ]] || die "Missing ${NGINX_TMPL}"
  sed "s|dashboard\.azom\.no|${DOMAIN}|g" "$NGINX_TMPL" > "/etc/nginx/sites-available/${DOMAIN}.conf"
  ln -sf "/etc/nginx/sites-available/${DOMAIN}.conf" "/etc/nginx/sites-enabled/${DOMAIN}.conf"
  rm -f /etc/nginx/sites-enabled/default
  if [[ -f "/etc/letsencrypt/live/${DOMAIN}/fullchain.pem" ]]; then
    nginx -t
    ok "Nginx config validated for ${DOMAIN}"
  else
    warn "TLS cert not found at /etc/letsencrypt/live/${DOMAIN}/fullchain.pem — issue via certbot before starting nginx"
  fi
else
  log "Skipping reverse proxy (--proxy none)"
fi

# ---------------------------------------------------------------------------
# 8) Firewall
# ---------------------------------------------------------------------------
if [[ "$SKIP_UFW" != "1" ]]; then
  log "Configuring UFW"
  ufw --force reset >/dev/null 2>&1 || true
  ufw default deny incoming
  ufw default allow outgoing
  ufw allow "${SSH_PORT}/tcp" comment 'SSH'
  if [[ "$PROXY_MODE" != "none" || -n "$DOMAIN" ]]; then
    ufw allow 80/tcp comment 'HTTP (ACME / HTTPS redirect)'
    ufw allow 443/tcp comment 'HTTPS'
  fi
  # Never open 8080 publicly — reverse proxy or SSH tunnel only
  ufw --force enable
  if [[ "$PROXY_MODE" != "none" || -n "$DOMAIN" ]]; then
    ok "UFW enabled (SSH :${SSH_PORT}, 80/tcp, 443/tcp; 8080 closed)"
  else
    ok "UFW enabled (SSH :${SSH_PORT} only; 8080 closed)"
  fi
else
  log "Skipping UFW"
fi

# ---------------------------------------------------------------------------
# 9) Hardening extras
# ---------------------------------------------------------------------------
log "fail2ban + unattended-upgrades + logrotate"
systemctl enable --now fail2ban 2>/dev/null || warn "fail2ban not started"
dpkg-reconfigure -f noninteractive unattended-upgrades 2>/dev/null || true

cat > /etc/logrotate.d/azom <<EOF
${LOG_DIR}/*.log {
  weekly
  rotate 8
  compress
  missingok
  notifempty
  copytruncate
  su ${APP_USER} ${APP_USER}
}
EOF

# ---------------------------------------------------------------------------
# 10) Smoke tests
# ---------------------------------------------------------------------------
if [[ "$RUN_SMOKE" == "1" ]]; then
  log "Running smoke tests"
  sudo -u "$APP_USER" bash <<EOF
set -euo pipefail
export PYTHONPATH="${APP_DIR}/skills"
export AZOM_CONFIG_DIR="${APP_DIR}/config"
export AZOM_DATA_DIR="${DATA_DIR}"
export AZOM_USE_MOCK=1
cd "${APP_DIR}"
.venv/bin/python -m ecom_ops --mock order-status --order-id 1001 --status completed >/dev/null
.venv/bin/python -m ecom_ops --mock support --message "Order 1001 status?" >/dev/null
.venv/bin/python -m ecom_ops --mock ssh --command uptime >/dev/null
.venv/bin/python -m ecom_ops --mock mail fetch >/dev/null
.venv/bin/python -m ecom_ops --help >/dev/null
EOF
  ok "Smoke tests passed"
fi

# ---------------------------------------------------------------------------
# 11) Start services
# ---------------------------------------------------------------------------
if [[ "$START_SERVICES" == "1" ]]; then
  log "Enabling and starting services"
  systemctl enable azom-dashboard.service
  systemctl enable azom-daily-brief.timer
  systemctl enable azom-cases-poll.timer
  systemctl enable azom-backup.timer
  systemctl enable azom-retention-purge.timer
  systemctl enable azom-shop-intel.timer
  systemctl restart azom-dashboard.service
  systemctl restart azom-daily-brief.timer
  systemctl restart azom-cases-poll.timer
  systemctl restart azom-backup.timer
  systemctl restart azom-retention-purge.timer
  systemctl restart azom-shop-intel.timer

  if [[ "$PROXY_MODE" == "caddy" ]]; then
    systemctl enable caddy.service
    systemctl restart caddy.service
    ok "Caddy started for https://${DOMAIN}"
  elif [[ "$PROXY_MODE" == "nginx" ]]; then
    if [[ -f "/etc/letsencrypt/live/${DOMAIN}/fullchain.pem" ]]; then
      systemctl enable nginx.service
      systemctl restart nginx.service
      ok "Nginx started for https://${DOMAIN}"
    else
      warn "Nginx not started — missing TLS certificate for ${DOMAIN}"
    fi
  fi

  # Bot only if token present and not explicitly disabled
  BOT_TOKEN="$(grep -E '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)"
  BOT_DISABLED_VAL="$(grep -E '^AZOM_TELEGRAM_BOT_DISABLED=' "$ENV_FILE" | tail -n1 | cut -d= -f2- || true)"
  _set_env_kv() {
    local k="$1" v="$2"
    if grep -qE "^${k}=" "$ENV_FILE"; then
      sed -i "s|^${k}=.*|${k}=${v}|" "$ENV_FILE"
    else
      printf '%s=%s\n' "$k" "$v" >> "$ENV_FILE"
    fi
  }
  if [[ -n "$BOT_TOKEN" && ! "${BOT_DISABLED_VAL,,}" =~ ^(1|true|yes|on)$ ]]; then
    _set_env_kv AZOM_TELEGRAM_BOT_DISABLED 0
    systemctl enable azom-bot.service
    systemctl restart azom-bot.service
    ok "azom-bot started"
  else
    _set_env_kv AZOM_TELEGRAM_BOT_DISABLED 1
    systemctl disable azom-bot.service 2>/dev/null || true
    warn "TELEGRAM_BOT_TOKEN saknas eller AZOM_TELEGRAM_BOT_DISABLED=1 — azom-bot ej startad (valfri Telegram-profil)"
  fi

  sleep 2
  if systemctl is-active --quiet azom-dashboard.service; then
    ok "azom-dashboard is active"
  else
    warn "azom-dashboard not active — check: journalctl -u azom-dashboard -n 50"
  fi

  # Health probe
  if curl -sf "http://127.0.0.1:8080/health" >/dev/null 2>&1; then
    ok "Dashboard health endpoint OK"
  else
    warn "Dashboard /health not responding yet (may still be starting)"
  fi
else
  log "Skipping service start (--no-start)"
fi

# ---------------------------------------------------------------------------
# 12) Post-install systemcheck & healthcheck (if present)
# ---------------------------------------------------------------------------
if [[ -x "${APP_DIR}/bin/systemcheck.sh" ]]; then
  log "Running post-install systemcheck"
  SYS_ARGS=()
  if [[ -n "$DOMAIN" ]]; then
    SYS_ARGS+=(--domain "$DOMAIN")
  fi
  if ! "${APP_DIR}/bin/systemcheck.sh" "${SYS_ARGS[@]}"; then
    if [[ "$START_SERVICES" == "0" ]]; then
      warn "systemcheck reported findings (non-fatal under --no-start)"
    else
      warn "systemcheck reported pending items (e.g. unfilled live secrets in ${ENV_FILE})"
    fi
  fi
fi

if [[ -x "${APP_DIR}/bin/healthcheck.sh" ]]; then
  log "Running post-install healthcheck"
  HEALTH_ARGS=()
  if [[ "$START_SERVICES" == "0" ]]; then
    HEALTH_ARGS+=(--no-http)
  elif [[ -n "$DOMAIN" && "$PROXY_MODE" != "none" ]]; then
    HEALTH_ARGS+=(--check-public)
  fi
  if ! "${APP_DIR}/bin/healthcheck.sh" "${HEALTH_ARGS[@]}"; then
    if [[ "$START_SERVICES" == "0" ]]; then
      warn "healthcheck reported findings (non-fatal under --no-start)"
    else
      warn "healthcheck reported warnings (check services or DNS/TLS propagation)"
    fi
  fi
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
DISPLAY_HOST="${DOMAIN:-<host>}"
echo ""
echo "============================================================================="
echo "  Azom Ops Agent install complete"
echo "============================================================================="
echo "  OS:           ${OS_ID} ${OS_VERSION}"
echo "  App dir:      ${APP_DIR}"
echo "  Data dir:     ${DATA_DIR}"
echo "  User:         ${APP_USER}"
echo "  Mock mode:    ${USE_MOCK}"
echo "  Proxy mode:   ${PROXY_MODE}"
if [[ -n "$DOMAIN" ]]; then
  echo "  Dashboard:    https://${DOMAIN}  (local: http://127.0.0.1:8080, user: jonatan)"
else
  echo "  Dashboard:    http://127.0.0.1:8080  (user: jonatan)"
fi
echo "  Credentials:  ${CREDS_FILE}"
echo ""
echo "  Webhook & OAuth callback URLs:"
echo "    Meta Messenger webhook:    https://${DISPLAY_HOST}/webhooks/messenger"
echo "    WooCommerce webhook:       https://${DISPLAY_HOST}/webhooks/woo"
echo "    Gmail OAuth callback:      https://${DISPLAY_HOST}/oauth/gmail/callback"
echo "    Google Marketing callback: https://${DISPLAY_HOST}/oauth/google/callback"
echo "    ChatGPT SIWC callback:     https://${DISPLAY_HOST}/oauth/openai/callback"
echo ""
echo "  Next:"
echo "    1. Review secrets:  nano ${ENV_FILE}"
echo "    2. Set MESSENGER_* / TELEGRAM_* / WOO_* / MAIL_* in ${ENV_FILE}"
echo "    3. Status:          systemctl status azom-dashboard"
echo "    4. Logs:            journalctl -u azom-dashboard -f"
echo "    5. CLI:             sudo -u ${APP_USER} ${APP_DIR}/.venv/bin/python -m ecom_ops --help"
echo ""
echo "  Re-run this script anytime — it is idempotent."
echo "============================================================================="
