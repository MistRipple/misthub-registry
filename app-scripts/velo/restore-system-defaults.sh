#!/bin/sh
# Audited MistHub helper script: Restore macOS system default viewers (Preview & QuickTime)
set -e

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
  if ($.LSSetDefaultRoleHandlerForContentType($(imgUtis[i]), 0xFFFFFFFF, $("com.apple.Preview")) === 0) {
    ok++;
  }
}
for (var j = 0; j < vidUtis.length; j++) {
  if ($.LSSetDefaultRoleHandlerForContentType($(vidUtis[j]), 0xFFFFFFFF, $("com.apple.QuickTimePlayerX")) === 0) {
    ok++;
  }
}
"已恢复系统默认查看器（预览 / QuickTime，生效格式：" + ok + "/" + (imgUtis.length + vidUtis.length) + "）";
EOF
