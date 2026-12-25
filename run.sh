#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
VPY=".venv/bin/python"
if [ ! -x "$VPY" ]; then
    echo "Creating the Python environment in this folder..."
    "$PY" -m venv .venv
fi

if [ ! -f ".venv/.gphotos_ready" ]; then
    echo "Installing Python packages..."
    "$VPY" -m pip install --disable-pip-version-check --requirement requirements.txt
    echo "Installing the backup browser (Chromium)..."
    "$VPY" -m playwright install chromium
    touch .venv/.gphotos_ready
fi

exec "$VPY" -m gphotos_backup "$@"
