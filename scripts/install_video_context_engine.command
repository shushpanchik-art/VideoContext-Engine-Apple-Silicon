#!/bin/bash
set -Eeuo pipefail
repo=https://github.com/shushpanchik-art/VideoContext-Engine-Apple-Silicon.git
pointer="$HOME/Library/Application Support/VideoContext Engine/project_path"
target="${VCE_PROJECT_DIR:-$HOME/VideoContext-Engine}"
old="$target"
if [[ -z "${VCE_PROJECT_DIR:-}" && -f "$pointer" ]]; then IFS= read -r old < "$pointer" || [[ -n "$old" ]]; fi
if [[ -d "$old/.git" || -f "$old/.git" ]]; then
  origin="$(git -C "$old" remote get-url origin)"
  case "${origin%.git}" in
    https://github.com/shushpanchik-art/VideoContext-Engine-Apple-Silicon|git@github.com:shushpanchik-art/VideoContext-Engine-Apple-Silicon) ;;
    *) if [[ -n "${VCE_PROJECT_DIR:-}" ]]; then echo "Другой Git origin: $old" >&2; exit 1; fi
       old="$HOME/VideoContext-Engine-Apple-Silicon"
       target="$old"
       if [[ -e "$old" ]]; then echo "Для отдельной установки укажите VCE_PROJECT_DIR." >&2; exit 1; fi ;;
  esac
fi
[[ "$(uname -s)/$(uname -m)" == Darwin/arm64 ]] || { echo 'Нужен Mac с Apple Silicon.' >&2; exit 1; }
echo "Проект: $old. При обновлении новая версия будет подготовлена рядом."
read -r -p 'Закройте приложение и остановите сервер. Введите STOP для установки: ' answer </dev/tty
[[ "$answer" == STOP ]] || { echo "Установка отменена."; exit 3; }
if [[ -e "$target" || "$target" != "$old" ]]; then
  project="$(mktemp -d "${target%/}.release.XXXXXX")"
else
  mkdir "$target"
  project="$target"
fi
# The checkout and venv stay at their final absolute path, even on updates.
echo "Каталог новой установки: $project"
trap 'rm -rf "$project"' EXIT
git clone --branch main --single-branch --no-checkout "$repo" "$project"
revision="$(git -C "$project" rev-parse refs/remotes/origin/main)"
git -C "$project" checkout --detach "$revision"
echo "Ревизия: $revision"
trap - EXIT
exec bash "$project/scripts/install_vce_clean.command" --checkout "$old"
