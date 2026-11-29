#!/bin/sh
# OK-WW Headless Cloud Container Entrypoint
set -eu

cd "${APP_DIR:-/app}"

mkdir -p /app/configs /app/cache/playwright_headless /app/logs

# Initialize preferred browser device on first boot without overwriting user config
DEVICES_CFG="/app/configs/devices.json"
if [ ! -f "$DEVICES_CFG" ]; then
    echo "[entrypoint] First boot: initializing default browser device config..."
    cat > "$DEVICES_CFG" <<'JSON'
{
  "preferred": "browser",
  "pc_full_path": "",
  "capture": "browser",
  "selected_exe": "",
  "selected_hwnd": 0,
  "interaction": "BrowserInteraction"
}
JSON
fi

echo "[entrypoint] Starting OK-WW Headless Cloud Server on ${OKWW_HOST:-0.0.0.0}:${OKWW_PORT:-5074}..."
exec python main_headless.py --serve --host "${OKWW_HOST:-0.0.0.0}" --port "${OKWW_PORT:-5074}"
