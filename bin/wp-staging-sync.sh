#!/usr/bin/env bash
# =============================================================================
# Azom Ops — WordPress Production -> Staging Mirror Sync & Safety Hardening
#
# Safely clones a WordPress/WooCommerce production site into an isolated
# staging mirror (e.g. azom.no -> staging.azom.no), hardens the staging DB
# immediately after import (noindex, credential/key wipe, webhook pause,
# payment gateway disarming, URL rewrite, optional GDPR anonymization),
# installs azom-staging-guard.php, and syncs wp-content assets safely.
#
# Default mode is --dry-run (prints every planned action without mutating).
# Pass --execute explicitly to run the sync against staging.
#
# Usage:
#   bash bin/wp-staging-sync.sh --config /etc/azom/staging-sync.env --dry-run
#   bash bin/wp-staging-sync.sh --config /etc/azom/staging-sync.env --execute
#   bash bin/wp-staging-sync.sh --config /etc/azom/staging-sync.env --execute --skip-uploads
#   (GDPR customer/order PII anonymization runs ON by default; to skip it explicitly,
#    BOTH ALLOW_UNMASKED_STAGING_PII=1 and --allow-unmasked-customers are required.)
#
# Configurable env vars (via process env or --config <env-file>):
#   PROD_WP_PATH              (required; e.g. /var/www/azom.no)
#   STAGING_WP_PATH           (required; e.g. /var/www/staging.azom.no)
#   PROD_URL                  (default: https://azom.no)
#   STAGING_URL               (default: https://staging.azom.no)
#   PROD_DB_NAME              (required; isolated production DB name)
#   STAGING_DB_NAME           (required; isolated staging DB name)
#   STAGING_GUARD_SRC         (default: wordpress-plugin/azom-staging-guard/azom-staging-guard.php)
#   BRIDGE_PLUGIN_SRC         (optional; e.g. wordpress-plugin/azom-ops-bridge)
#   SYNC_MODE                 (local | ssh; default: local)
#   PROD_SSH_TARGET           (required when SYNC_MODE=ssh; e.g. azom-reader@prod-host)
#   ALLOW_CUSTOM_STAGING_HOST (default: 0; set 1 only for non-standard staging hosts)
#   WP_CLI_BIN                (default: wp)
# =============================================================================
set -euo pipefail
umask 022

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

MODE="dry-run"
ANONYMIZE_CUSTOMERS=1
ALLOW_UNMASKED_CUSTOMERS_FLAG=0
SKIP_UPLOADS=0
CONFIG_FILE=""

log()  { printf '\n==> %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
  sed -n '2,35p' "$0" | sed 's/^# \?//'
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
    --anonymize-customers)
      ANONYMIZE_CUSTOMERS=1
      shift
      ;;
    --allow-unmasked-customers)
      ALLOW_UNMASKED_CUSTOMERS_FLAG=1
      shift
      ;;
    --skip-uploads)
      SKIP_UPLOADS=1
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

if [[ "$ALLOW_UNMASKED_CUSTOMERS_FLAG" -eq 1 ]]; then
  if [[ "${ALLOW_UNMASKED_STAGING_PII:-0}" != "1" ]]; then
    die "--allow-unmasked-customers requires ALLOW_UNMASKED_STAGING_PII=1 in environment (fail-closed GDPR protection)."
  fi
  ANONYMIZE_CUSTOMERS=0
fi

# -----------------------------------------------------------------------------
# Configuration defaults (no hardcoded secrets)
# -----------------------------------------------------------------------------
PROD_WP_PATH="${PROD_WP_PATH:-}"
STAGING_WP_PATH="${STAGING_WP_PATH:-}"
PROD_URL="${PROD_URL:-https://azom.no}"
STAGING_URL="${STAGING_URL:-https://staging.azom.no}"
PROD_DB_NAME="${PROD_DB_NAME:-}"
STAGING_DB_NAME="${STAGING_DB_NAME:-}"
STAGING_GUARD_SRC="${STAGING_GUARD_SRC:-${REPO_ROOT}/wordpress-plugin/azom-staging-guard/azom-staging-guard.php}"
BRIDGE_PLUGIN_SRC="${BRIDGE_PLUGIN_SRC:-}"
SYNC_MODE="${SYNC_MODE:-local}"
PROD_SSH_TARGET="${PROD_SSH_TARGET:-}"
ALLOW_CUSTOM_STAGING_HOST="${ALLOW_CUSTOM_STAGING_HOST:-0}"
WP_CLI_BIN="${WP_CLI_BIN:-wp}"

# Normalize trailing slashes
PROD_URL="${PROD_URL%/}"
STAGING_URL="${STAGING_URL%/}"
PROD_WP_PATH="${PROD_WP_PATH%/}"
STAGING_WP_PATH="${STAGING_WP_PATH%/}"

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

# -----------------------------------------------------------------------------
# Mandatory fail-closed pre-flight guards
# -----------------------------------------------------------------------------
log "Pre-flight safety checks (mode=${MODE}, sync_mode=${SYNC_MODE})"

case "$SYNC_MODE" in
  local|ssh) ;;
  *) die "Invalid SYNC_MODE='${SYNC_MODE}' (must be 'local' or 'ssh')" ;;
esac

if [[ "$SYNC_MODE" == "ssh" && -z "$PROD_SSH_TARGET" ]]; then
  die "PROD_SSH_TARGET is required when SYNC_MODE=ssh"
fi

[[ -n "$PROD_URL" ]] || die "PROD_URL must be set"
[[ -n "$STAGING_URL" ]] || die "STAGING_URL must be set"

PROD_URL_LC="$(to_lower "$PROD_URL")"
STAGING_URL_LC="$(to_lower "$STAGING_URL")"
if [[ "$PROD_URL_LC" == "$STAGING_URL_LC" ]]; then
  die "Refusing sync: PROD_URL and STAGING_URL are identical (${STAGING_URL})"
fi

PROD_HOST="$(extract_host "$PROD_URL")"
STAGING_HOST="$(extract_host "$STAGING_URL")"
if [[ -z "$PROD_HOST" || -z "$STAGING_HOST" ]]; then
  die "Refusing sync: could not parse host from PROD_URL or STAGING_URL"
fi
if [[ "$PROD_HOST" == "$STAGING_HOST" ]]; then
  die "Refusing sync: PROD_URL host and STAGING_URL host are identical (${STAGING_HOST})"
fi

if [[ "$ALLOW_CUSTOM_STAGING_HOST" != "1" ]]; then
  if [[ "$STAGING_HOST" != *staging* && "$STAGING_HOST" != *.test && "$STAGING_HOST" != *.local ]]; then
    die "Refusing sync: STAGING_URL host '${STAGING_HOST}' does not look like a staging host (expected 'staging', '.test', or '.local'; override only with ALLOW_CUSTOM_STAGING_HOST=1)"
  fi
fi

