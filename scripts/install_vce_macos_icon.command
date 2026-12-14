#!/bin/bash
# Prepare a newly signed copy of an existing VCE bundle with a different icon.
set -Eeuo pipefail

fail() { printf 'ОШИБКА: %s\n' "$*" >&2; exit 1; }
[[ $# -ge 2 && $# -le 3 ]] || fail "Использование: $0 ICON.png NEW.app [SOURCE.app]"
SOURCE_ICON="$1"
TARGET="$2"
SOURCE_APP="${3:-/Applications/VideoContext Engine.app}"

[[ -f "$SOURCE_ICON" ]] || fail "Не найден PNG: $SOURCE_ICON"
[[ -f "$SOURCE_APP/Contents/Info.plist" ]] || fail "Не найден исходный пакет: $SOURCE_APP"
[[ "$TARGET" == *.app && ! -e "$TARGET" && ! -L "$TARGET" ]] || fail "Укажите новый путь .app."
PARENT="$(cd "$(dirname "$TARGET")" && pwd -P)" || fail "Не найден каталог назначения."
TARGET="$PARENT/$(basename "$TARGET")"
STAGE="$(/usr/bin/mktemp -d "$PARENT/.vce-icon.XXXXXXXX")"
trap '/bin/rm -rf "$STAGE"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

CANDIDATE="$STAGE/VideoContext Engine.app"
ICONSET="$STAGE/VideoContextEngine.iconset"
mkdir "$ICONSET"
/usr/bin/ditto "$SOURCE_APP" "$CANDIDATE"
for relative in Contents Contents/Info.plist Contents/Resources Contents/Resources/VideoContextEngine.icns; do
  [[ ! -L "$CANDIDATE/$relative" ]] || fail "Неожиданная ссылка в пакете: $relative"
done
for size in 16 32 128 256 512; do
  /usr/bin/sips -s format png -z "$size" "$size" "$SOURCE_ICON" \
    --out "$ICONSET/icon_${size}x${size}.png" >/dev/null
  scaled=$((size * 2))
  /usr/bin/sips -s format png -z "$scaled" "$scaled" "$SOURCE_ICON" \
    --out "$ICONSET/icon_${size}x${size}@2x.png" >/dev/null
done
/usr/bin/iconutil -c icns "$ICONSET" -o "$CANDIDATE/Contents/Resources/VideoContextEngine.icns"
PLIST="$CANDIDATE/Contents/Info.plist"
if /usr/libexec/PlistBuddy -c 'Print :CFBundleIconFile' "$PLIST" >/dev/null 2>&1; then
  /usr/libexec/PlistBuddy -c 'Set :CFBundleIconFile VideoContextEngine' "$PLIST"
else
  /usr/libexec/PlistBuddy -c 'Add :CFBundleIconFile string VideoContextEngine' "$PLIST"
fi
/usr/bin/plutil -lint "$PLIST"
/usr/bin/codesign --force --sign - "$CANDIDATE"
/usr/bin/codesign --verify --deep --strict "$CANDIDATE"
python3 - "$CANDIDATE" "$TARGET" <<'PY'
import ctypes
import os
import sys

rename = ctypes.CDLL(None, use_errno=True).renameatx_np
rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
# RENAME_EXCL publishes the signed bundle only if the destination is absent.
if rename(-2, os.fsencode(sys.argv[1]), -2, os.fsencode(sys.argv[2]), 4):
    raise SystemExit(os.strerror(ctypes.get_errno()))
PY
printf 'Проверенная копия с новой иконкой: %s\n' "$TARGET"
