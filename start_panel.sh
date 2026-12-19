#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8

if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock || true
  trap 'termux-wake-unlock >/dev/null 2>&1 || true' EXIT INT TERM
fi

if [ ! -x ".venv/bin/python" ]; then
  echo "[AC-Monitor] Creating virtual environment .venv ..."
  python -m venv .venv
  echo "[AC-Monitor] Installing dependencies from requirements.txt ..."
  .venv/bin/python -m pip install -r requirements.txt
fi

echo "[AC-Monitor] Starting Control Panel at http://127.0.0.1:8766 ..."
.venv/bin/python -m src.control_panel --open-browser