[[ -n "$PROD_WP_PATH" ]] || die "Refusing sync: PROD_WP_PATH must be set"
[[ -n "$STAGING_WP_PATH" ]] || die "Refusing sync: STAGING_WP_PATH must be set"
if [[ "$PROD_WP_PATH" == "$STAGING_WP_PATH" ]]; then
  die "Refusing sync: PROD_WP_PATH and STAGING_WP_PATH are identical (${STAGING_WP_PATH})"
fi

if [[ "$PROD_WP_PATH" == *$'\n'* || "$PROD_WP_PATH" == *$'\r'* ]]; then
  die "Invalid newline in PROD_WP_PATH"
fi

if [[ -d "$PROD_WP_PATH" && -d "$STAGING_WP_PATH" ]]; then
  PROD_REAL_PATH="$(cd "$PROD_WP_PATH" && pwd -P)"
  STAGING_REAL_PATH="$(cd "$STAGING_WP_PATH" && pwd -P)"
  if [[ "$PROD_REAL_PATH" == "$STAGING_REAL_PATH" ]]; then
    die "Refusing sync: resolved PROD_WP_PATH and STAGING_WP_PATH point to the same directory (${STAGING_REAL_PATH})"
  fi
fi

[[ -n "$PROD_DB_NAME" ]] || die "Refusing sync: PROD_DB_NAME must be set"
[[ -n "$STAGING_DB_NAME" ]] || die "Refusing sync: STAGING_DB_NAME must be set"
if [[ "$PROD_DB_NAME" == "$STAGING_DB_NAME" ]]; then
  die "Refusing sync: PROD_DB_NAME and STAGING_DB_NAME are identical (${STAGING_DB_NAME})"
fi

STAGING_WP_CONFIG="${STAGING_WP_PATH}/wp-config.php"
if [[ ! -f "$STAGING_WP_CONFIG" ]]; then
  die "Refusing sync: staging wp-config.php not found at ${STAGING_WP_CONFIG}"
fi

if ! grep -Eq "define[[:space:]]*\([[:space:]]*['\"]WP_ENVIRONMENT_TYPE['\"][[:space:]]*,[[:space:]]*['\"]staging['\"][[:space:]]*\)" "$STAGING_WP_CONFIG"; then
  die "Refusing sync: ${STAGING_WP_CONFIG} does not declare define('WP_ENVIRONMENT_TYPE', 'staging')"
fi

if [[ "$MODE" == "execute" ]]; then
  command -v "$WP_CLI_BIN" >/dev/null 2>&1 || die "WP-CLI binary not found: ${WP_CLI_BIN}"
  command -v rsync >/dev/null 2>&1 || die "rsync not found on PATH"
  [[ -f "$STAGING_GUARD_SRC" ]] || die "azom-staging-guard.php not found at ${STAGING_GUARD_SRC}"
  if [[ "$SYNC_MODE" == "local" && ! -d "$PROD_WP_PATH" ]]; then
    die "PROD_WP_PATH directory not found: ${PROD_WP_PATH}"
  fi
  if [[ "$SYNC_MODE" == "ssh" ]]; then
    command -v ssh >/dev/null 2>&1 || die "ssh not found on PATH"
  fi
  ACTUAL_ENV_TYPE="$("$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval 'echo function_exists("wp_get_environment_type") ? wp_get_environment_type() : "";')"
  if [[ "$ACTUAL_ENV_TYPE" != "staging" ]]; then
    die "Refusing sync: wp_get_environment_type() returned '${ACTUAL_ENV_TYPE}' (expected 'staging')"
  fi

  ACTUAL_STAGING_DB="$("$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes config get DB_NAME)"
  if [[ "$ACTUAL_STAGING_DB" != "$STAGING_DB_NAME" ]]; then
    die "Refusing sync: staging wp-config DB_NAME ('${ACTUAL_STAGING_DB}') does not match STAGING_DB_NAME ('${STAGING_DB_NAME}')"
  fi
  if [[ "$ACTUAL_STAGING_DB" == "$PROD_DB_NAME" ]]; then
    die "Refusing sync: staging wp-config DB_NAME matches PROD_DB_NAME (${PROD_DB_NAME})"
  fi

  # Verify DB table prefix parity so imported tables match staging wp-config.php $table_prefix
  STAGING_TABLE_PREFIX="$("$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes config get table_prefix)"
  if [[ "$SYNC_MODE" == "local" ]]; then
    PROD_TABLE_PREFIX="$("$WP_CLI_BIN" --path="$PROD_WP_PATH" --skip-plugins --skip-themes config get table_prefix)"
  else
    # shellcheck disable=SC2029
    PROD_TABLE_PREFIX="$(ssh -o BatchMode=yes -- "$PROD_SSH_TARGET" \
      "wp --path=$(printf '%q' "$PROD_WP_PATH") --skip-plugins --skip-themes config get table_prefix")"
  fi
  if [[ -n "$PROD_TABLE_PREFIX" && -n "$STAGING_TABLE_PREFIX" && "$PROD_TABLE_PREFIX" != "$STAGING_TABLE_PREFIX" ]]; then
    die "Refusing sync: table_prefix mismatch (prod='${PROD_TABLE_PREFIX}' vs staging='${STAGING_TABLE_PREFIX}')"
  fi
fi

info "PROD_URL=${PROD_URL} -> STAGING_URL=${STAGING_URL}"
info "PROD_WP_PATH=${PROD_WP_PATH} -> STAGING_WP_PATH=${STAGING_WP_PATH}"
info "PROD_DB_NAME=${PROD_DB_NAME} -> STAGING_DB_NAME=${STAGING_DB_NAME}"
info "STAGING_GUARD_SRC=${STAGING_GUARD_SRC}"
info "SKIP_UPLOADS=${SKIP_UPLOADS} ANONYMIZE_CUSTOMERS=${ANONYMIZE_CUSTOMERS}"

# -----------------------------------------------------------------------------
# Step 0: Install azom-staging-guard.php MU-plugin BEFORE DB import
#         Ensures mail sink, webhook blocking, gateway allowlist, and noindex
#         are already armed before production DB data touches staging.
# -----------------------------------------------------------------------------
log "Step 0: Install azom-staging-guard.php into staging mu-plugins (pre-import)"

MU_PLUGINS_DIR="${STAGING_WP_PATH}/wp-content/mu-plugins"
MU_GUARD_DST="${MU_PLUGINS_DIR}/azom-staging-guard.php"
run_or_plan mkdir -p "$MU_PLUGINS_DIR"
run_or_plan chmod 0755 "$MU_PLUGINS_DIR"
if [[ "$MODE" == "execute" && -f "$MU_GUARD_DST" ]] && cmp -s "$STAGING_GUARD_SRC" "$MU_GUARD_DST"; then
  info "azom-staging-guard.php is already identical at ${MU_GUARD_DST} (skipping overwrite)"
else
  run_or_plan install -m 0644 "$STAGING_GUARD_SRC" "$MU_GUARD_DST"
fi

# -----------------------------------------------------------------------------
# Step 1: Consistent DB dump from production -> isolated staging DB
#         Scope umask 077 strictly to temp dump creation; restore umask 022 after.
# -----------------------------------------------------------------------------
log "Step 1: Export production DB (--single-transaction --quick) and import into staging DB"

