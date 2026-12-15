#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="${HOME}/.local/bin"
CONFIG_DIR="${HOME}/.config/muse-mode"
PLIST_DEST="${HOME}/Library/LaunchAgents/com.musemode.drainer.plist"
PYTHON_BIN="$(command -v python3)"

mkdir -p "${BIN_DIR}" "${CONFIG_DIR}"

if command -v swiftc >/dev/null 2>&1; then
  echo "Compiling muse-ui-send with swiftc..."
  swiftc -O "${ROOT_DIR}/swift/muse_ui_send.swift" -o "${BIN_DIR}/muse-ui-send"
  chmod +x "${BIN_DIR}/muse-ui-send"
else
  echo "Warning: swiftc not found. Install Xcode Command Line Tools to compile swift/muse_ui_send.swift." >&2
fi

echo "Installing muse-mode Python package in editable mode..."
"${PYTHON_BIN}" -m pip install --user --break-system-packages -e "${ROOT_DIR}" 2>/dev/null \
  || "${PYTHON_BIN}" -m pip install --user -e "${ROOT_DIR}"

if [ ! -f "${CONFIG_DIR}/config.json" ]; then
  cat > "${CONFIG_DIR}/config.json" <<'JSON'
{
  "app_name": "Muse",
  "bundle_id": "com.meta.endo",
  "main_chat_title": "Main chat",
  "ssh_alias": "workstation-mac",
  "bg_min_user_idle_seconds": 60,
  "max_submit_attempts": 3
}
JSON
fi

if [ "${1:-}" = "--with-launchd" ] && [ "$(uname -s)" = "Darwin" ]; then
  mkdir -p "${HOME}/Library/LaunchAgents" "${HOME}/Library/Logs"
  sed -e "s|__PYTHON_BIN__|${PYTHON_BIN}|g" \
      -e "s|__USER_HOME__|${HOME}|g" \
      "${ROOT_DIR}/launchd/com.musemode.drainer.plist.template" > "${PLIST_DEST}"
  echo "Wrote ${PLIST_DEST}. Run 'muse-mode on' when ready to arm."
fi

echo "Done. Run 'muse-mode doctor' to check Accessibility, SSH, and Tailscale."
