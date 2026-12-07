#!/bin/sh
# Audited MistHub helper script: Inspect Pano LaunchAgent & runtime status
set -e

APP_PATH="${MISTHUB_APP_PATH:-/Applications/Pano.app}"
PLIST="$HOME/Library/LaunchAgents/dev.pano.launcher.plist"

if [ ! -d "$APP_PATH" ]; then
  echo "未找到 Pano.app（$APP_PATH）"
  exit 1
fi

AGENT_STATE="未安装 LaunchAgent"
if [ -f "$PLIST" ]; then
  AGENT_STATE="已配置 LaunchAgent"
fi

PROC_STATE="进程未运行"
if pgrep -f "Pano.app/Contents/MacOS/" >/dev/null 2>&1; then
  PROC_STATE="服务运行中"
fi

echo "Pano 状态：$PROC_STATE · $AGENT_STATE"
