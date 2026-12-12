#!/usr/bin/env bash
# =============================================================================
# Azom Ops — Cross-Market WordPress Clone & Hard Purge (azom.no -> staging.azom.dk)
#
# Safely clones a Norwegian WordPress/WooCommerce production site into an
# isolated Danish staging server, performs a HARD PURGE (NOT anonymization) of
# Norwegian customer PII, orders, reviews, webhooks, Action Scheduler jobs,
# API keys, NO+DK payment gateways, shipping/ERP credentials, and analytics /
# pixel / consent / SMTP configs, installs azom-staging-guard.php, syncs
# wp-content assets, switches locale to da_DK (DK / DKK), and flushes caches.
#
# Also supports an explicit Oscar-owned go-live cutover mode:
#   --unharden-for-prod --confirm-host azom.dk --i-verified-dk-readiness
#
# Default mode is --dry-run (prints every planned action without mutating).
# Pass --execute explicitly to run against the target server.
#
# Usage:
#   bash bin/wp-market-clone.sh --config /etc/azom/dk-clone.env --dry-run
#   bash bin/wp-market-clone.sh --config /etc/azom/dk-clone.env --execute
#   bash bin/wp-market-clone.sh --config /etc/azom/dk-clone.env --execute --skip-uploads
#   bash bin/wp-market-clone.sh --config /etc/azom/dk-clone.env --execute --keep-reviews
#   bash bin/wp-market-clone.sh --config /etc/azom/dk-clone.env \
#     --unharden-for-prod --confirm-host azom.dk --i-verified-dk-readiness --dry-run
#   bash bin/wp-market-clone.sh --config /etc/azom/dk-clone.env \
#     --unharden-for-prod --confirm-host azom.dk --i-verified-dk-readiness --execute
#
# Configurable env vars (via process env or --config <env-file>):
#   SYNC_MODE                  (ssh | local; default: ssh)
#   SOURCE_SSH_TARGET          (required when SYNC_MODE=ssh; e.g. azom-reader@no-host)
#   SOURCE_WP_PATH             (required; e.g. /var/www/azom.no)
#   TARGET_WP_PATH             (required; e.g. /var/www/staging.azom.dk)
#   SOURCE_URL                 (default: https://azom.no)
#   TARGET_URL                 (default: https://staging.azom.dk)
#   SOURCE_DB_NAME             (required; isolated source production DB name)
#   TARGET_DB_NAME             (required; isolated target staging DB name)
#   TARGET_LOCALE              (default: da_DK)
#   TARGET_COUNTRY             (default: DK)
#   TARGET_CURRENCY            (default: DKK)
#   TARGET_ADMIN_EMAIL         (default: staging-noreply@azom.dk)
#   STAGING_GUARD_SRC          (default: wordpress-plugin/azom-staging-guard/azom-staging-guard.php)
#   BRIDGE_PLUGIN_SRC          (optional; e.g. wordpress-plugin/azom-ops-bridge)
#   ALLOW_CUSTOM_STAGING_HOST  (default: 0; set 1 only for non-standard staging hosts)
#   WP_CLI_BIN                 (default: wp)
#   PROD_TARGET_URL            (required for --unharden-for-prod; e.g. https://azom.dk)
#   STAGING_SOURCE_URL         (optional for --unharden-for-prod; defaults to TARGET_URL)
#   PROD_ADMIN_EMAIL           (optional for --unharden-for-prod; e.g. drift@azom.dk)
# =============================================================================
set -euo pipefail
umask 022

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

MODE="dry-run"
SKIP_UPLOADS=0
KEEP_REVIEWS=0
UNHARDEN_MODE=0
CONFIRM_HOST=""
VERIFIED_DK_READINESS=0
CONFIG_FILE=""

