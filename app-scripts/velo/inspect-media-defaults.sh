#!/bin/sh
# Audited MistHub helper script: Inspect Velo installation & LaunchServices registration
set -e

APP_PATH="${MISTHUB_APP_PATH:-/Applications/Velo.app}"

if [ ! -d "$APP_PATH" ]; then
  echo "未找到 Velo.app（$APP_PATH）"
  exit 1
fi

SIG_STATE="签名异常"
if /usr/bin/codesign --verify --deep --strict "$APP_PATH" >/dev/null 2>&1; then
  SIG_STATE="签名校验通过"
fi

Q_STATE="无隔离标记"
if /usr/bin/xattr -p com.apple.quarantine "$APP_PATH" >/dev/null 2>&1; then
  Q_STATE="存在隔离标记"
fi

echo "Velo 状态：$SIG_STATE · $Q_STATE（$APP_PATH）"
