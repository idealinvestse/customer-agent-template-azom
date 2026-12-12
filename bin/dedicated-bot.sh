#!/usr/bin/env bash
# Dedikerad Telegram-bot för Jonatan (engagement + read-only ops + conversation state).
# Requires TELEGRAM_BOT_TOKEN in env or .env
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="${ROOT}/skills${PYTHONPATH:+:$PYTHONPATH}"
export AZOM_CONFIG_DIR="${AZOM_CONFIG_DIR:-$ROOT/config}"
export AZOM_DATA_DIR="${AZOM_DATA_DIR:-$ROOT/.azom-data}"

cd "$ROOT"

SHARED_ENV="${AZOM_ENV_FILE:-/opt/azom-releases/shared/.env}"
if [[ -f "$SHARED_ENV" ]]; then
  set -a
  # shellcheck source=/dev/null
  source "$SHARED_ENV"
  set +a
elif [[ -f "$ROOT/.env" ]]; then
  set -a
  # shellcheck source=/dev/null
  source "$ROOT/.env"
  set +a
fi

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" ]]; then
  echo "TELEGRAM_BOT_TOKEN saknas – bot startar i dry-run läge."
  echo "Bot startad – engagement fokus (dry-run, ingen token)"
  exit 0
fi

if [[ -x "$ROOT/.venv/bin/python" ]]; then
  PY="$ROOT/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY=python3
elif command -v python >/dev/null 2>&1; then
  PY=python
else
  echo "Python not found" >&2
  exit 1
fi

export PYTHONUNBUFFERED=1
echo "Bot startad – engagement fokus (conversation state)"
exec "$PY" -m ecom_ops.bot
