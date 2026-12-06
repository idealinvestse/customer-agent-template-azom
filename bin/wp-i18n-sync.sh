#!/usr/bin/env bash
# =============================================================================
# Azom Ops — WordPress Bulk i18n Language Pack & Gettext Compiler Helper
#
# Installs WordPress core, plugin, and theme language packs (default da_DK) and
# compiles .po translation catalogs into binary .mo, WP 6.5+ .l10n.php, and
# Jed .json (--no-purge) via WP-CLI. Useful for initial server seeding or
# catalogs larger than the Bridge 512 KiB single-request limit.
#
# Default mode is --dry-run (prints every planned action without mutating).
# Pass --execute explicitly to run against the WordPress installation.
#
# Usage:
#   bash bin/wp-i18n-sync.sh --path /var/www/staging.azom.dk --dry-run
#   bash bin/wp-i18n-sync.sh --path /var/www/staging.azom.dk --locale da_DK --execute
#   bash bin/wp-i18n-sync.sh --config /etc/azom/dk-i18n.env --execute
#   bash bin/wp-i18n-sync.sh --path /var/www/staging.azom.dk --po-dir /var/www/staging.azom.dk/wp-content/languages/loco --execute
#
# Configurable env vars (via process env or --config <env-file>):
#   WP_PATH       (required; e.g. /var/www/staging.azom.dk)
#   LOCALE        (default: da_DK; allowlisted da_DK|nb_NO|sv_SE or valid ll_CC)
#   PO_DIR        (optional; defaults to ${WP_PATH}/wp-content/languages)
#   MAKE_POT_DIR  (optional; component dir to scan with wp i18n make-pot)
#   MAKE_POT_OUT  (optional; output .pot path when MAKE_POT_DIR is set)
#   WP_CLI_BIN    (default: wp)
# =============================================================================
set -euo pipefail
umask 022

MODE="dry-run"
CONFIG_FILE=""
CLI_WP_PATH=""
CLI_LOCALE=""
CLI_PO_DIR=""
CLI_MAKE_POT_DIR=""
CLI_MAKE_POT_OUT=""