if [[ "$MODE" == "execute" ]]; then
  umask 077
  TEMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/azom-staging-sync.XXXXXX")"
  chmod 700 "$TEMP_DIR"
  DUMP_FILE="${TEMP_DIR}/prod-export.sql"
  touch "$DUMP_FILE"
  chmod 600 "$DUMP_FILE"

  if [[ "$SYNC_MODE" == "local" ]]; then
    "$WP_CLI_BIN" --path="$PROD_WP_PATH" --skip-plugins --skip-themes db export "$DUMP_FILE" --single-transaction --quick
  else
    # shellcheck disable=SC2029
    ssh -o BatchMode=yes -- "$PROD_SSH_TARGET" \
      "wp --path=$(printf '%q' "$PROD_WP_PATH") --skip-plugins --skip-themes db export - --single-transaction --quick" \
      > "$DUMP_FILE"
  fi
  umask 022

  [[ -s "$DUMP_FILE" ]] || die "Database dump file is empty; aborting before mutating staging"
  "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes db import "$DUMP_FILE"
else
  if [[ "$SYNC_MODE" == "local" ]]; then
    info "[DRY-RUN] ${WP_CLI_BIN} --path=${PROD_WP_PATH} --skip-plugins --skip-themes db export <temp-sql-dump:0600> --single-transaction --quick"
  else
    info "[DRY-RUN] ssh -o BatchMode=yes ${PROD_SSH_TARGET} \"wp --path=${PROD_WP_PATH} --skip-plugins --skip-themes db export - --single-transaction --quick\" > <temp-sql-dump:0600>"
  fi
  info "[DRY-RUN] ${WP_CLI_BIN} --path=${STAGING_WP_PATH} --skip-plugins --skip-themes db import <temp-sql-dump:0600>"
fi

# -----------------------------------------------------------------------------
# Step 2: Immediate post-import DB hardening & URL rewrite (BEFORE rsync & guard)
#         Running DB hardening right after import guarantees a mid-sync rsync
#         failure can NEVER leave an unhardened production DB on staging, and
#         updating blog_public in SQL before installing azom-staging-guard.php
#         prevents pre_option_blog_public from suppressing the SQL UPDATE.
# -----------------------------------------------------------------------------
log "Step 2: Immediate DB hardening & serialized-safe URL rewrite (${PROD_URL} -> ${STAGING_URL})"

# 2a. Discourage search engine indexing directly in wp_options + via WP-CLI
# shellcheck disable=SC2016
# Shared fail-closed SQL helper closures embedded into every wp eval block
# shellcheck disable=SC2016
WP_SQL_HELPERS_PHP='
global $wpdb;
$exec_or_fail = function($sql, $label) use ($wpdb) {
  $wpdb->last_error = "";
  $res = $wpdb->query($sql);
  if ($res === false || $wpdb->last_error !== "") {
    fwrite(STDERR, "ANON_SQL_FAILED ({$label}): " . $wpdb->last_error . "\n");
    exit(1);
  }
  return $res;
};
$table_exists_or_fail = function($table, $label) use ($wpdb) {
  $wpdb->last_error = "";
  $found = $wpdb->get_var($wpdb->prepare("SHOW TABLES LIKE %s", $table));
  if ($wpdb->last_error !== "") {
    fwrite(STDERR, "WP_TABLE_CHECK_FAILED ({$label}): " . $wpdb->last_error . "\n");
    exit(1);
  }
  return $found === $table;
};
$count_or_fail = function($sql, $label) use ($wpdb) {
  $wpdb->last_error = "";
  $val = $wpdb->get_var($sql);
  if ($val === null || $wpdb->last_error !== "" || !is_numeric($val)) {
    fwrite(STDERR, "WP_VERIFY_SQL_FAILED ({$label}): " . ($wpdb->last_error !== "" ? $wpdb->last_error : "null_or_non_numeric") . "\n");
    exit(1);
  }
  return (int) $val;
};
$col_or_fail = function($sql, $label) use ($wpdb) {
  $wpdb->last_error = "";
  $vals = $wpdb->get_col($sql);
  if (!is_array($vals) || $wpdb->last_error !== "") {
    fwrite(STDERR, "WP_COL_SQL_FAILED ({$label}): " . $wpdb->last_error . "\n");
    exit(1);
  }
  return $vals;
};
'

# 2a. Immediately disable search-engine indexing via SQL + option update (before MU-plugin is present)
info "Setting blog_public=0 in staging database"
# shellcheck disable=SC2016
BLOG_PUBLIC_SQL_PHP="${WP_SQL_HELPERS_PHP}"'$exec_or_fail($wpdb->prepare("UPDATE {$wpdb->options} SET option_value = %s WHERE option_name = %s", "0", "blog_public"), "blog_public");'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$BLOG_PUBLIC_SQL_PHP"
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes option update blog_public 0

# Resolve DB table prefix
if [[ "$MODE" == "execute" ]]; then
  TABLE_PREFIX="$("$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes db prefix)"
else
  TABLE_PREFIX="<prefix>"
fi

# 2b. Wipe copied production Application Passwords, WooCommerce REST API keys, and Bridge nonces
info "Deleting copied production _application_passwords usermeta"
# shellcheck disable=SC2016
APP_PASS_PHP="${WP_SQL_HELPERS_PHP}"'$exec_or_fail($wpdb->prepare("DELETE FROM {$wpdb->usermeta} WHERE meta_key = %s", "_application_passwords"), "application_passwords");'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$APP_PASS_PHP"

info "Wiping copied production WooCommerce REST keys in ${TABLE_PREFIX}woocommerce_api_keys if present"
# shellcheck disable=SC2016
WOO_API_KEYS_PHP="${WP_SQL_HELPERS_PHP}"'$t = $wpdb->prefix . "woocommerce_api_keys"; if ($table_exists_or_fail($t, "woocommerce_api_keys")) { $exec_or_fail("DELETE FROM `{$t}`", "woocommerce_api_keys"); }'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$WOO_API_KEYS_PHP"

info "Truncating ${TABLE_PREFIX}azom_ops_nonces if present"
# shellcheck disable=SC2016
NONCES_PHP="${WP_SQL_HELPERS_PHP}"'$t = $wpdb->prefix . "azom_ops_nonces"; if ($table_exists_or_fail($t, "azom_ops_nonces")) { $exec_or_fail("TRUNCATE TABLE `{$t}`", "azom_ops_nonces"); }'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$NONCES_PHP"

# 2c. Pause all WooCommerce webhooks
info "Pausing all rows in ${TABLE_PREFIX}wc_webhooks"
# shellcheck disable=SC2016
WEBHOOKS_PHP="${WP_SQL_HELPERS_PHP}"'$t = $wpdb->prefix . "wc_webhooks"; if ($table_exists_or_fail($t, "wc_webhooks")) { $exec_or_fail($wpdb->prepare("UPDATE `{$t}` SET status = %s", "paused"), "wc_webhooks"); }'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$WEBHOOKS_PHP"

