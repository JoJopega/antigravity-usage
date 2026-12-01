#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${HOME}/.gemini/config/sidecars/antigravity-usage"
MODE="copy"

if [[ "${1:-}" == "--link" ]]; then
  MODE="link"
fi

mkdir -p "${TARGET_DIR}"

for f in server.py sidecar.json; do
  if [[ "${MODE}" == "link" ]]; then
    ln -sf "${SCRIPT_DIR}/${f}" "${TARGET_DIR}/${f}"
  else
    cp -f "${SCRIPT_DIR}/${f}" "${TARGET_DIR}/${f}"
  fi
done

chmod +x "${TARGET_DIR}/server.py"

# Restart if already running
pkill -f "antigravity-usage/server.py" 2>/dev/null || true

echo "Installed Antigravity Usage (${MODE}) to ${TARGET_DIR}"
echo "Open the '+' menu in Antigravity's right pane and select 'Usage Monitor'."
