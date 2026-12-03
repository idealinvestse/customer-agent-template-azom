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
#   bash bin/wp-staging-sync.sh --config /etc/azom/staging-sync.env --execute --anonymize-customers
#   bash bin/wp-staging-sync.sh --config /etc/azom/staging-sync.env --execute --skip-uploads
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
ANONYMIZE_CUSTOMERS=0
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
    PROD_TABLE_PREFIX="$(ssh -o BatchMode=yes "$PROD_SSH_TARGET" \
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
    ssh -o BatchMode=yes "$PROD_SSH_TARGET" \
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
BLOG_PUBLIC_SQL_PHP='global $wpdb; $wpdb->query($wpdb->prepare("UPDATE {$wpdb->options} SET option_value = %s WHERE option_name = %s", "0", "blog_public"));'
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
APP_PASS_PHP='global $wpdb; $wpdb->query($wpdb->prepare("DELETE FROM {$wpdb->usermeta} WHERE meta_key = %s", "_application_passwords"));'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$APP_PASS_PHP"

info "Wiping copied production WooCommerce REST keys in ${TABLE_PREFIX}woocommerce_api_keys if present"
# shellcheck disable=SC2016
WOO_API_KEYS_PHP='global $wpdb; $t = $wpdb->prefix . "woocommerce_api_keys"; if ($wpdb->get_var($wpdb->prepare("SHOW TABLES LIKE %s", $t)) === $t) { $wpdb->query("DELETE FROM `{$t}`"); }'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$WOO_API_KEYS_PHP"

info "Truncating ${TABLE_PREFIX}azom_ops_nonces if present"
# shellcheck disable=SC2016
NONCES_PHP='global $wpdb; $t = $wpdb->prefix . "azom_ops_nonces"; if ($wpdb->get_var($wpdb->prepare("SHOW TABLES LIKE %s", $t)) === $t) { $wpdb->query("TRUNCATE TABLE `{$t}`"); }'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$NONCES_PHP"

# 2c. Pause all WooCommerce webhooks
info "Pausing all rows in ${TABLE_PREFIX}wc_webhooks"
# shellcheck disable=SC2016
WEBHOOKS_PHP='global $wpdb; $t = $wpdb->prefix . "wc_webhooks"; if ($wpdb->get_var($wpdb->prepare("SHOW TABLES LIKE %s", $t)) === $t) { $wpdb->query($wpdb->prepare("UPDATE `{$t}` SET status = %s", "paused")); }'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$WEBHOOKS_PHP"

# 2d. Clear pending/in-progress Action Scheduler jobs from production
info "Clearing pending production actions in ${TABLE_PREFIX}actionscheduler_actions"
# shellcheck disable=SC2016
AS_PHP='global $wpdb; $t = $wpdb->prefix . "actionscheduler_actions"; if ($wpdb->get_var($wpdb->prepare("SHOW TABLES LIKE %s", $t)) === $t) { $wpdb->query($wpdb->prepare("DELETE FROM `{$t}` WHERE status IN (%s, %s)", "pending", "in-progress")); }'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$AS_PHP"

# 2e. Disarm all Nordic & WooCommerce payment gateways and scrub live credentials
info "Disarming payment gateways (testmode/sandbox/developermode=yes, enabled=no) and scrubbing live API secrets"
# shellcheck disable=SC2016
GATEWAYS_PHP='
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
$secret_key_re = "/(?:secret|password|passwd|private_key|api_key|subscription_key|access_token|bearer_token|client_secret|webhook_secret|shared_secret|checkout_key|live_.*key|live_.*secret|live_.*token|live_.*password|merchant_id)/i";
foreach ($gateways as $opt) {
  $val = get_option($opt, null);
  if (!is_array($val)) {
    continue;
  }
  $val["enabled"] = "no";
  $val["testmode"] = "yes";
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
}
'
run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$GATEWAYS_PHP"

# 2f. Serialized-safe URL rewrite (regular URL + Elementor JSON-escaped URL)
PROD_URL_JSON="$(json_escape_url "$PROD_URL")"
STAGING_URL_JSON="$(json_escape_url "$STAGING_URL")"

run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes search-replace \
  "$PROD_URL" "$STAGING_URL" --all-tables --precise --skip-columns=guid

