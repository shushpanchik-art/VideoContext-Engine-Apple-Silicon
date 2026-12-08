#!/bin/bash
set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
project_pointer="$HOME/Library/Application Support/VideoContext Engine/project_path"
PROJECT_DIR="${VCE_PROJECT_DIR:-$REPO_ROOT}"
if [[ -z "${VCE_PROJECT_DIR:-}" && ! -x "$PROJECT_DIR/.venv/bin/python" ]]; then
  if [[ -f "$project_pointer" ]]; then IFS= read -r PROJECT_DIR < "$project_pointer" || [[ -n "$PROJECT_DIR" ]]
  elif [[ -d "$HOME/VideoContext-Engine" ]]; then PROJECT_DIR="$HOME/VideoContext-Engine"
  else PROJECT_DIR="$HOME/Downloads/VideoContext-Engine"; fi
fi
PROJECT_DIR="$(cd "$PROJECT_DIR" && pwd -P)"
APP_SOURCE="$PROJECT_DIR/macos/VideoContext Engine.app"
APP_TARGET="/Applications/VideoContext Engine.app"
DESKTOP_ALIAS="$HOME/Desktop/VideoContext Engine"
DESKTOP_LINK="$HOME/Desktop/VideoContext Engine.app"
ICON_SOURCE="$HOME/Downloads/VideoContext_UI_Weighted_Progress_v4/favicon.png"

fail() { echo "ОШИБКА: $*"; exit 1; }

[[ -d "$PROJECT_DIR" ]] || fail "Не найдена папка проекта $PROJECT_DIR"
[[ -x "$PROJECT_DIR/.venv/bin/python" ]] || fail "Не найден .venv/bin/python. Сначала восстановите виртуальное окружение проекта."
[[ -f "$PROJECT_DIR/VideoContextEngine_v3.19.py" ]] || fail "Не найден VideoContextEngine_v3.19.py в папке проекта."
[[ -f "$PROJECT_DIR/videocontext_web_ui.html" ]] || fail "Не найден videocontext_web_ui.html. Сначала установите пакет пакетного интерфейса."
[[ -f "$PROJECT_DIR/patches/patch_vce_stop_and_mps.py" ]] || fail "Не найден patcher: patches/patch_vce_stop_and_mps.py."
[[ -d "$APP_SOURCE/Contents" ]] || fail "Не найден комплект VideoContext Engine.app внутри папки проекта."
[[ -f "$APP_SOURCE/Contents/Resources/VideoContextStatusBar.swift" ]] || fail "Не найден исходник значка меню macOS в $APP_SOURCE. Обнови пакет патчей."
command -v xcrun >/dev/null 2>&1 || fail "Не найден xcrun/swiftc. Установи Xcode Command Line Tools: xcode-select --install."

echo "Важно: перед установкой закончи анализ, закрой VideoContext Engine.app и останови старый сервер (Ctrl+C в его Terminal-окне)."
echo "После обновления новый сервер будет запускаться из приложения без Terminal; журнал: ~/Library/Logs/VideoContext Engine/server.log."
mode=direct
if [[ "$#" == 2 && "$1" == --prepared && ( "$2" == clean || "$2" == update ) ]]; then
  mode="$2"
else
  read -r -p "Если сервер остановлен, введи STOP для продолжения: " STOP_CONFIRM </dev/tty
  if [[ "$STOP_CONFIRM" != "STOP" ]]; then
    echo "Установка отменена. Никакие файлы не менялись."
    exit 3
  fi
fi
if /usr/sbin/lsof -nP -iTCP:7555 -sTCP:LISTEN >/dev/null 2>&1; then
  fail "Порт 7555 ещё занят. Дождитесь окончания анализа и остановите сервер, чтобы не оборвать задачу."
fi

APP_STAGING_ROOT="$(/usr/bin/mktemp -d "${TMPDIR:-/tmp}/vce-app-build.XXXXXX")"
APP_STAGED="$APP_STAGING_ROOT/VideoContext Engine.app"
trap '/bin/rm -rf "$APP_STAGING_ROOT"' EXIT
/usr/bin/ditto "$APP_SOURCE" "$APP_STAGED"
STATUS_SOURCE="$APP_STAGED/Contents/Resources/VideoContextStatusBar.swift"
APP_ICON="$APP_STAGED/Contents/Resources/VideoContextEngine.icns"

printf '\n[2/4] Сохранение фирменной иконки и сборка значка меню…\n'
if [[ ! -f "$APP_ICON" && -n "${VCE_PREVIOUS_APP_ICON:-}" && -f "$VCE_PREVIOUS_APP_ICON" ]]; then
  /bin/cp -X "$VCE_PREVIOUS_APP_ICON" "$APP_ICON" || fail "Не удалось перенести иконку предыдущей установки."
fi

# Keep the user's installed custom icon when replacing the app bundle.
if [[ ! -f "$APP_ICON" && -f "$APP_TARGET/Contents/Resources/VideoContextEngine.icns" ]]; then
  /bin/cp "$APP_TARGET/Contents/Resources/VideoContextEngine.icns" "$APP_ICON" || fail "Не удалось сохранить текущую иконку."
fi

