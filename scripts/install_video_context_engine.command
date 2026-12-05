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
# This checkout contains source only. The common ZIP/update step owns the
# final project directory and creates its venv there.
checkout="$(mktemp -d "${TMPDIR:-/tmp}/vce-checkout.XXXXXX")"
trap 'rm -rf "$checkout"' EXIT
git clone --branch main --single-branch --no-checkout "$repo" "$checkout"
revision="$(git -C "$checkout" rev-parse refs/remotes/origin/main)"
git -C "$checkout" checkout --detach "$revision"
echo "Ревизия: $revision"
bash "$checkout/scripts/install_vce_clean.command" --checkout "$old" "$target"