# 2d. Clear ALL Action Scheduler jobs from production + clear WP cron and transients
info "Clearing all production actions in ${TABLE_PREFIX}actionscheduler_actions and WP cron/transients"
# shellcheck disable=SC2016
AS_PHP="${WP_SQL_HELPERS_PHP}"'$t = $wpdb->prefix . "actionscheduler_actions"; if ($table_exists_or_fail($t, "actionscheduler_actions")) { $exec_or_fail("DELETE FROM `{$t}`", "actionscheduler_actions"); }
$lt = $wpdb->prefix . "actionscheduler_logs"; if ($table_exists_or_fail($lt, "actionscheduler_logs")) { $exec_or_fail("DELETE FROM `{$lt}`", "actionscheduler_logs"); }
$exec_or_fail($wpdb->prepare("UPDATE {$wpdb->options} SET option_value = %s WHERE option_name = %s", "a:0:{}", "cron"), "wp_cron_clear");
$exec_or_fail($wpdb->prepare("DELETE FROM {$wpdb->options} WHERE option_name LIKE %s OR option_name LIKE %s", "\\_transient\\_%", "\\_site\\_transient\\_%"), "wp_transients_clear");'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$AS_PHP"

# 2e-pre. Fail-closed verification of post-import hardening operations
info "Verifying post-import hardening operations (blog_public, keys, nonces, webhooks, action scheduler)"
# shellcheck disable=SC2016
VERIFY_HARDENING_PHP="${WP_SQL_HELPERS_PHP}"'
$failures = array();
$bp_ok = $count_or_fail($wpdb->prepare("SELECT COUNT(*) FROM {$wpdb->options} WHERE option_name = %s AND option_value = %s", "blog_public", "0"), "verify_blog_public");
if ($bp_ok < 1) { $failures[] = "blog_public_not_zero"; }
$app_cnt = $count_or_fail($wpdb->prepare("SELECT COUNT(*) FROM {$wpdb->usermeta} WHERE meta_key = %s", "_application_passwords"), "verify_application_passwords");
if ($app_cnt > 0) { $failures[] = "_application_passwords:{$app_cnt}"; }
$keys_tbl = $wpdb->prefix . "woocommerce_api_keys";
if ($table_exists_or_fail($keys_tbl, "verify_woo_keys")) {
  $k_cnt = $count_or_fail("SELECT COUNT(*) FROM `{$keys_tbl}`", "verify_woo_keys");
  if ($k_cnt > 0) { $failures[] = "woocommerce_api_keys:{$k_cnt}"; }
}
$nonces_tbl = $wpdb->prefix . "azom_ops_nonces";
if ($table_exists_or_fail($nonces_tbl, "verify_nonces")) {
  $n_cnt = $count_or_fail("SELECT COUNT(*) FROM `{$nonces_tbl}`", "verify_nonces");
  if ($n_cnt > 0) { $failures[] = "azom_ops_nonces:{$n_cnt}"; }
}
$wh_tbl = $wpdb->prefix . "wc_webhooks";
if ($table_exists_or_fail($wh_tbl, "verify_webhooks")) {
  $w_cnt = $count_or_fail($wpdb->prepare("SELECT COUNT(*) FROM `{$wh_tbl}` WHERE status != %s", "paused"), "verify_webhooks");
  if ($w_cnt > 0) { $failures[] = "wc_webhooks_unpaused:{$w_cnt}"; }
}
$as_tbl = $wpdb->prefix . "actionscheduler_actions";
if ($table_exists_or_fail($as_tbl, "verify_actionscheduler")) {
  $a_cnt = $count_or_fail("SELECT COUNT(*) FROM `{$as_tbl}`", "verify_actionscheduler");
  if ($a_cnt > 0) { $failures[] = "actionscheduler_actions:{$a_cnt}"; }
}
if (!empty($failures)) {
  fwrite(STDERR, "HARDENING_VERIFICATION_FAILED: " . implode(", ", $failures) . "\n");
  exit(1);
}
'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$VERIFY_HARDENING_PHP"

