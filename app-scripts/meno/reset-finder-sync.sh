#!/bin/sh
# Audited MistHub helper script: Rebuild Meno FinderSync extension registration
set -e

APP_PATH="${MISTHUB_APP_PATH:-/Applications/Meno.app}"
APPEX="$APP_PATH/Contents/PlugIns/MenoFinderSync.appex"
EXT_ID="dev.meno.app.finder-sync"

if [ ! -d "$APPEX" ]; then
  echo "未找到访达扩展：$APPEX"
  exit 1
fi

/usr/bin/pluginkit -a "$APPEX" >/dev/null 2>&1 || true
/usr/bin/pluginkit -e use -i "$EXT_ID" >/dev/null 2>&1 || true

COUNT=$(/usr/bin/pluginkit -m -D -i "$EXT_ID" 2>/dev/null | grep -c "$EXT_ID" || true)
echo "Meno 访达扩展已刷新注册（当前匹配项：$COUNT）"
