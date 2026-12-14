#!/usr/bin/env bash
# Run due Webshop Intelligence (Shop Intel) learning & drift checks.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="${ROOT}/skills${PYTHONPATH:+:$PYTHONPATH}"
export AZOM_CONFIG_DIR="${AZOM_CONFIG_DIR:-$ROOT/config}"
export AZOM_DATA_DIR="${AZOM_DATA_DIR:-$ROOT/.azom-data}"

cd "$ROOT"

if [[ -f "$ROOT/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/.env"
  set +a
fi

if [[ -x "$ROOT/.venv/bin/python" ]]; then
  PY="$ROOT/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY=python3
else
  PY=python
fi

MOCK_FLAG=()
if [[ "${AZOM_USE_MOCK:-1}" == "1" ]]; then
  MOCK_FLAG=(--mock)
fi

if [[ -e "${AZOM_DATA_DIR}/.maintenance.lock" ]]; then
  echo "shop-intel: underhållsläge aktivt (${AZOM_DATA_DIR}/.maintenance.lock) — hoppar över körning under återställning." >&2
  exit 0
fi

echo "shop-intel: mock=${AZOM_USE_MOCK:-1} live_enabled=${AZOM_SHOP_INTEL_LIVE_ENABLED:-0} kill=${AZOM_SHOP_INTEL_KILL:-0}" >&2

exec "$PY" -m ecom_ops "${MOCK_FLAG[@]}" shop-intel schedule-run "$@"