log()  { printf '\n==> %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
  sed -n '2,28p' "$0" | sed 's/^# \?//'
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
    --path)
      [[ $# -ge 2 ]] || die "--path requires a WordPress directory"
      CLI_WP_PATH="$2"
      shift 2
      ;;
    --locale)
      [[ $# -ge 2 ]] || die "--locale requires a locale code (e.g. da_DK)"
      CLI_LOCALE="$2"
      shift 2
      ;;
    --po-dir)
      [[ $# -ge 2 ]] || die "--po-dir requires a directory path"
      CLI_PO_DIR="$2"
      shift 2
      ;;
    --make-pot-dir)
      [[ $# -ge 2 ]] || die "--make-pot-dir requires a directory path"
      CLI_MAKE_POT_DIR="$2"
      shift 2
      ;;
    --make-pot-out)
      [[ $# -ge 2 ]] || die "--make-pot-out requires a file path"
      CLI_MAKE_POT_OUT="$2"
      shift 2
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

WP_PATH="${CLI_WP_PATH:-${WP_PATH:-}}"
LOCALE="${CLI_LOCALE:-${LOCALE:-da_DK}}"
PO_DIR="${CLI_PO_DIR:-${PO_DIR:-}}"
MAKE_POT_DIR="${CLI_MAKE_POT_DIR:-${MAKE_POT_DIR:-}}"
MAKE_POT_OUT="${CLI_MAKE_POT_OUT:-${MAKE_POT_OUT:-}}"
WP_CLI_BIN="${WP_CLI_BIN:-wp}"

WP_PATH="${WP_PATH%/}"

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
# Fail-closed pre-flight validation
# -----------------------------------------------------------------------------
log "Pre-flight checks (mode=${MODE}, locale=${LOCALE})"

[[ -n "$WP_PATH" ]] || die "Refusing i18n sync: WP_PATH (--path) must be set"
if [[ ! "$LOCALE" =~ ^[a-z]{2,3}_[A-Z]{2}$ ]]; then
  die "Refusing i18n sync: invalid LOCALE='${LOCALE}' (expected e.g. da_DK, nb_NO, sv_SE)"
fi

if [[ -z "$PO_DIR" ]]; then
  PO_DIR="${WP_PATH}/wp-content/languages"
fi
PO_DIR="${PO_DIR%/}"

if [[ "$MODE" == "execute" ]]; then
  command -v "$WP_CLI_BIN" >/dev/null 2>&1 || die "WP-CLI binary not found: ${WP_CLI_BIN}"
  [[ -d "$WP_PATH" ]] || die "WordPress directory not found: ${WP_PATH}"
fi

info "WP_PATH=${WP_PATH}"
info "LOCALE=${LOCALE}"
info "PO_DIR=${PO_DIR}"

# -----------------------------------------------------------------------------
# Step 1: Install & activate WordPress core, plugin, and theme language packs
# -----------------------------------------------------------------------------
log "Step 1: Install ${LOCALE} language packs for core, plugins, and themes"

run_or_plan "$WP_CLI_BIN" --path="$WP_PATH" language core install "$LOCALE"
run_or_plan "$WP_CLI_BIN" --path="$WP_PATH" site switch-language "$LOCALE"
run_or_plan "$WP_CLI_BIN" --path="$WP_PATH" language plugin install --all "$LOCALE"
run_or_plan "$WP_CLI_BIN" --path="$WP_PATH" language theme install --all "$LOCALE"

# -----------------------------------------------------------------------------
# Step 2: Optional .pot extraction when --make-pot-dir is provided
# -----------------------------------------------------------------------------
if [[ -n "$MAKE_POT_DIR" ]]; then
  log "Step 2: Generate .pot template via wp i18n make-pot"
  if [[ -n "$MAKE_POT_OUT" ]]; then
    run_or_plan "$WP_CLI_BIN" --path="$WP_PATH" i18n make-pot "$MAKE_POT_DIR" "$MAKE_POT_OUT"
  else
    run_or_plan "$WP_CLI_BIN" --path="$WP_PATH" i18n make-pot "$MAKE_POT_DIR"
  fi
fi

# -----------------------------------------------------------------------------
# Step 3: Compile .po catalogs -> .mo, .l10n.php, and Jed .json (--no-purge)
# -----------------------------------------------------------------------------
log "Step 3: Compile .po files into .mo, .l10n.php, and Jed .json (--no-purge)"

COMPILE_DIRS=("$PO_DIR")
for sub in plugins themes loco/plugins loco/themes; do
  if [[ "$PO_DIR" == "${WP_PATH}/wp-content/languages" ]]; then
    CANDIDATE="${PO_DIR}/${sub}"
    if [[ "$MODE" == "dry-run" || -d "$CANDIDATE" ]]; then
      COMPILE_DIRS+=("$CANDIDATE")
    fi
  fi
done

for target_dir in "${COMPILE_DIRS[@]}"; do
  if [[ "$MODE" == "execute" && ! -d "$target_dir" ]]; then
    continue
  fi
  run_or_plan "$WP_CLI_BIN" --path="$WP_PATH" i18n make-mo "$target_dir"
  run_or_plan "$WP_CLI_BIN" --path="$WP_PATH" i18n make-php "$target_dir"
  run_or_plan "$WP_CLI_BIN" --path="$WP_PATH" i18n make-json "$target_dir" --no-purge
done

# -----------------------------------------------------------------------------
# Step 4: Flush object/translation cache
# -----------------------------------------------------------------------------
log "Step 4: Flush WordPress cache"
run_or_plan "$WP_CLI_BIN" --path="$WP_PATH" cache flush

if [[ "$MODE" == "dry-run" ]]; then
  log "Dry-run complete. No language packs or compiled catalogs were modified. Re-run with --execute to apply."
else
  log "Bulk i18n sync complete (${WP_PATH}, locale=${LOCALE})."
fi