run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes search-replace \
  "$PROD_URL_JSON" "$STAGING_URL_JSON" --all-tables --precise --skip-columns=guid

# 2g. Optional GDPR customer/order/comment PII anonymization on staging
if [[ "$ANONYMIZE_CUSTOMERS" -eq 1 ]]; then
  info "Anonymizing non-admin customer users, orders, lookup tables, and comments (--anonymize-customers)"
  # shellcheck disable=SC2016
  ANON_PHP='
global $wpdb;
$cap_key = $wpdb->prefix . "capabilities";
$admin_ids = $wpdb->get_col($wpdb->prepare(
  "SELECT user_id FROM {$wpdb->usermeta} WHERE meta_key = %s AND meta_value LIKE %s",
  $cap_key,
  "%administrator%"
));
$admin_ids = array_map("intval", $admin_ids ?: array());
$not_in = empty($admin_ids) ? "0" : implode(",", $admin_ids);
$disabled_pass = "!DISABLED_STAGING_" . bin2hex(random_bytes(16));
$wpdb->query($wpdb->prepare(
  "UPDATE {$wpdb->users} SET user_login = CONCAT(%s, ID), user_pass = %s, user_email = CONCAT(%s, ID, %s), display_name = CONCAT(%s, ID), user_nicename = CONCAT(%s, ID), user_url = %s WHERE ID NOT IN ({$not_in})",
  "staging-user-", $disabled_pass, "staging-user-", "@staging.invalid", "Staging User ", "staging-user-", ""
));
$pii_keys = array("first_name","last_name","nickname","billing_first_name","billing_last_name","billing_email","billing_phone","billing_address_1","billing_address_2","billing_company","shipping_first_name","shipping_last_name","shipping_address_1","shipping_address_2","shipping_company");
foreach ($pii_keys as $k) {
  $wpdb->query($wpdb->prepare(
    "UPDATE {$wpdb->usermeta} SET meta_value = %s WHERE user_id NOT IN ({$not_in}) AND meta_key = %s",
    "REDACTED", $k
  ));
}
$lookup_tbl = $wpdb->prefix . "wc_customer_lookup";
if ($wpdb->get_var($wpdb->prepare("SHOW TABLES LIKE %s", $lookup_tbl)) === $lookup_tbl) {
  $wpdb->query($wpdb->prepare(
    "UPDATE `{$lookup_tbl}` SET username = CONCAT(%s, customer_id), first_name = %s, last_name = %s, email = CONCAT(%s, customer_id, %s), city = %s, postcode = %s, state = %s WHERE user_id IS NULL OR user_id NOT IN ({$not_in})",
    "staging-cust-", "Staging", "Customer", "cust-", "@staging.invalid", "REDACTED", "0000", ""
  ));
}
$addr_tbl = $wpdb->prefix . "wc_order_addresses";
if ($wpdb->get_var($wpdb->prepare("SHOW TABLES LIKE %s", $addr_tbl)) === $addr_tbl) {
  $wpdb->query($wpdb->prepare(
    "UPDATE `{$addr_tbl}` SET first_name = %s, last_name = %s, company = %s, address_1 = %s, address_2 = %s, email = CONCAT(%s, order_id, %s), phone = %s",
    "Staging", "Customer", "", "REDACTED", "", "order-", "@staging.invalid", ""
  ));
}
$ord_tbl = $wpdb->prefix . "wc_orders";
if ($wpdb->get_var($wpdb->prepare("SHOW TABLES LIKE %s", $ord_tbl)) === $ord_tbl) {
  $wpdb->query($wpdb->prepare(
    "UPDATE `{$ord_tbl}` SET billing_email = CONCAT(%s, id, %s), ip_address = %s, user_agent = %s, customer_note = %s",
    "order-", "@staging.invalid", "0.0.0.0", "REDACTED", ""
  ));
}
$ord_meta_tbl = $wpdb->prefix . "wc_orders_meta";
if ($wpdb->get_var($wpdb->prepare("SHOW TABLES LIKE %s", $ord_meta_tbl)) === $ord_meta_tbl) {
  $ord_pii_keys = array("_billing_first_name","_billing_last_name","_billing_email","_billing_phone","_billing_address_1","_billing_address_2","_billing_company","_shipping_first_name","_shipping_last_name","_shipping_address_1","_shipping_address_2","_shipping_company","_customer_ip_address","_customer_user_agent");
  foreach ($ord_pii_keys as $omk) {
    $wpdb->query($wpdb->prepare(
      "UPDATE `{$ord_meta_tbl}` SET meta_value = %s WHERE meta_key = %s",
      "REDACTED", $omk
    ));
  }
}
$wpdb->query($wpdb->prepare(
  "UPDATE {$wpdb->comments} SET comment_author = %s, comment_author_email = CONCAT(%s, comment_ID, %s), comment_author_url = %s, comment_author_IP = %s WHERE user_id NOT IN ({$not_in}) OR comment_type = %s",
  "Staging Reviewer", "comment-", "@staging.invalid", "", "0.0.0.0", "order_note"
));
$legacy_keys = array("_billing_first_name","_billing_last_name","_billing_email","_billing_phone","_billing_address_1","_billing_address_2","_billing_company","_shipping_first_name","_shipping_last_name","_shipping_address_1","_shipping_address_2","_shipping_company","_customer_ip_address","_customer_user_agent");
foreach ($legacy_keys as $lk) {
  $wpdb->query($wpdb->prepare(
    "UPDATE {$wpdb->postmeta} SET meta_value = %s WHERE meta_key = %s",
    "REDACTED", $lk
  ));
}
'
  run_or_plan "$WP_CLI_BIN" --path="$STAGING_WP_PATH" --skip-plugins --skip-themes eval "$ANON_PHP"
