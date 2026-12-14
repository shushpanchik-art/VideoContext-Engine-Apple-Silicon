#!/bin/bash
# Diagnose FFmpeg without editing signed resources or signaling processes.
set -Eeuo pipefail

APP="${VCE_APP:-/Applications/VideoContext Engine.app}"
RESOURCES="$APP/Contents/Resources"
LAUNCHER="$RESOURCES/start_server.command"

fail() { printf 'ОШИБКА: %s\n' "$*" >&2; exit 1; }

[[ -f "$LAUNCHER" ]] || fail "Не найден launcher: $LAUNCHER"
if [[ -d "$RESOURCES/runtime" || -e "$RESOURCES/embedded_runtime.py" ]]; then
  [[ $# -eq 0 ]] || fail "Автономный пакет обновляется целиком."
  /usr/bin/codesign --verify --deep --strict "$APP"
  for binary in ffmpeg ffprobe; do
    [[ -x "$RESOURCES/media/$binary" ]] || fail "В подписанном пакете отсутствует $binary."
    "$RESOURCES/media/$binary" -version | /usr/bin/sed -n '1p'
  done
  exit 0
fi

[[ $# -eq 0 ]] || fail "Использование: $0"
if ! /usr/bin/grep -Fq -- '${1:-}" == "--resolve-project"' "$LAUNCHER" ||
   ! /usr/bin/grep -Fq 'VCE_HOMEBREW_GUI_PATH_V1' "$LAUNCHER"; then
  fail "Launcher требует обновления. Подготовьте подписанную копию из актуального checkout."
fi
project="$(/bin/bash "$LAUNCHER" --resolve-project)" || fail "Не удалось определить checkout."
[[ -f "$project/VideoContextEngine_v3.19.py" ]] || fail "Не найден движок: $project"
export PATH="/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/local/sbin:$PATH"
for binary in ffmpeg ffprobe; do
  command -v "$binary" || fail "Не найден $binary."
done
