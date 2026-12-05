#!/bin/bash
set -Eeuo pipefail
source_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
pointer="$HOME/Library/Application Support/VideoContext Engine/project_path"
fail() { echo "$*" >&2; exit 1; }
export PATH="/opt/homebrew/bin:/opt/homebrew/sbin:$PATH"
[[ "$(uname -s)/$(uname -m)" == Darwin/arm64 ]] || fail 'Нужен Mac с Apple Silicon.'
command -v brew >/dev/null || fail 'Установите Homebrew.'
xcode-select -p >/dev/null && xcrun --find swiftc >/dev/null || fail 'Установите Xcode Command Line Tools.'
mode=clean
if [[ "$#" == 3 && "$1" == --checkout ]]; then
  old="$2"
  project="$3"
  mode=update
else
  [[ "$#" == 0 && -f "$source_dir/.vce-distribution" && ! -e "$source_dir/.git" && ! -e "$source_dir/.venv" ]] ||
    fail 'Запустите установщик из распакованного ZIP.'
  project="$HOME/VideoContext-Engine-Apple-Silicon"
  old="$project"
  if [[ -f "$pointer" ]]; then IFS= read -r old < "$pointer" || [[ -n "$old" ]]; fi
  if [[ ! -d "$old" && -f "$HOME/VideoContext-Engine/VideoContextEngine_v3.19.py" ]]; then old="$HOME/VideoContext-Engine"; fi
  echo "Предыдущий проект останется на месте. Настройки берутся из $old."
  read -r -p 'Закройте приложение и остановите сервер. Введите CLEAN для установки: ' answer </dev/tty
  [[ "$answer" == CLEAN ]] || { echo "Установка отменена."; exit 3; }
fi
if /usr/sbin/lsof -nP -iTCP:7555 -sTCP:LISTEN >/dev/null || /usr/bin/pgrep -x VideoContextStatusBar >/dev/null; then
  fail 'Закройте приложение и остановите сервер.'
fi
if [[ -e "$project" || "$project" != "$old" ]]; then
  project="$(mktemp -d "${project%/}.release.XXXXXX")"
else
  mkdir "$project"
fi
project="$(cd "$project" && pwd -P)"
created="$(stat -f '%d:%i' "$project")"
discard_inactive_project() {
  local active=""
  [[ ! -L "$project" && "$(stat -f '%d:%i' "$project" 2>/dev/null)" == "$created" ]] || return 0
  [[ ! -e "$project/.vce-install-recovery" ]] || return 0
  if [[ -e "$pointer" || -L "$pointer" ]]; then
    [[ -f "$pointer" && -r "$pointer" ]] || return 0
    IFS= read -r active < "$pointer" || [[ -n "$active" ]] || return 0
    [[ ! "$active" -ef "$project" ]] || return 0
  fi
  rm -rf "$project"
}
trap discard_inactive_project EXIT
case "$project/" in "$source_dir/"*) fail 'Распакуйте ZIP вне целевой папки.' ;; esac
echo "Новый проект: $project"
/usr/bin/ditto "$source_dir" "$project"
if [[ "$mode" == clean ]]; then touch "$project/.vce-clean-install"; fi
brew list --versions python@3.11 >/dev/null || brew install python@3.11
brew list --versions ffmpeg >/dev/null || brew install ffmpeg
if [[ "$mode" == update ]]; then
  read -r -p 'Установить Tesseract и дополнительные языковые данные? [Y/n] ' answer </dev/tty
  if [[ ! "$answer" =~ ^[Nn]$ ]]; then
    brew list --versions tesseract >/dev/null || brew install tesseract
    if brew info --formula tesseract-lang >/dev/null; then brew list --versions tesseract-lang >/dev/null || brew install tesseract-lang; fi
  fi
fi
python="$(brew --prefix python@3.11)/bin/python3.11"
"$python" -m venv "$project/.venv"
python="$project/.venv/bin/python"
"$python" -m pip install -r "$project/requirements.txt" -r "$project/requirements-apple-silicon.txt"
"$python" -m pip check
if [[ -f "$old/videocontext_settings.json" ]]; then
  cp -p "$old/videocontext_settings.json" "$project/videocontext_settings.json"
else
  cp "$project/config/videocontext_settings.apple_silicon.example.json" "$project/videocontext_settings.json"
fi
"$python" "$project/macos/installer.py" overlay "$old" "$project"
VCE_PROJECT_DIR="$project" bash "$project/scripts/install_vce_recognition_languages_patch.command"
"$python" -m py_compile "$project/VideoContextEngine_v3.19.py"
if [[ "$mode" == update ]]; then
  "$python" -m unittest discover -s "$project/tests" -p test_vce_recognition_languages_patch.py
fi
VCE_PROJECT_DIR="$project" bash "$project/macos/install_video_context_mac.command" --prepared "$mode"
trap - EXIT
