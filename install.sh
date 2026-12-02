#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_NAME="antigravity-usage"
PLUGINS_DIR="${HOME}/.gemini/config/plugins"
TARGET_DIR="${PLUGINS_DIR}/${PLUGIN_NAME}"
LEGACY_SIDECAR_DIR="${HOME}/.gemini/config/sidecars/antigravity-usage"
MODE="copy"

if [[ "${1:-}" == "--link" ]]; then
  MODE="link"
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 (3.9+) is required but was not found on PATH." >&2
  exit 1
fi

mkdir -p "${PLUGINS_DIR}"

if [[ "${MODE}" == "link" ]]; then
  rm -rf "${TARGET_DIR}"
  ln -s "${SCRIPT_DIR}" "${TARGET_DIR}"
else
  rm -rf "${TARGET_DIR}"
  mkdir -p "${TARGET_DIR}/assets" "${TARGET_DIR}/sidecars/usage-monitor"
  cp -f "${SCRIPT_DIR}/plugin.json" "${TARGET_DIR}/plugin.json"
  cp -f "${SCRIPT_DIR}/README.md" "${TARGET_DIR}/README.md"
  cp -f "${SCRIPT_DIR}/LICENSE" "${TARGET_DIR}/LICENSE"
  cp -f "${SCRIPT_DIR}/assets/"* "${TARGET_DIR}/assets/"
  cp -f "${SCRIPT_DIR}/sidecars/usage-monitor/sidecar.json" "${TARGET_DIR}/sidecars/usage-monitor/sidecar.json"
  cp -f "${SCRIPT_DIR}/sidecars/usage-monitor/server.py" "${TARGET_DIR}/sidecars/usage-monitor/server.py"
fi

chmod +x "${TARGET_DIR}/sidecars/usage-monitor/server.py"

# Restart if a previous instance is running
pkill -f "usage-monitor/server.py" 2>/dev/null || true
pkill -f "antigravity-usage/server.py" 2>/dev/null || true

echo "Installed Antigravity Usage plugin (${MODE}) to ${TARGET_DIR}"
echo "Manage it in Antigravity under Customizations > Installed, then open 'Usage Monitor' from the '+' menu in the right pane."

if [[ -d "${LEGACY_SIDECAR_DIR}" ]]; then
  echo ""
  echo "Note: A legacy standalone sidecar was found at ${LEGACY_SIDECAR_DIR}."
  echo "Remove it to avoid duplicate entries: rm -rf \"${LEGACY_SIDECAR_DIR}\""
fi
