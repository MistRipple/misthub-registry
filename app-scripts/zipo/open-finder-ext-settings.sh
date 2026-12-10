#!/bin/sh
# Audited MistHub helper script: Open macOS System Settings Finder Extensions pane
set -e

/usr/bin/open "x-apple.systempreferences:com.apple.ExtensionsPreferences?extensionPointIdentifier=com.apple.FinderSync" 2>/dev/null \
  || /usr/bin/open "x-apple.systempreferences:com.apple.LoginItems-Settings.extension" 2>/dev/null \
  || /usr/bin/open -a "System Settings"

echo "已打开系统访达扩展设置面板"
