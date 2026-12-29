#!/usr/bin/env bash
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
unset ELECTRON_RUN_AS_NODE
export PW_PORT="${PW_PORT:-8765}"

if [ ! -f "${ROOT_DIR}/frontend/dist/index.html" ]; then
  echo "Building frontend bundle first..."
  (cd "${ROOT_DIR}/frontend" && npm run build)
fi

cd "${ROOT_DIR}/desktop"
exec npm start
