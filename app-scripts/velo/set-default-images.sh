#!/bin/sh
# Audited MistHub helper script: Set Velo as default macOS photo viewer only (keep QuickTime for video)
set -e

APP_PATH="${MISTHUB_APP_PATH:-/Applications/Velo.app}"
if [ ! -d "$APP_PATH" ]; then
  echo "未找到 Velo.app（$APP_PATH）"
  exit 1
fi

LSREG="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
[ -x "$LSREG" ] && "$LSREG" -f "$APP_PATH" >/dev/null 2>&1 || true

/usr/bin/osascript -l JavaScript <<'EOF'
ObjC.import("CoreServices");
var imgUtis = [
  "public.jpeg", "public.png", "public.heic", "public.heif",
  "org.webmproject.webp", "com.compuserve.gif", "public.tiff",
  "com.microsoft.bmp", "public.avif", "public.jpeg-2000",
  "com.microsoft.ico", "com.adobe.raw-image", "public.camera-raw-image",
  "com.canon.cr2-raw-image", "com.canon.cr3-raw-image",
  "com.nikon.raw-image", "com.sony.arw-raw-image", "com.fuji.raw-image"
];
var vidUtis = ["public.mpeg-4", "com.apple.quicktime-movie", "com.apple.m4v-video"];
var ok = 0;
for (var i = 0; i < imgUtis.length; i++) {
  if ($.LSSetDefaultRoleHandlerForContentType($(imgUtis[i]), 0xFFFFFFFF, $("dev.velo.viewer")) === 0) {
    ok++;
  }
}
for (var j = 0; j < vidUtis.length; j++) {
  $.LSSetDefaultRoleHandlerForContentType($(vidUtis[j]), 0xFFFFFFFF, $("com.apple.QuickTimePlayerX"));
}
"已将 Velo 设为默认看图应用，视频保持 QuickTime（图片生效：" + ok + "/" + imgUtis.length + "）";
EOF
