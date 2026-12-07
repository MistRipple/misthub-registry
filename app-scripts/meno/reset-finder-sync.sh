#!/bin/sh
# Audited MistHub helper script: Deduplicate, register, and enable Meno FinderSync extension
set -e

APP_PATH="${MISTHUB_APP_PATH:-/Applications/Meno.app}"
APPEX="$APP_PATH/Contents/PlugIns/MenoFinderSync.appex"
EXT_ID="dev.meno.app.finder-sync"

if [ ! -d "$APPEX" ]; then
  echo "未找到访达扩展：$APPEX"
  exit 1
fi

# Clean up any stale or duplicate PlugInKit registrations first
/usr/bin/pluginkit -m -D -v -i "$EXT_ID" 2>/dev/null | while IFS="$(printf '\t')" read -r _ uuid _ path _; do
  [ -n "$uuid" ] && /usr/bin/pluginkit -e ignore -u "$uuid" >/dev/null 2>&1 || true
  [ -n "$path" ] && /usr/bin/pluginkit -r "$path" >/dev/null 2>&1 || true
done

/usr/bin/pluginkit -a "$APPEX" >/dev/null 2>&1 || true
/usr/bin/pluginkit -e use -i "$EXT_ID"

COUNT=$(/usr/bin/pluginkit -m -D -i "$EXT_ID" 2>/dev/null | grep -c "$EXT_ID" || true)
echo "Meno 访达扩展已重新注册并启用（当前注册项：$COUNT）"
