#!/bin/bash
# Repair the installed native VideoContext Engine.app without touching engine settings.
set -Eeuo pipefail

APP_TARGET="/Applications/VideoContext Engine.app"
RESOURCE_DIR="$APP_TARGET/Contents/Resources"
DESKTOP_ALIAS="$HOME/Desktop/VideoContext Engine"
SWIFT_URL="https://raw.githubusercontent.com/shushpanchik-art/VideoContext-Engine-Apple-Silicon/main/macos/VideoContext%20Engine.app/Contents/Resources/VideoContextStatusBar.swift"
START_SERVER_URL="https://raw.githubusercontent.com/shushpanchik-art/VideoContext-Engine-Apple-Silicon/main/macos/VideoContext%20Engine.app/Contents/Resources/start_server.command"
TMP_DIR="$(/usr/bin/mktemp -d)"
STAGE_ROOT=""
cleanup() {
  /bin/rm -rf "$TMP_DIR"
  if [[ -n "$STAGE_ROOT" && ! -e "$STAGE_ROOT/previous.app" ]]; then
    sudo /bin/rm -rf "$STAGE_ROOT"
  fi
}
trap cleanup EXIT

fail() {
  echo
  echo "ОШИБКА: $*"
  echo "Приложение и настройки анализа не были намеренно сброшены."
  exit 1
}

# A hard interruption between the two renames can leave only the backup.
# Report every candidate and stop before doing any repair work.
if [[ ! -e "$APP_TARGET" && ! -L "$APP_TARGET" ]]; then
  recovery_found=false
  for recovery_dir in "${APP_TARGET%/*}"/.vce-repair.*; do
    if [[ -d "$recovery_dir" && ! -L "$recovery_dir" &&
          -d "$recovery_dir/previous.app" && ! -L "$recovery_dir/previous.app" ]]; then
      printf 'Резервная копия приложения: %s\n' "$recovery_dir/previous.app"
      recovery_found=true
    fi
  done
  if "$recovery_found"; then
    fail "Приложение отсутствует. Сначала восстанови исходный пакет из указанной резервной копии."
  fi
fi

[[ -d "$APP_TARGET/Contents" && ! -L "$APP_TARGET" ]] || fail "Не найден самостоятельный пакет $APP_TARGET."
[[ -d "$RESOURCE_DIR" ]] || fail "В приложении отсутствует Contents/Resources."
[[ -f "$RESOURCE_DIR/start_server.command" ]] || fail "В приложении отсутствует start_server.command."
if [[ -d "$RESOURCE_DIR/runtime" || -e "$RESOURCE_DIR/embedded_runtime.py" ]]; then
  fail "Автономный VCE обновляется подписанным автономным пакетом."
fi

command -v xcrun >/dev/null 2>&1 || fail "Не найден swiftc. Установи Xcode Command Line Tools."
command -v curl >/dev/null 2>&1 || fail "Не найден curl."

if /usr/sbin/lsof -nP -iTCP:7555 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Порт 7555 занят. После установки новая оболочка завершит старые процессы этого проекта."
  echo "Не продолжай, пока активный анализ не остановлен или не сохранён."
  read -r -p "Если активной обработки сейчас НЕТ и старый сервер можно завершить, введи NO_ACTIVE_ANALYSIS: " IDLE_CONFIRM
  [[ "$IDLE_CONFIRM" == "NO_ACTIVE_ANALYSIS" ]] || fail "Порт занят; подтверждение не получено. Ничего не менялось."
fi

if /usr/bin/pgrep -f '/Applications/VideoContext Engine.app/Contents/MacOS/VideoContextStatusBar' >/dev/null 2>&1; then
  fail "Сначала полностью закрой VideoContext Engine.app (Cmd+Q), затем повтори установку."
fi

echo "Обновляется только нативная оболочка приложения."
echo "Настройки VCE, выбор TXT/JSON и результаты анализа не меняются."
echo "Введи INSTALL для подтверждения:"
read -r -p "> " CONFIRM
[[ "$CONFIRM" == "INSTALL" ]] || { echo "Отменено; ничего не менялось."; exit 0; }

echo "[1/6] Загрузка кода оболочки и управляемого launcher…"
curl -fL --retry 3 "$SWIFT_URL" -o "$TMP_DIR/VideoContextStatusBar.swift" || fail "Не удалось загрузить Swift-код."
curl -fL --retry 3 "$START_SERVER_URL" -o "$TMP_DIR/start_server.command" || fail "Не удалось загрузить start_server.command."
grep -q "VCE_MANAGED_ENGINE_PROCESS_LIFECYCLE_V1" "$TMP_DIR/VideoContextStatusBar.swift" || fail "Swift-код не содержит ожидаемый lifecycle marker."
bash -n "$TMP_DIR/start_server.command" || fail "Новый start_server.command не прошёл bash -n."
grep -q 'exec "$PYTHON" "$ENGINE"' "$TMP_DIR/start_server.command" || fail "Launcher не передаёт PID Python-серверу через exec."

echo "[2/6] Сборка нативного приложения…"
xcrun swiftc -O "$TMP_DIR/VideoContextStatusBar.swift" \
  -framework AppKit -framework WebKit \
  -o "$TMP_DIR/VideoContextStatusBar" || fail "Сборка Swift завершилась ошибкой."

