#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GUI_DIR="/mnt/Data/Python_Project/GUI_SMC/tredye-noti"

cd "$ROOT_DIR"
uv run python -m src.api.bridge &
BRIDGE_PID=$!
trap 'kill "$BRIDGE_PID" 2>/dev/null || true' EXIT

cd "$GUI_DIR"
npm run next:dev
