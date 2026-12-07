#!/bin/sh
# Audited MistHub helper script: Restart Pano LaunchAgent background service
set -e

APP_PATH="${MISTHUB_APP_PATH:-/Applications/Pano.app}"
LABEL="dev.pano.launcher"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
USER_UID="$(/usr/bin/id -u)"

if [ ! -d "$APP_PATH" ]; then
  echo "未找到 Pano.app（$APP_PATH）"
  exit 1
fi

/bin/launchctl bootout "gui/$USER_UID/$LABEL" >/dev/null 2>&1 || true
/usr/bin/pkill -f "Pano.app/Contents/MacOS/" >/dev/null 2>&1 || true
/bin/sleep 0.3

if [ -f "$PLIST" ] && /bin/launchctl bootstrap "gui/$USER_UID" "$PLIST" >/dev/null 2>&1; then
  echo "已通过 LaunchAgent 重启 Pano 后台服务"
else
  /usr/bin/open -a "$APP_PATH"
  echo "已重新启动 Pano.app"
fi