# If there is no installed ICNS yet, build one from the old project favicon when available.
if [[ "$mode" != clean && ! -f "$APP_ICON" && -f "$ICON_SOURCE" ]]; then
  ICON_TMP="$APP_STAGING_ROOT/icon"
  mkdir "$ICON_TMP"
  ICONSET="$ICON_TMP/VideoContextEngine.iconset"
  /bin/mkdir -p "$ICONSET"
  /usr/bin/sips -z 16 16 "$ICON_SOURCE" --out "$ICONSET/icon_16x16.png" >/dev/null
  /usr/bin/sips -z 32 32 "$ICON_SOURCE" --out "$ICONSET/icon_16x16@2x.png" >/dev/null
  /usr/bin/sips -z 32 32 "$ICON_SOURCE" --out "$ICONSET/icon_32x32.png" >/dev/null
  /usr/bin/sips -z 64 64 "$ICON_SOURCE" --out "$ICONSET/icon_32x32@2x.png" >/dev/null
  /usr/bin/sips -z 128 128 "$ICON_SOURCE" --out "$ICONSET/icon_128x128.png" >/dev/null
  /usr/bin/sips -z 256 256 "$ICON_SOURCE" --out "$ICONSET/icon_128x128@2x.png" >/dev/null
  /usr/bin/sips -z 256 256 "$ICON_SOURCE" --out "$ICONSET/icon_256x256.png" >/dev/null
  /usr/bin/sips -z 512 512 "$ICON_SOURCE" --out "$ICONSET/icon_256x256@2x.png" >/dev/null
  /usr/bin/sips -z 512 512 "$ICON_SOURCE" --out "$ICONSET/icon_512x512.png" >/dev/null
  /usr/bin/sips -z 1024 1024 "$ICON_SOURCE" --out "$ICONSET/icon_512x512@2x.png" >/dev/null
  /usr/bin/iconutil -c icns "$ICONSET" -o "$APP_ICON" || fail "Не удалось создать VideoContextEngine.icns."
  /bin/rm -rf "$ICON_TMP"
fi

# Build a real, persistent NSStatusItem app. The old shell launcher exits after opening the browser.
STATUS_BINARY="$APP_STAGED/Contents/MacOS/VideoContextStatusBar"
/bin/rm -f "$APP_STAGED/Contents/MacOS/VideoContextLauncher"
/usr/bin/xcrun swiftc -O "$STATUS_SOURCE" -framework AppKit -framework WebKit -o "$STATUS_BINARY" || fail "Не удалось собрать нативное приложение. Проверь Xcode Command Line Tools."
/usr/libexec/PlistBuddy -c "Set :CFBundleExecutable VideoContextStatusBar" "$APP_STAGED/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :LSUIElement false" "$APP_STAGED/Contents/Info.plist"
if [[ -f "$APP_ICON" ]]; then
  /usr/libexec/PlistBuddy -c "Set :CFBundleIconFile VideoContextEngine" "$APP_STAGED/Contents/Info.plist"
fi

chmod 755 "$STATUS_BINARY" "$APP_STAGED/Contents/Resources/start_server.command"
/usr/bin/xattr -cr "$APP_STAGED"
/usr/bin/codesign --force --deep --sign - "$APP_STAGED"
# codesign can inherit a restrictive umask. The installed seal must be readable.
chmod 755 "$APP_STAGED/Contents/_CodeSignature"
chmod 644 "$APP_STAGED/Contents/_CodeSignature/CodeResources"
/usr/bin/codesign --verify --deep --strict "$APP_STAGED"
# A Finder alias follows an inode when the old bundle moves into backup.
# Record only an existing alias to this exact app; leave all other items alone.
alias_stat=""
if [[ -f "$DESKTOP_ALIAS" && ! -L "$DESKTOP_ALIAS" ]]; then
  resolves_to="$(/usr/bin/osascript -l JavaScript -e 'function run(args) {
    ObjC.import("Foundation");
    var url = $.NSURL.URLByResolvingAliasFileAtURLOptionsError($.NSURL.fileURLWithPath(args[0]), 768, null);
    return url.isNil() ? "" : ObjC.unwrap(url.path);
  }' "$DESKTOP_ALIAS" 2>/dev/null || true)"
  if [[ "$resolves_to" == "$APP_TARGET" ]]; then alias_stat="$(stat -f '%d:%i:%m' "$DESKTOP_ALIAS")" || alias_stat=""; fi
fi
"$PROJECT_DIR/.venv/bin/python" "$PROJECT_DIR/macos/installer.py" activate "$PROJECT_DIR" "$APP_STAGED" "$mode"
update_desktop_link() {
  if [[ -n "$alias_stat" && "$(stat -f '%d:%i:%m' "$DESKTOP_ALIAS" 2>/dev/null)" == "$alias_stat" ]]; then
    # Put the replacement on the same volume as the Desktop.
    alias_tmp="$(mktemp -d "$HOME/Desktop/.vce-alias.XXXXXX")" || return 1
    if ! ln -s "$APP_TARGET" "$alias_tmp/link" || ! mv -f "$alias_tmp/link" "$DESKTOP_ALIAS"; then
      echo "Проверьте ярлык на рабочем столе. Приложение установлено в Программы." >&2
    fi
    rm -rf "$alias_tmp" || return 1
  fi
  if [[ "$mode" == clean ]]; then return 0; fi

  printf '\n[4/4] Создание ярлыка на рабочем столе…\n'
  # Preserve other existing items under either desktop name.
  if [[ -e "$DESKTOP_ALIAS" || -L "$DESKTOP_ALIAS" || -e "$DESKTOP_LINK" || -L "$DESKTOP_LINK" ]]; then
    return 0
  fi
  # A Finder bookmark can write FinderInfo to the signed bundle. A symlink
  # follows the stable Applications path without modifying the signed files.
  /bin/ln -s "$APP_TARGET" "$DESKTOP_LINK" || echo "Приложение доступно из Программ."
}
update_desktop_link || echo "Не удалось обновить ярлык. Приложение установлено в Программы." >&2
printf '\nГотово. Проект: %s\nПриложение: %s\n' "$PROJECT_DIR" "$APP_TARGET"