fi

# -----------------------------------------------------------------------------
# Step 3: Install azom-staging-guard.php MU-plugin (umask 022, 0755 dir, 0644 file)
# -----------------------------------------------------------------------------
log "Step 3: Install azom-staging-guard.php into staging mu-plugins"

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
# Step 4: Rsync wp-content assets (anchored exclusions + SSH existence checks)
# -----------------------------------------------------------------------------
log "Step 4: Sync wp-content directories with strict exclusions"

RSYNC_EXCLUDES=(
  --exclude="/azom-ops-vault/"
  --exclude="/cache/"
  --exclude="/w3tc-config/"
  --exclude="/wflogs/"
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
  if [[ "$SYNC_MODE" == "local" ]]; then
    SRC_DIR="${PROD_WP_PATH}/wp-content/${subdir}/"
    if [[ "$MODE" == "execute" && ! -d "$SRC_DIR" ]]; then
      warn "Source directory missing on prod, skipping: ${SRC_DIR}"
      continue
    fi
    run_or_plan mkdir -p "$DST_DIR"
    run_or_plan chmod 0755 "$DST_DIR"
    run_or_plan rsync -a --delete "${RSYNC_EXCLUDES[@]}" "$SRC_DIR" "$DST_DIR"
  else
    REMOTE_SUBDIR="${PROD_WP_PATH}/wp-content/${subdir}"
    if [[ "$MODE" == "execute" ]]; then
      # shellcheck disable=SC2029
      if ! ssh -o BatchMode=yes "$PROD_SSH_TARGET" "test -d $(printf '%q' "$REMOTE_SUBDIR")"; then
        warn "Remote source directory missing on prod, skipping: ${PROD_SSH_TARGET}:${REMOTE_SUBDIR}/"
        continue
      fi
    fi
    SRC_DIR="${PROD_SSH_TARGET}:${REMOTE_SUBDIR}/"
    run_or_plan mkdir -p "$DST_DIR"
    run_or_plan chmod 0755 "$DST_DIR"
    run_or_plan rsync -a --delete -e "ssh -o BatchMode=yes" "${RSYNC_EXCLUDES[@]}" "$SRC_DIR" "$DST_DIR"
  fi
done

if [[ -n "$BRIDGE_PLUGIN_SRC" ]]; then
  log "Step 4b: Sync azom-ops-bridge from ${BRIDGE_PLUGIN_SRC}"
  BRIDGE_DST="${STAGING_WP_PATH}/wp-content/plugins/azom-ops-bridge/"
  run_or_plan mkdir -p "$BRIDGE_DST"
  run_or_plan chmod 0755 "$BRIDGE_DST"
  run_or_plan rsync -a --delete "${BRIDGE_PLUGIN_SRC%/}/" "$BRIDGE_DST"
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
