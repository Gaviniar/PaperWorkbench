#!/usr/bin/env bash
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
PORT="${PORT:-8765}"
export PW_PORT="$PORT"
echo "Starting Paper Workbench on http://127.0.0.1:${PORT} ..."
cd "${ROOT_DIR}/backend"
exec uv run uvicorn app.main:app --host 127.0.0.1 --port "${PORT}"
