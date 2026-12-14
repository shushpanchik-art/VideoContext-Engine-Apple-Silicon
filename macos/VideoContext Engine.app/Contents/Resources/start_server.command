#!/bin/bash
set -u
SCRIPT_DIR="$(cd "$(/usr/bin/dirname "$0")" && pwd -P)" || exit 78
BUNDLED_ENGINE="$SCRIPT_DIR/Engine"
PROJECT_PATH_FILE="$HOME/Library/Application Support/VideoContext Engine/project_path"
if [[ "${1:-}" == "--embedded" || -e "$SCRIPT_DIR/embedded_runtime.py" || -d "$SCRIPT_DIR/runtime" || -d "$BUNDLED_ENGINE" ]]; then
  set -e
  umask 077
  if [[ "${1:-}" == "--embedded" ]]; then shift; fi
  for binary in runtime/bin/python3.11 media/ffmpeg media/ffprobe; do
    [[ -x "$SCRIPT_DIR/$binary" ]] || { echo "Missing $binary" >&2; exit 78; }
  done
  [[ -f "$SCRIPT_DIR/embedded_runtime.py" && -f "$BUNDLED_ENGINE/VideoContextEngine_v3.19.py" ]] || exit 78
  if [[ "${1:-}" == "--resolve-project" ]]; then printf '%s\n' "$BUNDLED_ENGINE"; exit 0; fi
  export VCE_SETTINGS_FILE="$HOME/Library/Application Support/VideoContext Engine/settings.json"
  unset VCE_LEGACY_SETTINGS_FILE
  if [[ ! -e "$VCE_SETTINGS_FILE" && -f "$PROJECT_PATH_FILE" ]]; then
    IFS= read -r old < "$PROJECT_PATH_FILE" || [[ -n "$old" ]] || exit 78
    [[ "$old" = /* ]] || exit 78
    export VCE_LEGACY_SETTINGS_FILE="$old/videocontext_settings.json"
  fi
  export PATH="$SCRIPT_DIR/media:/usr/bin:/bin:/usr/sbin:/sbin"
  export PYTORCH_ENABLE_MPS_FALLBACK=1
  export NUMBA_CACHE_DIR="$HOME/Library/Caches/VideoContext Engine/numba"
  cache="$HOME/Library/Caches/VideoContext Engine"
  export TMPDIR="$cache/Temporary"
  mkdir -p "$NUMBA_CACHE_DIR" "$TMPDIR"
  cd -P "$TMPDIR"
  [[ "$PWD" == "$TMPDIR" && -O "$PWD" ]] || exit 78
  exec "$SCRIPT_DIR/runtime/bin/python3.11" -I -S -B -u "$SCRIPT_DIR/embedded_runtime.py"
fi
if [[ -n "${VCE_PROJECT_DIR:-}" ]]; then
  PROJECT_DIR="$VCE_PROJECT_DIR"
elif [[ -f "$PROJECT_PATH_FILE" ]]; then
  IFS= read -r PROJECT_DIR < "$PROJECT_PATH_FILE"
elif [[ -f "$HOME/VideoContext-Engine/VideoContextEngine_v3.19.py" ]]; then
  PROJECT_DIR="$HOME/VideoContext-Engine"
elif [[ -f "$HOME/Downloads/VideoContext-Engine/VideoContextEngine_v3.19.py" ]]; then
  PROJECT_DIR="$HOME/Downloads/VideoContext-Engine"
else
  PROJECT_DIR="$HOME/VideoContext-Engine"
fi
if [[ "${1:-}" == "--resolve-project" ]]; then
  printf '%s\n' "$PROJECT_DIR"
  exit 0
fi
ENGINE="$PROJECT_DIR/VideoContextEngine_v3.19.py"
PYTHON="$PROJECT_DIR/.venv/bin/python"

show_error() {
  /usr/bin/osascript -e "display dialog \"$1\" buttons {\"OK\"} default button 1 with icon stop" >/dev/null 2>&1 || true
  echo "$1"
}

if [[ ! -d "$PROJECT_DIR" ]]; then
  show_error "Не найдена папка проекта: $PROJECT_DIR"
  echo "Нажми Enter для закрытия окна."; read -r || true; exit 1
fi
if [[ ! -x "$PYTHON" ]]; then
  show_error "Не найден Python из .venv: $PYTHON. Восстанови виртуальное окружение проекта."
  echo "Нажми Enter для закрытия окна."; read -r || true; exit 1
fi
if [[ ! -f "$ENGINE" ]]; then
  show_error "Не найден файл движка: $ENGINE"
  echo "Нажми Enter для закрытия окна."; read -r || true; exit 1
fi

cd "$PROJECT_DIR" || exit 1
source "$PROJECT_DIR/.venv/bin/activate"

# VCE_HOMEBREW_GUI_PATH_V1
# LaunchServices does not load interactive shell profiles, so GUI-launched apps
# otherwise miss Homebrew's binaries (notably ffmpeg used by Whisper).
export PATH="/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/local/sbin:${PATH:-/usr/bin:/bin:/usr/sbin:/sbin}"
hash -r 2>/dev/null || true

if ! command -v ffmpeg >/dev/null 2>&1; then
  show_error "Не найден ffmpeg в PATH приложения. Проверь /opt/homebrew/bin/ffmpeg или выполни в Terminal: brew install ffmpeg."
  exit 1
fi
if ! command -v ffprobe >/dev/null 2>&1; then
  show_error "Не найден ffprobe в PATH приложения. Переустанови FFmpeg командой: brew install ffmpeg."
  exit 1
fi
echo "FFmpeg: $(command -v ffmpeg)"
echo "FFprobe: $(command -v ffprobe)"
export PYTORCH_ENABLE_MPS_FALLBACK=1
export SSL_CERT_FILE="$(python -m certifi 2>/dev/null || true)"
if [[ -n "$SSL_CERT_FILE" && -f "$SSL_CERT_FILE" ]]; then export REQUESTS_CA_BUNDLE="$SSL_CERT_FILE"; else unset SSL_CERT_FILE REQUESTS_CA_BUNDLE; fi

echo "============================================"
echo " VideoContext Engine v3.19 — локальный запуск"
echo " Проект: $PROJECT_DIR"
echo " Web UI: http://127.0.0.1:7555/ui"
echo " Остановка сервера: Ctrl+C"
echo "============================================"
# VCE_MANAGED_ENGINE_PROCESS_LIFECYCLE_V1
exec "$PYTHON" "$ENGINE"