# 2e. Disarm all Nordic & WooCommerce payment gateways and recursively scrub live credentials
info "Disarming payment gateways (testmode/sandbox/developermode=yes, enabled=no) and scrubbing live API secrets"
# shellcheck disable=SC2016
GATEWAYS_PHP='
global $wpdb;
$gateways = array(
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
$discovered_opts = $wpdb->get_col($wpdb->prepare(
  "SELECT option_name FROM {$wpdb->options} WHERE option_name LIKE %s OR option_name LIKE %s",
  "woocommerce\\_%\\_settings",
  "woocommerce-%-settings"
));
if (is_array($discovered_opts)) {
  foreach ($discovered_opts as $dopt) {
    if (is_string($dopt) && $dopt !== "" && !in_array($dopt, $gateways, true)) {
      $gateways[] = $dopt;
    }
  }
}
$safe_offline = array("woocommerce_cod_settings", "woocommerce_bacs_settings", "woocommerce_cheque_settings");
$secret_key_re = "/(?:secret|password|passwd|private_key|api_key|subscription_key|access_token|bearer_token|client_secret|webhook_secret|shared_secret|checkout_key|live_.*key|live_.*secret|live_.*token|live_.*password|merchant_id|signing_key|auth_token)/i";
$scrub_recursive = null;
$scrub_recursive = function($data) use (&$scrub_recursive, $secret_key_re) {
  if (!is_array($data)) {
    return $data;
  }
  foreach ($data as $k => $v) {
    if (is_array($v)) {
      $data[$k] = $scrub_recursive($v);
      continue;
    }
    if (is_string($k) && is_string($v) && $v !== "") {
      if (preg_match("/^(?:test|sandbox|developer)/i", $k) === 1) {
        continue;
      }
      if (preg_match($secret_key_re, $k) === 1) {
        $data[$k] = "";
      }
    }
  }
  return $data;
};
foreach ($gateways as $opt) {
  $val = get_option($opt, null);
  if (!is_array($val)) {
    continue;
  }
  $is_offline = in_array($opt, $safe_offline, true);
  $looks_like_gw = !$is_offline && (
    preg_match("/^woocommerce_(?:stripe|kco|klarna|vipps|svea|paypal|ppcp|dibs|nets|woocommerce_payments|mobilepay|quickpay|pensopay|altapay|bambora|anyday|viabill|mollie|adyen|walley|swish|trustly|payson)/i", $opt) === 1
    || strpos($opt, "-ppcp-") !== false
    || array_key_exists("testmode", $val)
    || array_key_exists("sandbox", $val)
    || array_key_exists("sandbox_on", $val)
    || array_key_exists("developermode", $val)
  );
  if ($looks_like_gw) {
    $val["enabled"] = "no";
    $val["testmode"] = "yes";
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
  $val = $scrub_recursive($val);
  update_option($opt, $val);
}
'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$GATEWAYS_PHP"

# 2f. Fail-closed GDPR customer/order/comment/token PII anonymization on staging BEFORE search-replace (default ON)
if [[ "$ANONYMIZE_CUSTOMERS" -eq 1 ]]; then
  info "Anonymizing non-admin customer users, orders, metadata, tokens, downloads, sessions, lookup tables, and comments (default ON)"
  # shellcheck disable=SC2016
  ANON_PHP="${WP_SQL_HELPERS_PHP}"'
$cap_key = $wpdb->prefix . "capabilities";
$cap_rows = $wpdb->get_results($wpdb->prepare(
  "SELECT user_id, meta_value FROM {$wpdb->usermeta} WHERE meta_key = %s",
  $cap_key
));
$admin_ids = array();
if (is_array($cap_rows)) {
  foreach ($cap_rows as $cr) {
    $uid = (int) ($cr->user_id ?? 0);
    if ($uid <= 0) { continue; }
    $mv = $cr->meta_value ?? "";
    $caps = function_exists("maybe_unserialize") ? maybe_unserialize($mv) : @unserialize((string) $mv, array("allowed_classes" => false));
    if (is_array($caps) && !empty($caps["administrator"])) {
      $admin_ids[] = $uid;
    }
  }
}
$admin_ids = array_values(array_unique($admin_ids));
$non_admin_user_where = empty($admin_ids) ? "1=1" : "ID NOT IN (" . implode(",", $admin_ids) . ")";
$non_admin_uid_where = empty($admin_ids) ? "1=1" : "user_id NOT IN (" . implode(",", $admin_ids) . ")";
$non_admin_lookup_where = empty($admin_ids) ? "1=1" : "(user_id IS NULL OR user_id = 0 OR user_id NOT IN (" . implode(",", $admin_ids) . "))";
$non_admin_comment_where = empty($admin_ids) ? "1=1" : "(user_id IS NULL OR user_id = 0 OR user_id NOT IN (" . implode(",", $admin_ids) . ") OR comment_type = '\''order_note'\'')";
$disabled_pass = "!DISABLED_STAGING_" . bin2hex(random_bytes(16));
$exec_or_fail($wpdb->prepare(
  "UPDATE {$wpdb->users} SET user_login = CONCAT(%s, ID), user_pass = %s, user_email = CONCAT(%s, ID, %s), display_name = CONCAT(%s, ID), user_nicename = CONCAT(%s, ID), user_url = %s WHERE {$non_admin_user_where}",
  "staging-user-", $disabled_pass, "staging-user-", "@staging.invalid", "Staging User ", "staging-user-", ""
), "wp_users");
$exec_or_fail($wpdb->prepare(
  "DELETE FROM {$wpdb->usermeta} WHERE meta_key = %s OR meta_key LIKE %s OR meta_key = %s",
  "session_tokens", "_woocommerce_persistent_cart_%", "community-events-location"
), "usermeta_sessions");
$pii_keys = array("first_name","last_name","nickname","billing_first_name","billing_last_name","billing_email","billing_phone","billing_address_1","billing_address_2","billing_company","billing_city","billing_postcode","billing_state","shipping_first_name","shipping_last_name","shipping_address_1","shipping_address_2","shipping_company","shipping_city","shipping_postcode","shipping_state");
foreach ($pii_keys as $k) {
  $exec_or_fail($wpdb->prepare(
    "UPDATE {$wpdb->usermeta} SET meta_value = %s WHERE {$non_admin_uid_where} AND meta_key = %s",
    "REDACTED", $k
  ), "usermeta_" . $k);
}
$exec_or_fail($wpdb->prepare(
  "UPDATE {$wpdb->usermeta} SET meta_value = %s WHERE {$non_admin_uid_where} AND meta_key NOT IN (%s, %s) AND (meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key = %s)",
  "REDACTED", $cap_key, $wpdb->prefix . "user_level", "%billing%", "%shipping%", "%phone%", "%email%", "%address%", "%company%", "%token%", "description"
), "usermeta_patterns");
$lookup_tbl = $wpdb->prefix . "wc_customer_lookup";
if ($table_exists_or_fail($lookup_tbl, "wc_customer_lookup")) {
  $exec_or_fail($wpdb->prepare(
    "UPDATE `{$lookup_tbl}` SET username = CONCAT(%s, customer_id), first_name = %s, last_name = %s, email = CONCAT(%s, customer_id, %s), city = %s, postcode = %s, state = %s WHERE {$non_admin_lookup_where}",
    "staging-cust-", "Staging", "Customer", "cust-", "@staging.invalid", "REDACTED", "0000", ""
  ), "wc_customer_lookup");
}
$addr_tbl = $wpdb->prefix . "wc_order_addresses";
if ($table_exists_or_fail($addr_tbl, "wc_order_addresses")) {
  $exec_or_fail($wpdb->prepare(
    "UPDATE `{$addr_tbl}` SET first_name = %s, last_name = %s, company = %s, address_1 = %s, address_2 = %s, city = %s, postcode = %s, state = %s, email = CONCAT(%s, order_id, %s), phone = %s",
    "Staging", "Customer", "", "REDACTED", "", "REDACTED", "0000", "", "order-", "@staging.invalid", ""
  ), "wc_order_addresses");
}
$ord_tbl = $wpdb->prefix . "wc_orders";
if ($table_exists_or_fail($ord_tbl, "wc_orders")) {
  $exec_or_fail($wpdb->prepare(
    "UPDATE `{$ord_tbl}` SET billing_email = CONCAT(%s, id, %s), ip_address = %s, user_agent = %s, customer_note = %s",
    "order-", "@staging.invalid", "0.0.0.0", "REDACTED", ""
  ), "wc_orders");
}
$ord_meta_tbl = $wpdb->prefix . "wc_orders_meta";
if ($table_exists_or_fail($ord_meta_tbl, "wc_orders_meta")) {
  $ord_pii_keys = array("_billing_first_name","_billing_last_name","_billing_email","_billing_phone","_billing_address_1","_billing_address_2","_billing_company","_billing_city","_billing_postcode","_billing_state","_shipping_first_name","_shipping_last_name","_shipping_address_1","_shipping_address_2","_shipping_company","_shipping_city","_shipping_postcode","_shipping_state","_customer_ip_address","_customer_user_agent");
  foreach ($ord_pii_keys as $omk) {
    $exec_or_fail($wpdb->prepare(
      "UPDATE `{$ord_meta_tbl}` SET meta_value = %s WHERE meta_key = %s",
      "REDACTED", $omk
    ), "wc_orders_meta_" . $omk);
  }
  $exec_or_fail($wpdb->prepare(
    "UPDATE `{$ord_meta_tbl}` SET meta_value = %s WHERE meta_key NOT IN (%s,%s,%s,%s) AND (meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s)",
    "REDACTED", "_billing_interval", "_billing_period", "_shipping_total", "_shipping_tax", "%billing%", "%shipping%", "%email%", "%phone%", "%address%", "%customer_ip%", "%user_agent%", "%personal_id%"
  ), "wc_orders_meta_patterns");
}
$exec_or_fail($wpdb->prepare(
  "UPDATE {$wpdb->posts} SET post_excerpt = %s WHERE post_type IN (%s, %s, %s)",
  "", "shop_order", "shop_order_refund", "shop_subscription"
), "wp_posts_post_excerpt");
$exec_or_fail($wpdb->prepare(
  "UPDATE {$wpdb->comments} SET comment_author = %s, comment_author_email = CONCAT(%s, comment_ID, %s), comment_author_url = %s, comment_author_IP = %s, comment_content = %s WHERE {$non_admin_comment_where}",
  "Staging Reviewer", "comment-", "@staging.invalid", "", "0.0.0.0", "REDACTED"
), "wp_comments");
if (!empty($wpdb->commentmeta)) {
  $exec_or_fail($wpdb->prepare(
    "DELETE cm FROM {$wpdb->commentmeta} cm LEFT JOIN {$wpdb->comments} c ON c.comment_ID = cm.comment_id WHERE c.comment_ID IS NULL OR {$non_admin_comment_where}",
    ""
  ), "wp_commentmeta_purge");
}
$oim_tbl = $wpdb->prefix . "woocommerce_order_itemmeta";
if ($table_exists_or_fail($oim_tbl, "woocommerce_order_itemmeta")) {
  $exec_or_fail($wpdb->prepare(
    "UPDATE `{$oim_tbl}` SET meta_value = %s WHERE meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s",
    "REDACTED", "%email%", "%phone%", "%address%", "%customer%", "%personal_id%"
  ), "woocommerce_order_itemmeta");
}
$dl_tbl = $wpdb->prefix . "woocommerce_downloadable_product_permissions";
if ($table_exists_or_fail($dl_tbl, "woocommerce_downloadable_product_permissions")) {
  $exec_or_fail($wpdb->prepare(
    "UPDATE `{$dl_tbl}` SET user_email = CONCAT(%s, permission_id, %s), user_id = 0",
    "dl-", "@staging.invalid"
  ), "woocommerce_downloadable_product_permissions");
}
$legacy_keys = array("_billing_first_name","_billing_last_name","_billing_email","_billing_phone","_billing_address_1","_billing_address_2","_billing_company","_billing_city","_billing_postcode","_billing_state","_shipping_first_name","_shipping_last_name","_shipping_address_1","_shipping_address_2","_shipping_company","_shipping_city","_shipping_postcode","_shipping_state","_customer_ip_address","_customer_user_agent");
foreach ($legacy_keys as $lk) {
  $exec_or_fail($wpdb->prepare(
    "UPDATE {$wpdb->postmeta} SET meta_value = %s WHERE meta_key = %s",
    "REDACTED", $lk
  ), "wp_postmeta_" . $lk);
}
$exec_or_fail($wpdb->prepare(
  "UPDATE {$wpdb->postmeta} SET meta_value = %s WHERE meta_key NOT IN (%s,%s,%s,%s,%s,%s) AND (meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s OR meta_key LIKE %s)",
  "REDACTED", "_order_shipping", "_order_shipping_tax", "_cart_discount", "_cart_discount_tax", "_prices_include_tax", "_shipping_method", "%billing%", "%shipping%", "%email%", "%phone%", "%address%", "%customer_ip%", "%user_agent%"
), "wp_postmeta_patterns");
$sess_tbl = $wpdb->prefix . "woocommerce_sessions";
if ($table_exists_or_fail($sess_tbl, "woocommerce_sessions")) {
  $exec_or_fail("TRUNCATE TABLE `{$sess_tbl}`", "woocommerce_sessions");
}
foreach (array("woocommerce_payment_tokenmeta", "woocommerce_payment_tokens", "wpforms_entries", "wpforms_entry_fields", "gf_entry", "gf_entry_meta", "cf7dbplugin_submits", "woocommerce_log", "actionscheduler_logs") as $plugin_tbl_suffix) {
  $ptbl = $wpdb->prefix . $plugin_tbl_suffix;
  if ($table_exists_or_fail($ptbl, "plugin_" . $plugin_tbl_suffix)) {
    $exec_or_fail("DELETE FROM `{$ptbl}`", "plugin_" . $plugin_tbl_suffix);
  }
}
'
  run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$ANON_PHP"

  # 2h. Mandatory post-anonymization PII verification (fail closed before sync proceeds)
  info "Verifying staging PII anonymization after import"
  # shellcheck disable=SC2016
  VERIFY_ANON_PHP="${WP_SQL_HELPERS_PHP}"'
$cap_key = $wpdb->prefix . "capabilities";
$cap_rows = $wpdb->get_results($wpdb->prepare(
  "SELECT user_id, meta_value FROM {$wpdb->usermeta} WHERE meta_key = %s",
  $cap_key
));
$admin_ids = array();
if (is_array($cap_rows)) {
  foreach ($cap_rows as $cr) {
    $uid = (int) ($cr->user_id ?? 0);
    if ($uid <= 0) { continue; }
    $mv = $cr->meta_value ?? "";
    $caps = function_exists("maybe_unserialize") ? maybe_unserialize($mv) : @unserialize((string) $mv, array("allowed_classes" => false));
    if (is_array($caps) && !empty($caps["administrator"])) {
      $admin_ids[] = $uid;
    }
  }
}
$admin_ids = array_values(array_unique($admin_ids));
$non_admin_user_where = empty($admin_ids) ? "1=1" : "ID NOT IN (" . implode(",", $admin_ids) . ")";
$non_admin_uid_where = empty($admin_ids) ? "1=1" : "user_id NOT IN (" . implode(",", $admin_ids) . ")";
$non_admin_lookup_where = empty($admin_ids) ? "1=1" : "(user_id IS NULL OR user_id = 0 OR user_id NOT IN (" . implode(",", $admin_ids) . "))";
$non_admin_comment_where = empty($admin_ids) ? "1=1" : "(user_id IS NULL OR user_id = 0 OR user_id NOT IN (" . implode(",", $admin_ids) . ") OR comment_type = '\''order_note'\'')";
$violations = array();
$cnt_users = $count_or_fail($wpdb->prepare(
  "SELECT COUNT(*) FROM {$wpdb->users} WHERE {$non_admin_user_where} AND user_email NOT LIKE %s",
  "%@staging.invalid"
), "verify_wp_users");
if ($cnt_users > 0) { $violations[] = "wp_users:{$cnt_users}"; }
$cnt_sess_tokens = $count_or_fail($wpdb->prepare(
  "SELECT COUNT(*) FROM {$wpdb->usermeta} WHERE meta_key = %s OR meta_key LIKE %s",
  "session_tokens", "_woocommerce_persistent_cart_%"
), "verify_usermeta_sessions");
if ($cnt_sess_tokens > 0) { $violations[] = "wp_usermeta_sessions:{$cnt_sess_tokens}"; }
$cnt_umeta = $count_or_fail($wpdb->prepare(
  "SELECT COUNT(*) FROM {$wpdb->usermeta} WHERE {$non_admin_uid_where} AND meta_key IN (%s,%s,%s,%s) AND meta_value IS NOT NULL AND meta_value != %s AND meta_value != %s",
  "first_name", "last_name", "billing_email", "billing_phone", "", "REDACTED"
), "verify_wp_usermeta");
if ($cnt_umeta > 0) { $violations[] = "wp_usermeta_pii:{$cnt_umeta}"; }
$cnt_excerpts = $count_or_fail($wpdb->prepare(
  "SELECT COUNT(*) FROM {$wpdb->posts} WHERE post_type IN (%s,%s,%s) AND post_excerpt IS NOT NULL AND post_excerpt != %s",
  "shop_order", "shop_order_refund", "shop_subscription", ""
), "verify_wp_posts_excerpt");
if ($cnt_excerpts > 0) { $violations[] = "wp_posts_excerpt:{$cnt_excerpts}"; }
$cnt_pm = $count_or_fail($wpdb->prepare(
  "SELECT COUNT(*) FROM {$wpdb->postmeta} WHERE meta_key IN (%s,%s,%s,%s,%s) AND meta_value IS NOT NULL AND meta_value != %s AND meta_value != %s",
  "_billing_email", "_billing_phone", "_billing_first_name", "_billing_last_name", "_customer_ip_address", "", "REDACTED"
), "verify_wp_postmeta");
if ($cnt_pm > 0) { $violations[] = "wp_postmeta:{$cnt_pm}"; }
$ord_tbl = $wpdb->prefix . "wc_orders";
if ($table_exists_or_fail($ord_tbl, "verify_wc_orders_exists")) {
  $cnt_ord = $count_or_fail($wpdb->prepare(
    "SELECT COUNT(*) FROM `{$ord_tbl}` WHERE (billing_email IS NOT NULL AND billing_email != %s AND billing_email NOT LIKE %s) OR (customer_note IS NOT NULL AND customer_note != %s) OR (ip_address IS NOT NULL AND ip_address != %s AND ip_address != %s)",
    "", "%@staging.invalid", "", "", "0.0.0.0"
  ), "verify_wc_orders");
  if ($cnt_ord > 0) { $violations[] = "wc_orders:{$cnt_ord}"; }
}
$addr_tbl = $wpdb->prefix . "wc_order_addresses";
if ($table_exists_or_fail($addr_tbl, "verify_wc_order_addresses_exists")) {
  $cnt_addr = $count_or_fail($wpdb->prepare(
    "SELECT COUNT(*) FROM `{$addr_tbl}` WHERE (email IS NOT NULL AND email != %s AND email NOT LIKE %s) OR (phone IS NOT NULL AND phone != %s AND phone != %s)",
    "", "%@staging.invalid", "", "REDACTED"
  ), "verify_wc_order_addresses");
  if ($cnt_addr > 0) { $violations[] = "wc_order_addresses:{$cnt_addr}"; }
}
$ord_meta_tbl = $wpdb->prefix . "wc_orders_meta";
if ($table_exists_or_fail($ord_meta_tbl, "verify_wc_orders_meta_exists")) {
  $cnt_om = $count_or_fail($wpdb->prepare(
    "SELECT COUNT(*) FROM `{$ord_meta_tbl}` WHERE meta_key IN (%s,%s,%s) AND meta_value IS NOT NULL AND meta_value != %s AND meta_value != %s",
    "_billing_email", "_billing_phone", "_customer_ip_address", "", "REDACTED"
  ), "verify_wc_orders_meta");
  if ($cnt_om > 0) { $violations[] = "wc_orders_meta:{$cnt_om}"; }
}
$lookup_tbl = $wpdb->prefix . "wc_customer_lookup";
if ($table_exists_or_fail($lookup_tbl, "verify_wc_customer_lookup_exists")) {
  $cnt_lk = $count_or_fail($wpdb->prepare(
    "SELECT COUNT(*) FROM `{$lookup_tbl}` WHERE ({$non_admin_lookup_where}) AND email IS NOT NULL AND email != %s AND email NOT LIKE %s",
    "", "%@staging.invalid"
  ), "verify_wc_customer_lookup");
  if ($cnt_lk > 0) { $violations[] = "wc_customer_lookup:{$cnt_lk}"; }
}
$cnt_notes = $count_or_fail($wpdb->prepare(
  "SELECT COUNT(*) FROM {$wpdb->comments} WHERE ({$non_admin_comment_where}) AND ((comment_content IS NOT NULL AND comment_content != %s AND comment_content != %s) OR (comment_author_email IS NOT NULL AND comment_author_email != %s AND comment_author_email NOT LIKE %s))",
  "", "REDACTED", "", "%@staging.invalid"
), "verify_wp_comments");
if ($cnt_notes > 0) { $violations[] = "wp_comments:{$cnt_notes}"; }
$sess_tbl = $wpdb->prefix . "woocommerce_sessions";
if ($table_exists_or_fail($sess_tbl, "verify_wc_sessions_exists")) {
  $cnt_sess = $count_or_fail("SELECT COUNT(*) FROM `{$sess_tbl}`", "verify_wc_sessions");
  if ($cnt_sess > 0) { $violations[] = "woocommerce_sessions:{$cnt_sess}"; }
}
$ptok_tbl = $wpdb->prefix . "woocommerce_payment_tokens";
if ($table_exists_or_fail($ptok_tbl, "verify_wc_payment_tokens_exists")) {
  $cnt_ptok = $count_or_fail("SELECT COUNT(*) FROM `{$ptok_tbl}`", "verify_wc_payment_tokens");
  if ($cnt_ptok > 0) { $violations[] = "woocommerce_payment_tokens:{$cnt_ptok}"; }
}
$dl_tbl = $wpdb->prefix . "woocommerce_downloadable_product_permissions";
if ($table_exists_or_fail($dl_tbl, "verify_wc_dl_perms_exists")) {
  $cnt_dl = $count_or_fail($wpdb->prepare(
    "SELECT COUNT(*) FROM `{$dl_tbl}` WHERE user_email IS NOT NULL AND user_email != %s AND user_email NOT LIKE %s",
    "", "%@staging.invalid"
  ), "verify_wc_dl_perms");
  if ($cnt_dl > 0) { $violations[] = "woocommerce_downloadable_product_permissions:{$cnt_dl}"; }
}
if (!empty($wpdb->dbname)) {
  $extra_cols = $wpdb->get_results($wpdb->prepare(
    "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME LIKE %s AND COLUMN_NAME IN (%s,%s,%s,%s)",
    $wpdb->dbname, $wpdb->prefix . "%", "billing_email", "customer_email", "user_email", "guest_email"
  ));
  if ($wpdb->last_error !== "") {
    fwrite(STDERR, "WP_SCHEMA_SCAN_FAILED: " . $wpdb->last_error . "\n");
    exit(1);
  }
  $known_tbls = array(
    $wpdb->users,
    $wpdb->prefix . "wc_orders",
    $wpdb->prefix . "wc_order_addresses",
    $wpdb->prefix . "wc_customer_lookup",
    $wpdb->comments,
    $wpdb->prefix . "woocommerce_downloadable_product_permissions",
  );
  if (is_array($extra_cols)) {
    foreach ($extra_cols as $col_info) {
      $et = (string) $col_info->TABLE_NAME;
      $ec = (string) $col_info->COLUMN_NAME;
      if (in_array($et, $known_tbls, true)) { continue; }
      if (preg_match("/^[A-Za-z0-9_]+$/", $et) !== 1 || preg_match("/^[A-Za-z0-9_]+$/", $ec) !== 1) {
        $violations[] = "invalid_identifier:" . preg_replace("/[^A-Za-z0-9_.-]/", "", $et . "." . $ec);
        continue;
      }
      $cnt_ext = $count_or_fail($wpdb->prepare(
        "SELECT COUNT(*) FROM `{$et}` WHERE `{$ec}` IS NOT NULL AND `{$ec}` != %s AND `{$ec}` NOT LIKE %s",
        "", "%@staging.invalid"
      ), "verify_plugin_table_" . $et . "_" . $ec);
      if ($cnt_ext > 0) { $violations[] = "{$et}.{$ec}:{$cnt_ext}"; }
    }
  }
}
if (!empty($violations)) {
  fwrite(STDERR, "PII_VERIFICATION_FAILED: " . implode(", ", $violations) . "\n");
  exit(1);
}
'
  run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$VERIFY_ANON_PHP"
fi

# 2g. Serialized-safe URL rewrite (regular URL + Elementor JSON-escaped URL) AFTER anonymization
PROD_URL_JSON="$(json_escape_url "$PROD_URL")"
STAGING_URL_JSON="$(json_escape_url "$STAGING_URL")"

run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes search-replace \
  "$PROD_URL" "$STAGING_URL" --all-tables --precise --skip-columns=guid

run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes search-replace \
  "$PROD_URL_JSON" "$STAGING_URL_JSON" --all-tables --precise --skip-columns=guid

# -----------------------------------------------------------------------------
# Step 3: Verify azom-staging-guard.php MU-plugin integrity post-import
# -----------------------------------------------------------------------------
log "Step 3: Verify azom-staging-guard.php in staging mu-plugins"

run_or_plan mkdir -p "$MU_PLUGINS_DIR"
run_or_plan chmod 0755 "$MU_PLUGINS_DIR"
if [[ "$MODE" == "execute" ]]; then
  cmp -s "$STAGING_GUARD_SRC" "$MU_GUARD_DST" || install -m 0644 "$STAGING_GUARD_SRC" "$MU_GUARD_DST"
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
  info "Skipping wp-content/uploads (--skip-uploads enabled; use proxy fallback to production)"
fi

for subdir in "${SYNC_DIRS[@]}"; do
  DST_DIR="${STAGING_WP_PATH}/wp-content/${subdir}/"
  EXCLUDES=("${CONTENT_RSYNC_EXCLUDES[@]}")
  if [[ "$subdir" == "uploads" ]]; then
    EXCLUDES=("${UPLOAD_RSYNC_EXCLUDES[@]}")
  fi
  if [[ "$SYNC_MODE" == "local" ]]; then
    SRC_DIR="${PROD_WP_PATH}/wp-content/${subdir}/"
    if [[ "$MODE" == "execute" && ! -d "$SRC_DIR" ]]; then
      warn "Source directory missing on prod, skipping: ${SRC_DIR}"
      continue
    fi
    run_or_plan mkdir -p "$DST_DIR"
    run_or_plan chmod 0755 "$DST_DIR"
    run_or_plan rsync -a --delete --protect-args "${EXCLUDES[@]}" "$SRC_DIR" "$DST_DIR"
  else
    REMOTE_SUBDIR="${PROD_WP_PATH}/wp-content/${subdir}"
    if [[ "$MODE" == "execute" ]]; then
      # shellcheck disable=SC2029
      if ! ssh -o BatchMode=yes -- "$PROD_SSH_TARGET" "test -d $(printf '%q' "$REMOTE_SUBDIR")"; then
        warn "Remote source directory missing on prod, skipping: ${PROD_SSH_TARGET}:${REMOTE_SUBDIR}/"
        continue
      fi
    fi
    SRC_DIR="${PROD_SSH_TARGET}:${REMOTE_SUBDIR}/"
    run_or_plan mkdir -p "$DST_DIR"
    run_or_plan chmod 0755 "$DST_DIR"
    run_or_plan rsync -a --delete --protect-args -e "ssh -o BatchMode=yes" "${EXCLUDES[@]}" "$SRC_DIR" "$DST_DIR"
  fi
done

if [[ -n "$BRIDGE_PLUGIN_SRC" ]]; then
  log "Step 4b: Sync azom-ops-bridge from ${BRIDGE_PLUGIN_SRC}"
  BRIDGE_DST="${STAGING_WP_PATH}/wp-content/plugins/azom-ops-bridge/"
  run_or_plan mkdir -p "$BRIDGE_DST"
  run_or_plan chmod 0755 "$BRIDGE_DST"
  run_or_plan rsync -a --delete --protect-args "${BRIDGE_PLUGIN_SRC%/}/" "$BRIDGE_DST"
fi

# -----------------------------------------------------------------------------
# Step 5: Record sync metadata & flush rewrite rules / Elementor CSS / cache
# -----------------------------------------------------------------------------
log "Step 5: Record sync metadata and flush rewrite/CSS/object caches"

# 5a. Record non-secret sync metadata options read by azom-ops-bridge GET /staging/safety
SYNCED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
info "Recording staging sync metadata (azom_staging_synced_at=${SYNCED_AT}, source=${PROD_HOST})"
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes option update azom_staging_synced_at "$SYNCED_AT"
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes option update azom_staging_source_host "$PROD_HOST"
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes option update azom_staging_sync_version "1"
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes option update azom_staging_anonymized "$ANONYMIZE_CUSTOMERS"
if [[ "$ANONYMIZE_CUSTOMERS" -eq 1 ]]; then
  run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes option update azom_staging_anonymized_at "$SYNCED_AT"
fi

# 5b. Flush rewrite rules, Elementor CSS (if installed), and object cache
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" rewrite flush --hard

if [[ "$MODE" == "execute" ]]; then
  if "$WP_CLI_BIN" --path="$STAGING_WP_PATH" plugin is-active elementor >/dev/null 2>&1; then
    "$WP_CLI_BIN" --path="$STAGING_WP_PATH" elementor flush-css || warn "wp elementor flush-css returned non-zero"
  fi
else
  info "[DRY-RUN] if elementor active: ${WP_CLI_BIN} --path=${STAGING_WP_PATH} elementor flush-css"
fi

run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" cache flush

if [[ "$MODE" == "dry-run" ]]; then
  log "Dry-run complete. No staging files or database rows were modified. Re-run with --execute to apply."
else
  log "Staging sync and safety hardening complete (${STAGING_URL}, synced_at=${SYNCED_AT})."
fi