log()  { printf '\n==> %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
  sed -n '2,52p' "$0" | sed 's/^# \?//'
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      MODE="dry-run"
      shift
      ;;
    --execute)
      MODE="execute"
      shift
      ;;
    --skip-uploads)
      SKIP_UPLOADS=1
      shift
      ;;
    --keep-reviews)
      KEEP_REVIEWS=1
      shift
      ;;
    --unharden-for-prod)
      UNHARDEN_MODE=1
      shift
      ;;
    --confirm-host)
      [[ $# -ge 2 ]] || die "--confirm-host requires a hostname"
      CONFIRM_HOST="$2"
      shift 2
      ;;
    --i-verified-dk-readiness)
      VERIFIED_DK_READINESS=1
      shift
      ;;
    --config)
      [[ $# -ge 2 ]] || die "--config requires a file path"
      CONFIG_FILE="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown argument: $1 (try --help)"
      ;;
  esac
done

if [[ -n "$CONFIG_FILE" ]]; then
  [[ -f "$CONFIG_FILE" ]] || die "Config file not found: $CONFIG_FILE"
  # shellcheck source=/dev/null
  source "$CONFIG_FILE"
fi

# -----------------------------------------------------------------------------
# Configuration defaults (no hardcoded secrets)
# -----------------------------------------------------------------------------
SYNC_MODE="${SYNC_MODE:-ssh}"
SOURCE_SSH_TARGET="${SOURCE_SSH_TARGET:-}"
SOURCE_WP_PATH="${SOURCE_WP_PATH:-}"
TARGET_WP_PATH="${TARGET_WP_PATH:-}"
SOURCE_URL="${SOURCE_URL:-https://azom.no}"
TARGET_URL="${TARGET_URL:-https://staging.azom.dk}"
SOURCE_DB_NAME="${SOURCE_DB_NAME:-}"
TARGET_DB_NAME="${TARGET_DB_NAME:-}"
TARGET_LOCALE="${TARGET_LOCALE:-da_DK}"
TARGET_COUNTRY="${TARGET_COUNTRY:-DK}"
TARGET_CURRENCY="${TARGET_CURRENCY:-DKK}"
TARGET_ADMIN_EMAIL="${TARGET_ADMIN_EMAIL:-staging-noreply@azom.dk}"
STAGING_GUARD_SRC="${STAGING_GUARD_SRC:-${REPO_ROOT}/wordpress-plugin/azom-staging-guard/azom-staging-guard.php}"
BRIDGE_PLUGIN_SRC="${BRIDGE_PLUGIN_SRC:-}"
ALLOW_CUSTOM_STAGING_HOST="${ALLOW_CUSTOM_STAGING_HOST:-0}"
WP_CLI_BIN="${WP_CLI_BIN:-wp}"
PROD_TARGET_URL="${PROD_TARGET_URL:-}"
STAGING_SOURCE_URL="${STAGING_SOURCE_URL:-${TARGET_URL}}"
PROD_ADMIN_EMAIL="${PROD_ADMIN_EMAIL:-}"

# Normalize trailing slashes
SOURCE_URL="${SOURCE_URL%/}"
TARGET_URL="${TARGET_URL%/}"
PROD_TARGET_URL="${PROD_TARGET_URL%/}"
STAGING_SOURCE_URL="${STAGING_SOURCE_URL%/}"
SOURCE_WP_PATH="${SOURCE_WP_PATH%/}"
TARGET_WP_PATH="${TARGET_WP_PATH%/}"

# Resolve relative STAGING_GUARD_SRC / BRIDGE_PLUGIN_SRC against repo root
if [[ "$STAGING_GUARD_SRC" != /* && -f "${REPO_ROOT}/${STAGING_GUARD_SRC}" ]]; then
  STAGING_GUARD_SRC="${REPO_ROOT}/${STAGING_GUARD_SRC}"
fi
if [[ -n "$BRIDGE_PLUGIN_SRC" && "$BRIDGE_PLUGIN_SRC" != /* && -d "${REPO_ROOT}/${BRIDGE_PLUGIN_SRC}" ]]; then
  BRIDGE_PLUGIN_SRC="${REPO_ROOT}/${BRIDGE_PLUGIN_SRC}"
fi

# -----------------------------------------------------------------------------
# Helper functions
# -----------------------------------------------------------------------------
extract_host() {
  local raw="$1"
  raw="${raw#http://}"
  raw="${raw#https://}"
  raw="${raw%%/*}"
  raw="${raw%%:*}"
  printf '%s' "$raw" | tr '[:upper:]' '[:lower:]'
}

to_lower() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

json_escape_url() {
  local url="$1"
  printf '%s' "${url//\//\\/}"
}

TEMP_DIR=""
DUMP_FILE=""

cleanup() {
  if [[ -n "$DUMP_FILE" && -f "$DUMP_FILE" ]]; then
    rm -f "$DUMP_FILE"
  fi
  if [[ -n "$TEMP_DIR" && -d "$TEMP_DIR" ]]; then
    rmdir "$TEMP_DIR" 2>/dev/null || rm -rf "$TEMP_DIR"
  fi
}
trap cleanup EXIT INT TERM

run_or_plan() {
  if [[ "$MODE" == "dry-run" ]]; then
    printf '[DRY-RUN]'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

# =============================================================================
# MODE A: --unharden-for-prod (Oscar-owned DK go-live cutover)
# =============================================================================
if [[ "$UNHARDEN_MODE" -eq 1 ]]; then
  log "Pre-flight cutover checks (--unharden-for-prod, mode=${MODE})"

  [[ -n "$CONFIRM_HOST" ]] || die "Refusing cutover: --confirm-host <host> is required with --unharden-for-prod"
  [[ "$VERIFIED_DK_READINESS" -eq 1 ]] || die "Refusing cutover: --i-verified-dk-readiness is required with --unharden-for-prod"
  [[ -n "$TARGET_WP_PATH" ]] || die "Refusing cutover: TARGET_WP_PATH must be set"
  [[ -n "$PROD_TARGET_URL" ]] || die "Refusing cutover: PROD_TARGET_URL must be set (e.g. https://azom.dk)"

  PROD_TARGET_HOST="$(extract_host "$PROD_TARGET_URL")"
  CONFIRM_HOST_LC="$(to_lower "$CONFIRM_HOST")"
  SOURCE_HOST_LC="$(extract_host "$SOURCE_URL")"

  [[ -n "$PROD_TARGET_HOST" ]] || die "Refusing cutover: could not parse host from PROD_TARGET_URL"
  if [[ "$PROD_TARGET_HOST" != "$CONFIRM_HOST_LC" ]]; then
    die "Refusing cutover: --confirm-host '${CONFIRM_HOST_LC}' does not match PROD_TARGET_URL host '${PROD_TARGET_HOST}'"
  fi
  if [[ -n "$SOURCE_HOST_LC" && "$PROD_TARGET_HOST" == "$SOURCE_HOST_LC" ]]; then
    die "Refusing cutover: PROD_TARGET_URL host matches SOURCE_URL host (${SOURCE_HOST_LC})"
  fi
  if [[ "$PROD_TARGET_HOST" == *staging* || "$PROD_TARGET_HOST" == *.test || "$PROD_TARGET_HOST" == *.local ]]; then
    die "Refusing cutover: PROD_TARGET_URL host '${PROD_TARGET_HOST}' looks like a staging/local host"
  fi

  TARGET_WP_CONFIG="${TARGET_WP_PATH}/wp-config.php"
  [[ -f "$TARGET_WP_CONFIG" ]] || die "Refusing cutover: wp-config.php not found at ${TARGET_WP_CONFIG}"
  if grep -Eq "define[[:space:]]*\([[:space:]]*['\"]WP_ENVIRONMENT_TYPE['\"][[:space:]]*,[[:space:]]*['\"]staging['\"][[:space:]]*\)" "$TARGET_WP_CONFIG"; then
    die "Refusing cutover: ${TARGET_WP_CONFIG} still declares WP_ENVIRONMENT_TYPE='staging'; switch to 'production' first"
  fi
  if ! grep -Eq "define[[:space:]]*\([[:space:]]*['\"]WP_ENVIRONMENT_TYPE['\"][[:space:]]*,[[:space:]]*['\"]production['\"][[:space:]]*\)" "$TARGET_WP_CONFIG"; then
    die "Refusing cutover: ${TARGET_WP_CONFIG} must explicitly declare define('WP_ENVIRONMENT_TYPE', 'production')"
  fi
  if grep -Eq "define[[:space:]]*\([[:space:]]*['\"]AZOM_STAGING_GUARD_FORCE['\"][[:space:]]*,[[:space:]]*true[[:space:]]*\)" "$TARGET_WP_CONFIG"; then
    die "Refusing cutover: ${TARGET_WP_CONFIG} still sets AZOM_STAGING_GUARD_FORCE=true"
  fi

  if [[ "$MODE" == "execute" ]]; then
    command -v "$WP_CLI_BIN" >/dev/null 2>&1 || die "WP-CLI binary not found: ${WP_CLI_BIN}"
  fi

  info "TARGET_WP_PATH=${TARGET_WP_PATH}"
  info "STAGING_SOURCE_URL=${STAGING_SOURCE_URL} -> PROD_TARGET_URL=${PROD_TARGET_URL}"
  info "CONFIRM_HOST=${CONFIRM_HOST_LC}"

  # Cutover Step 1: Remove azom-staging-guard.php from mu-plugins
  log "Cutover Step 1: Remove azom-staging-guard.php from mu-plugins"
  MU_GUARD_PATH="${TARGET_WP_PATH}/wp-content/mu-plugins/azom-staging-guard.php"
  run_or_plan rm -f "$MU_GUARD_PATH"

  # Cutover Step 2: Serialized-safe URL rewrite staging.azom.dk -> azom.dk (+ Elementor JSON)
  if [[ -n "$STAGING_SOURCE_URL" && "$(to_lower "$STAGING_SOURCE_URL")" != "$(to_lower "$PROD_TARGET_URL")" ]]; then
    log "Cutover Step 2: Serialized-safe URL rewrite (${STAGING_SOURCE_URL} -> ${PROD_TARGET_URL})"
    STG_JSON="$(json_escape_url "$STAGING_SOURCE_URL")"
    PROD_JSON="$(json_escape_url "$PROD_TARGET_URL")"
    run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes search-replace \
      "$STAGING_SOURCE_URL" "$PROD_TARGET_URL" --all-tables --precise --skip-columns=guid
    run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes search-replace \
      "$STG_JSON" "$PROD_JSON" --all-tables --precise --skip-columns=guid
  fi

  # Cutover Step 3: Enable search engine indexing (blog_public=1) and optional prod admin email
  log "Cutover Step 3: Enable blog_public=1 and reset bridge nonces"
  # shellcheck disable=SC2016
  BLOG_PUBLIC_ON_PHP='global $wpdb; $wpdb->query($wpdb->prepare("UPDATE {$wpdb->options} SET option_value = %s WHERE option_name = %s", "1", "blog_public"));'
  run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes eval "$BLOG_PUBLIC_ON_PHP"
  run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update blog_public 1

  if [[ -n "$PROD_ADMIN_EMAIL" ]]; then
    run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update admin_email "$PROD_ADMIN_EMAIL"
  fi

  # shellcheck disable=SC2016
  NONCES_CLEAR_PHP='global $wpdb; $t = $wpdb->prefix . "azom_ops_nonces"; if ($wpdb->get_var($wpdb->prepare("SHOW TABLES LIKE %s", $t)) === $t) { $wpdb->query("TRUNCATE TABLE `{$t}`"); }'
  run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes eval "$NONCES_CLEAR_PHP"

  # Cutover Step 4: Flush rewrite rules, Elementor CSS, and object cache
  log "Cutover Step 4: Flush rewrite rules, Elementor CSS, and cache"
  run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" rewrite flush --hard
  if [[ "$MODE" == "execute" ]]; then
    if "$WP_CLI_BIN" --path="$TARGET_WP_PATH" plugin is-active elementor >/dev/null 2>&1; then
      "$WP_CLI_BIN" --path="$TARGET_WP_PATH" elementor flush-css || warn "wp elementor flush-css returned non-zero"
    fi
  else
    info "[DRY-RUN] if elementor active: ${WP_CLI_BIN} --path=${TARGET_WP_PATH} elementor flush-css"
  fi
  run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" cache flush

  if [[ "$MODE" == "dry-run" ]]; then
    log "Cutover dry-run complete. No files or database rows were modified."
  else
    log "Cutover unharden complete (${PROD_TARGET_URL}). Verify Nginx Basic Auth/noindex removal, DK SMTP/SPF/DKIM, DK payments/shipping, and wp bridge-health."
  fi
  exit 0
fi

# =============================================================================
# MODE B: Market Clone (azom.no -> staging.azom.dk)
# =============================================================================
log "Pre-flight safety checks (mode=${MODE}, sync_mode=${SYNC_MODE}, locale=${TARGET_LOCALE})"

case "$SYNC_MODE" in
  local|ssh) ;;
  *) die "Invalid SYNC_MODE='${SYNC_MODE}' (must be 'local' or 'ssh')" ;;
esac

if [[ "$SYNC_MODE" == "ssh" && -z "$SOURCE_SSH_TARGET" ]]; then
  die "SOURCE_SSH_TARGET is required when SYNC_MODE=ssh"
fi

if [[ ! "$TARGET_LOCALE" =~ ^[a-z]{2,3}_[A-Z]{2}$ ]]; then
  die "Invalid TARGET_LOCALE='${TARGET_LOCALE}' (expected e.g. da_DK)"
fi
if [[ ! "$TARGET_COUNTRY" =~ ^[A-Z]{2}$ ]]; then
  die "Invalid TARGET_COUNTRY='${TARGET_COUNTRY}' (expected 2-letter ISO code e.g. DK)"
fi
if [[ ! "$TARGET_CURRENCY" =~ ^[A-Z]{3}$ ]]; then
  die "Invalid TARGET_CURRENCY='${TARGET_CURRENCY}' (expected 3-letter ISO code e.g. DKK)"
fi

[[ -n "$SOURCE_URL" ]] || die "SOURCE_URL must be set"
[[ -n "$TARGET_URL" ]] || die "TARGET_URL must be set"

SOURCE_URL_LC="$(to_lower "$SOURCE_URL")"
TARGET_URL_LC="$(to_lower "$TARGET_URL")"
if [[ "$SOURCE_URL_LC" == "$TARGET_URL_LC" ]]; then
  die "Refusing clone: SOURCE_URL and TARGET_URL are identical (${TARGET_URL})"
fi

SOURCE_HOST="$(extract_host "$SOURCE_URL")"
TARGET_HOST="$(extract_host "$TARGET_URL")"
if [[ -z "$SOURCE_HOST" || -z "$TARGET_HOST" ]]; then
  die "Refusing clone: could not parse host from SOURCE_URL or TARGET_URL"
fi
if [[ "$SOURCE_HOST" == "$TARGET_HOST" ]]; then
  die "Refusing clone: SOURCE_URL host and TARGET_URL host are identical (${TARGET_HOST})"
fi

if [[ "$ALLOW_CUSTOM_STAGING_HOST" != "1" ]]; then
  if [[ "$TARGET_HOST" != *staging* && "$TARGET_HOST" != *.test && "$TARGET_HOST" != *.local ]]; then
    die "Refusing clone: TARGET_URL host '${TARGET_HOST}' does not look like a staging host (expected 'staging', '.test', or '.local'; override only with ALLOW_CUSTOM_STAGING_HOST=1)"
  fi
fi

[[ -n "$SOURCE_WP_PATH" ]] || die "Refusing clone: SOURCE_WP_PATH must be set"
[[ -n "$TARGET_WP_PATH" ]] || die "Refusing clone: TARGET_WP_PATH must be set"
if [[ "$SOURCE_WP_PATH" == "$TARGET_WP_PATH" ]]; then
  die "Refusing clone: SOURCE_WP_PATH and TARGET_WP_PATH are identical (${TARGET_WP_PATH})"
fi
if [[ "$SOURCE_WP_PATH" == *$'\n'* || "$SOURCE_WP_PATH" == *$'\r'* ]]; then
  die "Invalid newline in SOURCE_WP_PATH"
fi
if [[ -d "$SOURCE_WP_PATH" && -d "$TARGET_WP_PATH" ]]; then
  SOURCE_REAL_PATH="$(cd "$SOURCE_WP_PATH" && pwd -P)"
  TARGET_REAL_PATH="$(cd "$TARGET_WP_PATH" && pwd -P)"
  if [[ "$SOURCE_REAL_PATH" == "$TARGET_REAL_PATH" ]]; then
    die "Refusing clone: resolved SOURCE_WP_PATH and TARGET_WP_PATH point to the same directory (${TARGET_REAL_PATH})"
  fi
fi

[[ -n "$SOURCE_DB_NAME" ]] || die "Refusing clone: SOURCE_DB_NAME must be set"
[[ -n "$TARGET_DB_NAME" ]] || die "Refusing clone: TARGET_DB_NAME must be set"
if [[ "$SOURCE_DB_NAME" == "$TARGET_DB_NAME" ]]; then
  die "Refusing clone: SOURCE_DB_NAME and TARGET_DB_NAME are identical (${TARGET_DB_NAME})"
fi

TARGET_WP_CONFIG="${TARGET_WP_PATH}/wp-config.php"
if [[ ! -f "$TARGET_WP_CONFIG" ]]; then
  die "Refusing clone: target wp-config.php not found at ${TARGET_WP_CONFIG}"
fi
if ! grep -Eq "define[[:space:]]*\([[:space:]]*['\"]WP_ENVIRONMENT_TYPE['\"][[:space:]]*,[[:space:]]*['\"]staging['\"][[:space:]]*\)" "$TARGET_WP_CONFIG"; then
  die "Refusing clone: ${TARGET_WP_CONFIG} does not declare define('WP_ENVIRONMENT_TYPE', 'staging')"
fi

if [[ "$MODE" == "execute" ]]; then
  command -v "$WP_CLI_BIN" >/dev/null 2>&1 || die "WP-CLI binary not found: ${WP_CLI_BIN}"
  command -v rsync >/dev/null 2>&1 || die "rsync not found on PATH"
  [[ -f "$STAGING_GUARD_SRC" ]] || die "azom-staging-guard.php not found at ${STAGING_GUARD_SRC}"
  if [[ "$SYNC_MODE" == "local" && ! -d "$SOURCE_WP_PATH" ]]; then
    die "SOURCE_WP_PATH directory not found: ${SOURCE_WP_PATH}"
  fi
  if [[ "$SYNC_MODE" == "ssh" ]]; then
    command -v ssh >/dev/null 2>&1 || die "ssh not found on PATH"
  fi
  ACTUAL_TARGET_DB="$("$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes config get DB_NAME)"
  if [[ "$ACTUAL_TARGET_DB" != "$TARGET_DB_NAME" ]]; then
    die "Refusing clone: target wp-config DB_NAME ('${ACTUAL_TARGET_DB}') does not match TARGET_DB_NAME ('${TARGET_DB_NAME}')"
  fi
  if [[ "$ACTUAL_TARGET_DB" == "$SOURCE_DB_NAME" ]]; then
    die "Refusing clone: target wp-config DB_NAME matches SOURCE_DB_NAME (${SOURCE_DB_NAME})"
  fi

  TARGET_TABLE_PREFIX="$("$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes config get table_prefix)"
  if [[ "$SYNC_MODE" == "local" ]]; then
    SOURCE_TABLE_PREFIX="$("$WP_CLI_BIN" --path="$SOURCE_WP_PATH" --skip-plugins --skip-themes config get table_prefix)"
  else
    # shellcheck disable=SC2029
    SOURCE_TABLE_PREFIX="$(ssh -o BatchMode=yes "$SOURCE_SSH_TARGET" \
      "wp --path=$(printf '%q' "$SOURCE_WP_PATH") --skip-plugins --skip-themes config get table_prefix")"
  fi
  if [[ -n "$SOURCE_TABLE_PREFIX" && -n "$TARGET_TABLE_PREFIX" && "$SOURCE_TABLE_PREFIX" != "$TARGET_TABLE_PREFIX" ]]; then
    die "Refusing clone: table_prefix mismatch (source='${SOURCE_TABLE_PREFIX}' vs target='${TARGET_TABLE_PREFIX}')"
  fi
fi

info "SOURCE_URL=${SOURCE_URL} -> TARGET_URL=${TARGET_URL}"
info "SOURCE_WP_PATH=${SOURCE_WP_PATH} -> TARGET_WP_PATH=${TARGET_WP_PATH}"
info "SOURCE_DB_NAME=${SOURCE_DB_NAME} -> TARGET_DB_NAME=${TARGET_DB_NAME}"
info "TARGET_LOCALE=${TARGET_LOCALE} TARGET_COUNTRY=${TARGET_COUNTRY} TARGET_CURRENCY=${TARGET_CURRENCY}"
info "SKIP_UPLOADS=${SKIP_UPLOADS} KEEP_REVIEWS=${KEEP_REVIEWS}"

# -----------------------------------------------------------------------------
# Step 1: Consistent DB dump from source -> isolated target DB
#         Scope umask 077 strictly to temp dump creation; restore umask 022 after.
# -----------------------------------------------------------------------------
log "Step 1: Export source DB (--single-transaction --quick) and import into target DB"

if [[ "$MODE" == "execute" ]]; then
  umask 077
  TEMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/azom-market-clone.XXXXXX")"
  chmod 700 "$TEMP_DIR"
  DUMP_FILE="${TEMP_DIR}/source-export.sql"
  touch "$DUMP_FILE"
  chmod 600 "$DUMP_FILE"

  if [[ "$SYNC_MODE" == "local" ]]; then
    "$WP_CLI_BIN" --path="$SOURCE_WP_PATH" --skip-plugins --skip-themes db export "$DUMP_FILE" --single-transaction --quick
  else
    # shellcheck disable=SC2029
    ssh -o BatchMode=yes -- "$SOURCE_SSH_TARGET" \
      "wp --path=$(printf '%q' "$SOURCE_WP_PATH") --skip-plugins --skip-themes db export - --single-transaction --quick" \
      > "$DUMP_FILE"
  fi
  umask 022

  [[ -s "$DUMP_FILE" ]] || die "Database dump file is empty; aborting before mutating target"
  "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes db import "$DUMP_FILE"
else
  if [[ "$SYNC_MODE" == "local" ]]; then
    info "[DRY-RUN] ${WP_CLI_BIN} --path=${SOURCE_WP_PATH} --skip-plugins --skip-themes db export <temp-sql-dump:0600> --single-transaction --quick"
  else
    info "[DRY-RUN] ssh -o BatchMode=yes ${SOURCE_SSH_TARGET} \"wp --path=${SOURCE_WP_PATH} --skip-plugins --skip-themes db export - --single-transaction --quick\" > <temp-sql-dump:0600>"
  fi
  info "[DRY-RUN] ${WP_CLI_BIN} --path=${TARGET_WP_PATH} --skip-plugins --skip-themes db import <temp-sql-dump:0600>"
fi

# -----------------------------------------------------------------------------
# Step 2: Immediate DB hardening, HARD PURGE of NO customer/order PII, secrets,
#         webhooks, gateways, shipping/ERP, analytics/pixels/SMTP & URL rewrite
#         (Runs strictly BEFORE MU-plugin install and BEFORE rsync)
# -----------------------------------------------------------------------------
log "Step 2: Immediate DB hardening, HARD PURGE of NO orders/PII/secrets & URL rewrite"

# 2a. Force blog_public = 0 in SQL + via WP-CLI before azom-staging-guard loads
# shellcheck disable=SC2016
BLOG_PUBLIC_SQL_PHP='global $wpdb; $wpdb->query($wpdb->prepare("UPDATE {$wpdb->options} SET option_value = %s WHERE option_name = %s", "0", "blog_public"));'
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes eval "$BLOG_PUBLIC_SQL_PHP"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update blog_public 0

# 2b. HARD PURGE Norwegian HPOS + legacy orders, customer PII, comments/reviews,
#     non-admin users, API keys, webhooks (DELETE), Action Scheduler, cron, forms
info "Hard-purging Norwegian orders (HPOS + legacy), customer PII, non-admin users, webhooks, Action Scheduler, cron, and form submissions (keep_reviews=${KEEP_REVIEWS})"
# shellcheck disable=SC2016
PURGE_PHP='
global $wpdb;
$keep_reviews = (getenv("AZOM_CLONE_KEEP_REVIEWS") === "1");
$p = $wpdb->prefix;

$purge_tables = array(
  "wc_orders",
  "wc_order_addresses",
  "wc_orders_meta",
  "wc_order_operational_data",
  "wc_order_stats",
  "wc_order_product_lookup",
  "wc_order_coupon_lookup",
  "wc_order_tax_lookup",
  "wc_customer_lookup",
  "woocommerce_order_items",
  "woocommerce_order_itemmeta",
  "woocommerce_sessions",
  "woocommerce_downloadable_product_permissions",
  "woocommerce_payment_tokens",
  "woocommerce_payment_tokenmeta",
  "woocommerce_api_keys",
  "wc_webhooks",
  "actionscheduler_actions",
  "actionscheduler_logs",
  "e_submissions",
  "e_submissions_values",
  "e_submissions_actions_log",
  "wpforms_entries",
  "wpforms_entry_meta",
  "wpforms_entry_fields",
);
foreach ($purge_tables as $suffix) {
  $t = $p . $suffix;
  if ($wpdb->get_var($wpdb->prepare("SHOW TABLES LIKE %s", $t)) === $t) {
    $wpdb->query("DELETE FROM `{$t}`");
  }
}

$nonces_t = $p . "azom_ops_nonces";
if ($wpdb->get_var($wpdb->prepare("SHOW TABLES LIKE %s", $nonces_t)) === $nonces_t) {
  $wpdb->query("TRUNCATE TABLE `{$nonces_t}`");
}

// Legacy order CPTs and Flamingo form submission CPTs + orphaned postmeta
$wpdb->query("DELETE FROM {$wpdb->posts} WHERE post_type IN (\"shop_order\",\"shop_order_refund\",\"shop_order_placehold\",\"flamingo_inbound\",\"flamingo_contact\",\"flamingo_outbound\")");
$wpdb->query("DELETE pm FROM {$wpdb->postmeta} pm LEFT JOIN {$wpdb->posts} p ON p.ID = pm.post_id WHERE p.ID IS NULL");

// Order notes, webhook delivery logs, action logs, and (unless --keep-reviews) product reviews
$wpdb->query("DELETE FROM {$wpdb->comments} WHERE comment_type IN (\"order_note\",\"webhook_delivery\",\"action_log\")");
if (!$keep_reviews) {
  $wpdb->query("DELETE c FROM {$wpdb->comments} c LEFT JOIN {$wpdb->posts} p ON p.ID = c.comment_post_ID WHERE c.comment_type = \"review\" OR p.post_type = \"product\"");
}
$wpdb->query("DELETE cm FROM {$wpdb->commentmeta} cm LEFT JOIN {$wpdb->comments} c ON c.comment_ID = cm.comment_id WHERE c.comment_ID IS NULL");

// Hard-delete all non-admin users + their usermeta; wipe copied _application_passwords for remaining admins
$cap_key = $p . "capabilities";
$admin_ids = $wpdb->get_col($wpdb->prepare(
  "SELECT user_id FROM {$wpdb->usermeta} WHERE meta_key = %s AND meta_value LIKE %s",
  $cap_key,
  "%administrator%"
));
$admin_ids = array_map("intval", $admin_ids ?: array());
$not_in = empty($admin_ids) ? "0" : implode(",", $admin_ids);
$wpdb->query("DELETE FROM {$wpdb->usermeta} WHERE user_id NOT IN ({$not_in})");
$wpdb->query("DELETE FROM {$wpdb->users} WHERE ID NOT IN ({$not_in})");
$wpdb->query($wpdb->prepare("DELETE FROM {$wpdb->usermeta} WHERE meta_key = %s", "_application_passwords"));

// Clear scheduled WP-Cron jobs copied from Norway
update_option("cron", array());
'
AZOM_CLONE_KEEP_REVIEWS="$KEEP_REVIEWS" run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes eval "$PURGE_PHP"

# 2c. Disarm NO + DK payment gateways AND shipping/ERP credentials
info "Disarming NO + DK payment gateways (incl. MobilePay, QuickPay, PensoPay, AltaPay, Bambora, Anyday, ViaBill) and scrubbing shipping/ERP credentials"
# shellcheck disable=SC2016
GATEWAYS_ERP_PHP='
global $wpdb;
$fixed_gateways = array(
  "woocommerce_stripe_settings",
  "woocommerce_kco_settings",
  "woocommerce_klarna_payments_settings",
  "woocommerce_vipps_settings",
  "woocommerce_svea_checkout_settings",
  "woocommerce_paypal_settings",
  "woocommerce_ppcp-gateway_settings",
  "woocommerce-ppcp-settings",
  "woocommerce_dibs_easy_settings",
  "woocommerce_nets_easy_settings",
  "woocommerce_woocommerce_payments_settings",
);
$like_patterns = array(
  "woocommerce_mobilepay%",
  "woocommerce_quickpay%",
  "woocommerce_pensopay%",
  "woocommerce_altapay%",
  "woocommerce_bambora%",
  "woocommerce_anyday%",
  "woocommerce_viabill%",
  "bring_%",
  "postnord_%",
  "shipmondo_%",
  "webshipper_%",
  "tripletex_%",
  "fiken_%",
  "economic_%",
);
$targets = $fixed_gateways;
foreach ($like_patterns as $pat) {
  $matched = $wpdb->get_col($wpdb->prepare("SELECT option_name FROM {$wpdb->options} WHERE option_name LIKE %s", $pat));
  if (is_array($matched)) {
    foreach ($matched as $opt_name) {
      if (is_string($opt_name) && $opt_name !== "") {
        $targets[] = $opt_name;
      }
    }
  }
}
$targets = array_values(array_unique($targets));
$secret_key_re = "/(?:secret|password|passwd|private_key|api_key|subscription_key|access_token|bearer_token|client_secret|webhook_secret|shared_secret|checkout_key|live_.*key|live_.*secret|live_.*token|live_.*password|merchant_id|agreement_id|client_id|token|auth_key)/i";
foreach ($targets as $opt) {
  $val = get_option($opt, null);
  if (is_array($val)) {
    if (strpos($opt, "woocommerce_") === 0 || strpos($opt, "woocommerce-") === 0) {
      $val["enabled"] = "no";
      $val["testmode"] = "yes";
    } elseif (array_key_exists("enabled", $val)) {
      $val["enabled"] = "no";
    }
    if ($opt === "woocommerce_vipps_settings" || array_key_exists("developermode", $val)) {
      $val["developermode"] = "yes";
    }
    if ($opt === "woocommerce_svea_checkout_settings") {
      foreach (array("testmode_no", "testmode_se", "testmode_fi", "testmode_dk") as $k) {
        $val[$k] = "yes";
      }
    }
    if ($opt === "woocommerce_paypal_settings" || array_key_exists("sandbox", $val)) {
      $val["sandbox"] = "yes";
    }
    if ($opt === "woocommerce-ppcp-settings" || $opt === "woocommerce_ppcp-gateway_settings" || array_key_exists("sandbox_on", $val)) {
      $val["sandbox_on"] = true;
    }
    foreach ($val as $k => $v) {
      if (!is_string($k) || !is_string($v) || $v === "") {
        continue;
      }
      if (preg_match("/^(?:test|sandbox|developer)/i", $k) === 1) {
        continue;
      }
      if (preg_match($secret_key_re, $k) === 1) {
        $val[$k] = "";
      }
    }
    update_option($opt, $val);
  } elseif (is_string($val) && $val !== "" && preg_match($secret_key_re, $opt) === 1) {
    update_option($opt, "");
  }
}
'
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes eval "$GATEWAYS_ERP_PHP"

# 2d. Scrub Norwegian analytics, pixels, consent plugins, and SMTP/email routing
info "Scrubbing GA4/GTM/Meta/Cookiebot/Complianz/SMTP options and re-pointing admin/Woo emails to ${TARGET_ADMIN_EMAIL}"
# shellcheck disable=SC2016
ANALYTICS_SMTP_PHP='
global $wpdb;
$delete_exact = array(
  "gtm4wp-options",
  "woocommerce_google_analytics_settings",
  "wp_mail_smtp",
  "fluentmail-settings",
  "klaviyo_settings",
  "mailchimp-woocommerce",
);
foreach ($delete_exact as $opt) {
  delete_option($opt);
}
$delete_likes = array(
  "pys_%",
  "wc_facebook_%",
  "cookiebot-%",
  "cmplz_%",
);
foreach ($delete_likes as $pat) {
  $rows = $wpdb->get_col($wpdb->prepare("SELECT option_name FROM {$wpdb->options} WHERE option_name LIKE %s", $pat));
  if (is_array($rows)) {
    foreach ($rows as $opt_name) {
      delete_option($opt_name);
    }
  }
}
$target_email = getenv("AZOM_CLONE_ADMIN_EMAIL") ?: "staging-noreply@azom.dk";
update_option("admin_email", $target_email);
update_option("woocommerce_email_from_address", $target_email);
$new_order = get_option("woocommerce_new_order_settings", null);
if (is_array($new_order)) {
  $new_order["recipient"] = $target_email;
  update_option("woocommerce_new_order_settings", $new_order);
}
'
AZOM_CLONE_ADMIN_EMAIL="$TARGET_ADMIN_EMAIL" run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes eval "$ANALYTICS_SMTP_PHP"

# 2e. Serialized-safe URL rewrite (regular URL + Elementor JSON-escaped URL)
SOURCE_URL_JSON="$(json_escape_url "$SOURCE_URL")"
TARGET_URL_JSON="$(json_escape_url "$TARGET_URL")"

run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes search-replace \
  "$SOURCE_URL" "$TARGET_URL" --all-tables --precise --skip-columns=guid

run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes search-replace \
  "$SOURCE_URL_JSON" "$TARGET_URL_JSON" --all-tables --precise --skip-columns=guid

# -----------------------------------------------------------------------------
# Step 3: Install azom-staging-guard.php MU-plugin (umask 022, 0755 dir, 0644 file)
# -----------------------------------------------------------------------------
log "Step 3: Install azom-staging-guard.php into target mu-plugins"

MU_PLUGINS_DIR="${TARGET_WP_PATH}/wp-content/mu-plugins"
MU_GUARD_DST="${MU_PLUGINS_DIR}/azom-staging-guard.php"
run_or_plan mkdir -p "$MU_PLUGINS_DIR"
run_or_plan chmod 0755 "$MU_PLUGINS_DIR"
if [[ "$MODE" == "execute" && -f "$MU_GUARD_DST" ]] && cmp -s "$STAGING_GUARD_SRC" "$MU_GUARD_DST"; then
  info "azom-staging-guard.php is already identical at ${MU_GUARD_DST} (skipping overwrite)"
else
  run_or_plan install -m 0644 "$STAGING_GUARD_SRC" "$MU_GUARD_DST"
fi

# -----------------------------------------------------------------------------
# Step 4: Rsync wp-content assets (anchored exclusions + SSH existence checks)
# -----------------------------------------------------------------------------
log "Step 4: Sync wp-content directories with strict exclusions"

CONTENT_RSYNC_EXCLUDES=(
  --exclude="/azom-ops-vault/"
  --exclude="/cache/"
  --exclude="/w3tc-config/"
  --exclude="/wflogs/"
  --exclude="debug.log"
  --exclude="wp-config.php"
  --exclude="azom-staging-guard.php"
)

UPLOAD_RSYNC_EXCLUDES=(
  --exclude="/woocommerce_uploads/"
  --exclude="/wpo_wcpdf/"
  --exclude="/wc-logs/"
  --exclude="/wpforms/"
  --exclude="/azom-ops-vault/"
  --exclude="debug.log"
  --exclude="wp-config.php"
  --exclude="azom-staging-guard.php"
)

SYNC_DIRS=(themes plugins mu-plugins languages)
if [[ "$SKIP_UPLOADS" -eq 0 ]]; then
  SYNC_DIRS+=(uploads)
else
  info "Skipping wp-content/uploads (--skip-uploads enabled)"
fi

for subdir in "${SYNC_DIRS[@]}"; do
  DST_DIR="${TARGET_WP_PATH}/wp-content/${subdir}/"
  EXCLUDES=("${CONTENT_RSYNC_EXCLUDES[@]}")
  if [[ "$subdir" == "uploads" ]]; then
    EXCLUDES=("${UPLOAD_RSYNC_EXCLUDES[@]}")
  fi
  if [[ "$SYNC_MODE" == "local" ]]; then
    SRC_DIR="${SOURCE_WP_PATH}/wp-content/${subdir}/"
    if [[ "$MODE" == "execute" && ! -d "$SRC_DIR" ]]; then
      warn "Source directory missing on source, skipping: ${SRC_DIR}"
      continue
    fi
    run_or_plan mkdir -p "$DST_DIR"
    run_or_plan chmod 0755 "$DST_DIR"
    run_or_plan rsync -a --delete --protect-args "${EXCLUDES[@]}" "$SRC_DIR" "$DST_DIR"
  else
    REMOTE_SUBDIR="${SOURCE_WP_PATH}/wp-content/${subdir}"
    if [[ "$MODE" == "execute" ]]; then
      # shellcheck disable=SC2029
      if ! ssh -o BatchMode=yes -- "$SOURCE_SSH_TARGET" "test -d $(printf '%q' "$REMOTE_SUBDIR")"; then
        warn "Remote source directory missing, skipping: ${SOURCE_SSH_TARGET}:${REMOTE_SUBDIR}/"
        continue
      fi
    fi
    SRC_DIR="${SOURCE_SSH_TARGET}:${REMOTE_SUBDIR}/"
    run_or_plan mkdir -p "$DST_DIR"
    run_or_plan chmod 0755 "$DST_DIR"
    run_or_plan rsync -a --delete --protect-args -e "ssh -o BatchMode=yes" "${EXCLUDES[@]}" "$SRC_DIR" "$DST_DIR"
  fi
done

if [[ -n "$BRIDGE_PLUGIN_SRC" ]]; then
  log "Step 4b: Sync azom-ops-bridge from ${BRIDGE_PLUGIN_SRC}"
  BRIDGE_DST="${TARGET_WP_PATH}/wp-content/plugins/azom-ops-bridge/"
  run_or_plan mkdir -p "$BRIDGE_DST"
  run_or_plan chmod 0755 "$BRIDGE_DST"
  run_or_plan rsync -a --delete --protect-args "${BRIDGE_PLUGIN_SRC%/}/" "$BRIDGE_DST"
fi

# -----------------------------------------------------------------------------
# Step 5: Danish locale (da_DK), DK/DKK WooCommerce baseline, reset NO tax/shipping,
#         record clone/staging metadata & flush caches
# -----------------------------------------------------------------------------
log "Step 5: Install ${TARGET_LOCALE} language packs, apply ${TARGET_COUNTRY}/${TARGET_CURRENCY} Woo baseline & flush caches"

run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" language core install "$TARGET_LOCALE"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" site switch-language "$TARGET_LOCALE"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update WPLANG "$TARGET_LOCALE"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" language plugin install --all "$TARGET_LOCALE"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" language theme install --all "$TARGET_LOCALE"

run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update woocommerce_default_country "$TARGET_COUNTRY"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update woocommerce_currency "$TARGET_CURRENCY"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update woocommerce_currency_pos "right_space"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update woocommerce_price_thousand_sep "."
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update woocommerce_price_decimal_sep ","

info "Clearing copied Norwegian shipping zones & tax rates so 25% DK moms and GLS/PostNord/DAO are configured cleanly"
# shellcheck disable=SC2016
RESET_NO_COMMERCE_PHP='
global $wpdb;
$p = $wpdb->prefix;
foreach (array("woocommerce_shipping_zone_locations", "woocommerce_shipping_zone_methods", "woocommerce_shipping_zones", "woocommerce_tax_rate_locations", "woocommerce_tax_rates") as $suffix) {
  $t = $p . $suffix;
  if ($wpdb->get_var($wpdb->prepare("SHOW TABLES LIKE %s", $t)) === $t) {
    $wpdb->query("DELETE FROM `{$t}`");
  }
}
'
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes eval "$RESET_NO_COMMERCE_PHP"

CLONED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
info "Recording market clone & staging sync metadata (at=${CLONED_AT}, source=${SOURCE_HOST}, locale=${TARGET_LOCALE})"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update azom_market_clone_at "$CLONED_AT"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update azom_market_clone_source_host "$SOURCE_HOST"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update azom_market_clone_locale "$TARGET_LOCALE"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update azom_staging_synced_at "$CLONED_AT"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update azom_staging_source_host "$SOURCE_HOST"
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" --skip-plugins --skip-themes option update azom_staging_sync_version "1"

run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" rewrite flush --hard
if [[ "$MODE" == "execute" ]]; then
  if "$WP_CLI_BIN" --path="$TARGET_WP_PATH" plugin is-active elementor >/dev/null 2>&1; then
    "$WP_CLI_BIN" --path="$TARGET_WP_PATH" elementor flush-css || warn "wp elementor flush-css returned non-zero"
  fi
else
  info "[DRY-RUN] if elementor active: ${WP_CLI_BIN} --path=${TARGET_WP_PATH} elementor flush-css"
fi
run_or_plan "$WP_CLI_BIN" --path="$TARGET_WP_PATH" cache flush

if [[ "$MODE" == "dry-run" ]]; then
  log "Dry-run complete. No target files or database rows were modified. Re-run with --execute to apply."
else
  log "Market clone and safety hardening complete (${TARGET_URL}, locale=${TARGET_LOCALE}, cloned_at=${CLONED_AT})."
fi