echo "[3/6] Подготовка отдельной копии приложения…"
STAGE_ROOT="$(sudo /usr/bin/mktemp -d "${APP_TARGET%/*}/.vce-repair.XXXXXX")" || fail "Не удалось создать временный каталог."
sudo /bin/chmod 755 "$STAGE_ROOT" || fail "Не удалось открыть временный каталог для проверки."
APP_STAGED="$STAGE_ROOT/VideoContext Engine.app"
PREVIOUS="$STAGE_ROOT/previous.app"
sudo /usr/bin/ditto "$APP_TARGET" "$APP_STAGED" || fail "Не удалось скопировать приложение."
STAGED_RESOURCES="$APP_STAGED/Contents/Resources"
for path in "$APP_STAGED/Contents" "$APP_STAGED/Contents/MacOS" "$STAGED_RESOURCES" \
  "$APP_STAGED/Contents/Info.plist" "$APP_STAGED/Contents/MacOS/VideoContextStatusBar" \
  "$STAGED_RESOURCES/VideoContextStatusBar.swift" "$STAGED_RESOURCES/start_server.command" \
  "$APP_STAGED/Contents/_CodeSignature" "$APP_STAGED/Contents/_CodeSignature/CodeResources"; do
  [[ ! -L "$path" ]] || fail "В копии обнаружена ссылка вместо компонента приложения."
done

echo "[4/6] Обновление и проверка подписи копии…"
sudo install -m 755 "$TMP_DIR/VideoContextStatusBar" "$APP_STAGED/Contents/MacOS/VideoContextStatusBar" || fail "Не удалось установить бинарный файл."
sudo install -m 644 "$TMP_DIR/VideoContextStatusBar.swift" "$STAGED_RESOURCES/VideoContextStatusBar.swift" || fail "Не удалось установить Swift-код."
sudo install -m 755 "$TMP_DIR/start_server.command" "$STAGED_RESOURCES/start_server.command" || fail "Не удалось установить start_server.command."
sudo /usr/libexec/PlistBuddy -c "Set :CFBundleExecutable VideoContextStatusBar" "$APP_STAGED/Contents/Info.plist"
sudo /usr/libexec/PlistBuddy -c "Set :LSUIElement false" "$APP_STAGED/Contents/Info.plist"
sudo /usr/bin/xattr -cr "$APP_STAGED" || fail "Не удалось очистить метаданные приложения перед подписью."
sudo /usr/bin/codesign --force --deep --sign - "$APP_STAGED" || fail "Не удалось переподписать приложение."
sudo /bin/chmod 755 "$APP_STAGED/Contents/_CodeSignature" || fail "Не удалось выставить права каталога подписи."
sudo /bin/chmod 644 "$APP_STAGED/Contents/_CodeSignature/CodeResources" || fail "Не удалось выставить права подписи."
/usr/bin/codesign --verify --deep --strict "$APP_STAGED" || fail "Подпись копии не прошла проверку. Исходное приложение сохранено."

echo "[5/6] Замена проверенной копией и регистрация…"
if /usr/bin/pgrep -f '/Applications/VideoContext Engine.app/Contents/MacOS/VideoContextStatusBar' >/dev/null 2>&1; then
  fail "Приложение было открыто во время подготовки. Исходное приложение сохранено."
fi
# A Finder alias follows an inode when the old bundle moves into backup.
# Record only an existing alias to this exact app; leave all other items alone.
alias_stat=""
if [[ -f "$DESKTOP_ALIAS" && ! -L "$DESKTOP_ALIAS" ]]; then
  alias_stat="$(stat -f '%d:%i:%m:%c:%z' "$DESKTOP_ALIAS")" || alias_stat=""
  resolves_to="$(/usr/bin/osascript -l JavaScript -e 'function run(args) {
    ObjC.import("Foundation");
    var url = $.NSURL.URLByResolvingAliasFileAtURLOptionsError($.NSURL.fileURLWithPath(args[0]), 768, null);
    return url.isNil() ? "" : ObjC.unwrap(url.path);
  }' "$DESKTOP_ALIAS" 2>/dev/null || true)"
  [[ "$resolves_to" == "$APP_TARGET" ]] || alias_stat=""
fi
sudo /bin/mv "$APP_TARGET" "$PREVIOUS" || fail "Не удалось сохранить исходное приложение."
if ! sudo /bin/mv "$APP_STAGED" "$APP_TARGET"; then
  sudo /bin/mv "$PREVIOUS" "$APP_TARGET" || fail "Не удалось вернуть приложение. Исходный пакет: $PREVIOUS"
  fail "Не удалось установить копию. Исходное приложение восстановлено."
fi
update_desktop_alias() {
  if [[ -n "$alias_stat" && -f "$DESKTOP_ALIAS" && ! -L "$DESKTOP_ALIAS" &&
        "$(stat -f '%d:%i:%m:%c:%z' "$DESKTOP_ALIAS" 2>/dev/null)" == "$alias_stat" ]]; then
    # Put the replacement on the same volume as the Desktop.
    local alias_tmp
    alias_tmp="$(mktemp -d "$HOME/Desktop/.vce-alias.XXXXXX")" || return 1
    if ! ln -s "$APP_TARGET" "$alias_tmp/link" || ! mv -f "$alias_tmp/link" "$DESKTOP_ALIAS"; then
      echo "Проверьте ярлык на рабочем столе. Приложение установлено в Программы." >&2
    fi
    rm -rf "$alias_tmp" || return 1
  fi
}
update_desktop_alias || echo "Не удалось обновить ярлык на рабочем столе."
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP_TARGET" >/dev/null 2>&1 || true
echo "[6/6] Запуск приложения и очистка старых процессов…"
open "$APP_TARGET" || fail "Не удалось открыть проверенное приложение. Предыдущий пакет: $PREVIOUS"

echo
echo "✅ Готово. При закрытии приложения сервер будет завершаться."
echo "При следующем запуске приложение сначала очистит осиротевшие процессы этого проекта."
echo "Журнал сервера: $HOME/Library/Logs/VideoContext Engine/server.log"
echo "Резервная копия приложения: $PREVIOUS"
echo "Настройки и исходный Python-файл движка не изменялись."
