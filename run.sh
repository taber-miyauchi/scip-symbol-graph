#!/usr/bin/env bash
# One-line launcher: ./run.sh
# Reads SG_URL and SG_TOKEN from your shell environment.
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8010}"
VENV=".venv"

missing=()
[ -z "${SG_URL:-}" ]   && missing+=("SG_URL")
[ -z "${SG_TOKEN:-}" ] && missing+=("SG_TOKEN")
if [ ${#missing[@]} -ne 0 ]; then
  echo "Error: missing environment variable(s): ${missing[*]}" >&2
  echo "  export SG_URL=https://sourcegraph.example.com" >&2
  echo "  export SG_TOKEN=your-access-token" >&2
  exit 1
fi

if [ ! -d "$VENV" ]; then
  echo "Setting up virtual environment (first run)..."
  python3 -m venv "$VENV"
  "$VENV/bin/python" -m pip install --quiet --upgrade pip
  "$VENV/bin/pip" install --quiet -r requirements.txt
fi

echo "Starting on http://127.0.0.1:${PORT}  (SG_URL=${SG_URL})"
exec "$VENV/bin/uvicorn" app.main:app --host 127.0.0.1 --port "$PORT"
