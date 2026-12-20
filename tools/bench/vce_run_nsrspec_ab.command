#!/bin/bash
# Deterministic NSR A/B: MLX/Metal baseline, then llama.cpp/Metal; Whisper remains PyTorch/MPS.
# The private forensic bundle stays local unless an explicit upload is requested.
set -Eeuo pipefail
umask 077
IFS=$'\n\t'

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${VCE_ROOT:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
VIDEO="${VCE_VIDEO:-}"
APP="${VCE_APP:-/Applications/VideoContext Engine.app}"
API="${VCE_API_URL:-http://127.0.0.1:7555}"
OUT_PARENT="${VCE_OUT_PARENT:-$HOME/Downloads/VCE_forensic_runs_NSRSPEC_AB}"
DIAGNOSTIC_LLAMA_CPP="${VCE_DIAGNOSTIC_LLAMA_CPP:-0}"
SERVER_LOG=""

fail() { printf '\nОШИБКА: %s\n' "$*" >&2; exit 2; }
note() { printf '\n[VCE NSRSPEC A/B] %s\n' "$*"; }
usage() { echo "Usage: $0 [--root PATH] [--video PATH] [--app PATH] [--api URL] [--settings PATH] [--out-parent PATH] [--server-log PATH] [--diagnostic-llama-cpp]"; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --root) [[ $# -ge 2 ]] || fail "--root требует путь"; ROOT="$2"; shift 2 ;;
    --video) [[ $# -ge 2 ]] || fail "--video требует путь"; VIDEO="$2"; shift 2 ;;
    --app) [[ $# -ge 2 ]] || fail "--app требует путь"; APP="$2"; shift 2 ;;
    --api) [[ $# -ge 2 ]] || fail "--api требует URL"; API="$2"; shift 2 ;;
    --settings) [[ $# -ge 2 ]] || fail "--settings требует путь"; SETTINGS_OVERRIDE="$2"; shift 2 ;;
    --out-parent) [[ $# -ge 2 ]] || fail "--out-parent требует путь"; OUT_PARENT="$2"; shift 2 ;;
    --server-log) [[ $# -ge 2 ]] || fail "--server-log требует путь"; SERVER_LOG="$2"; shift 2 ;;
    --diagnostic-llama-cpp) DIAGNOSTIC_LLAMA_CPP=1; shift ;;
    --help|-h) usage; exit 0 ;;
    *) fail "Неизвестный аргумент: $1" ;;
  esac
done
ROOT="$(cd "$ROOT" 2>/dev/null && pwd)" || fail "Не найден каталог проекта: $ROOT"
SETTINGS="${SETTINGS_OVERRIDE:-${VCE_SETTINGS:-$ROOT/videocontext_settings.json}}"
PY="$ROOT/.venv/bin/python"
OBSERVER="$ROOT/tools/bench/vce_observed_llama_cpp_run.py"

MTMD_INSTALLER="$ROOT/tools/bench/install_vce_mtmd_loader_fix.py"
MTMD_INSTALLER_BLOB_SHA=""
STAMP="$(date '+%Y%m%d_%H%M%S')"
OUT_ROOT="$OUT_PARENT/$STAMP"
ORIGINAL_API_SETTINGS="$OUT_ROOT/active_settings_before.json"
DROPBOX_REMOTE="${VCE_DROPBOX_REMOTE:-}"
DROPBOX_BASE="${VCE_DROPBOX_BASE:-}"
UPLOAD_PRIVATE="${VCE_UPLOAD_PRIVATE_REPORTS:-0}"
UPLOAD_AUTHORIZED=0
LLAMA_CPP_PINNED_COMMIT="1dd04befbaf1277853eb188cc4513d6089a931dd"
VLM_HF_REPO_REVISION="f982a07559d4a2f6c8744d840bf6fccab30eea96"
API_READY=0
RESTORE_DONE=0
RESTORE_STATUS="not_attempted"
UPLOAD_DONE=0
RUN1_EXIT=99
RUN2_EXIT=99
RUN2_DIAGNOSTIC=0

verify_original_settings() {
  if [[ ! -f "$ORIGINAL_API_SETTINGS" ]]; then
    RESTORE_DONE=1
    RESTORE_STATUS="not_needed"
    return 0
  fi
  if "$PY" - "$API" "$ORIGINAL_API_SETTINGS" "$OUT_ROOT/settings_restore_report.json" <<'PY'
import json
import sys
import urllib.request
from pathlib import Path

api, snapshot, report_path = sys.argv[1:]
original = json.loads(Path(snapshot).read_bytes())
dynamic = {"ffmpeg_ocr_available", "ffmpeg_ocr_reason", "recognition_language_options", "qwen35_text_stage_note"}
try:
    with urllib.request.urlopen(api.rstrip("/") + "/api/v1/ui-settings", timeout=10) as response:
        current = json.load(response)
    mismatches = sorted(key for key, value in original.items()
                        if key not in dynamic and (key not in current or current[key] != value))
    report = {"status": "passed" if not mismatches else "unverified", "mismatched_keys": mismatches}
except (OSError, ValueError, TypeError) as error:
    report = {"status": "unverified", "error": str(error)}
Path(report_path).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
raise SystemExit(0 if report["status"] == "passed" else 1)
PY
  then
    RESTORE_DONE=1
    RESTORE_STATUS="passed"
    return 0
  fi
  RESTORE_STATUS="unverified"
  return 1
}

upload_forensic_bundle() {
  [[ "$UPLOAD_DONE" == "1" ]] && return 0
  [[ -d "$OUT_ROOT" ]] || return 0
  local archive="$OUT_PARENT/VCE_NSRSPEC_AB_$STAMP.zip"
  local staging
  staging="$(mktemp -d "$OUT_PARENT/.vce-forensics.XXXXXXXX")" || return 1
  if ! (
    trap 'rm -rf "$staging"' EXIT
    local copy="$staging/$STAMP"
    /usr/bin/ditto "$OUT_ROOT" "$copy" || exit 1
    if [[ -z "$(find "$copy" -type f ! -name 'SHA256SUMS.txt' -print -quit)" ]]; then
      note "Нет файлов для forensic ZIP."
      exit 1
    fi
    (cd "$copy" && find . -type f ! -name "SHA256SUMS.txt" -exec shasum -a 256 {} + > SHA256SUMS.txt) || exit 1
    /usr/bin/ditto -c -k --sequesterRsrc --keepParent "$copy" "$staging/report.zip" || exit 1
    /bin/ln "$staging/report.zip" "$archive" || exit 1
  ); then
    return 1
  fi
  if [[ "$UPLOAD_AUTHORIZED" != "1" ]]; then
    note "Приватный forensic ZIP сохранён локально: $archive"
    UPLOAD_DONE=1
    return 0
  fi
  # Re-read the remote bytes. Equal file sizes do not establish integrity.
  local destination="$DROPBOX_REMOTE:$DROPBOX_BASE"
  local remote_file="$destination/$(basename "$archive")"
  local local_sha remote_sha
  local_sha="$(shasum -a 256 "$archive" | awk '{print $1}')" || return 1
  rclone copyto "$archive" "$remote_file" --immutable --progress || return 1
  remote_sha="$(rclone cat "$remote_file" | shasum -a 256 | awk '{print $1}')" || return 1
  if [[ ! "$local_sha" =~ ^[0-9a-f]{64}$ || "$remote_sha" != "$local_sha" ]]; then
    note "Контрольная сумма Dropbox не совпала; локальный ZIP сохранён: $archive"
    return 1
  fi
  UPLOAD_DONE=1
  printf 'DROPBOX_UPLOAD=SUCCESS\nDROPBOX_PATH=%s\nDROPBOX_SHA256=%s\n' "$remote_file" "$remote_sha"
}

finish() {
  local status=$?
  local restore_status=0
  local upload_status=0
  trap - EXIT
  if [[ "$RESTORE_DONE" != "1" ]]; then
    set +e
    verify_original_settings
    restore_status=$?
    set -e
    if [[ "$restore_status" -ne 0 ]]; then
      note "Настройки не подтверждены через живой API; файлы VCE не перезаписываются."
      if [[ "$status" -eq 0 ]]; then status=2; fi
    fi
  fi
  if [[ -d "$OUT_ROOT" ]]; then
    printf 'analysis_exit_code=%s\nsettings_restore_status=%s\nvideo_path=%s\nprivate_upload_requested=%s\n' "$status" "$RESTORE_STATUS" "$VIDEO" "$UPLOAD_PRIVATE" > "$OUT_ROOT/finalization_status.txt" || true
    set +e
    upload_forensic_bundle
    upload_status=$?
    set -e
    if [[ "$upload_status" -ne 0 ]]; then
      note "Не удалось завершить ZIP или подтверждение отправки; исходные файлы остались в $OUT_ROOT."
      if [[ "$status" -eq 0 ]]; then status=2; fi
    fi
  fi
  exit "$status"
}
mkdir -p "$OUT_PARENT"
mkdir "$OUT_ROOT" || fail "Каталог запуска уже существует: $OUT_ROOT"
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP
exec > >(tee -a "$OUT_ROOT/launcher.log") 2>&1

if [[ -n "${VCE_PREFLIGHT_LOG:-}" && -f "$VCE_PREFLIGHT_LOG" ]]; then
  /bin/cp -p "$VCE_PREFLIGHT_LOG" "$OUT_ROOT/llama_json_smoke_preflight.log"
  note "Короткий llama.cpp JSON smoke test включён в forensic bundle."
fi

[[ "$(uname -s)" == Darwin && "$(uname -m)" == arm64 ]] || fail "Нужен macOS на Apple Silicon."
[[ -d "$APP" ]] || fail "Не найдено приложение: $APP"
[[ -f "$VIDEO" ]] || fail "Не найден видеофайл: $VIDEO"
[[ -x "$PY" ]] || fail "Не найден Python проекта: $PY"
[[ -f "$SETTINGS" ]] || fail "Не найден файл настроек: $SETTINGS"
command -v curl >/dev/null 2>&1 || fail "Не найден curl."
command -v git >/dev/null 2>&1 || fail "Не найден git."
command -v ffprobe >/dev/null 2>&1 || fail "Не найден ffprobe. Установи FFmpeg."
if [[ "$UPLOAD_PRIVATE" == "1" ]]; then
  [[ -n "$DROPBOX_REMOTE" && -n "$DROPBOX_BASE" ]] ||
    fail "Для отправки приватного архива укажите VCE_DROPBOX_REMOTE и VCE_DROPBOX_BASE."
  command -v rclone >/dev/null 2>&1 || fail "Запрошена отправка, но rclone не установлен."
  [[ "$(rclone config show "$DROPBOX_REMOTE" 2>/dev/null | awk -F ' = ' '$1 == "type" {print $2; exit}')" == dropbox ]] ||
    fail "Запрошенный remote не подтверждён как Dropbox."
  UPLOAD_AUTHORIZED=1
fi

note "Использую MTMD installer из проверяемого checkout."
[[ -f "$MTMD_INSTALLER" ]] || fail "Не найден MTMD installer: $MTMD_INSTALLER"
MTMD_INSTALLER_BLOB_SHA="$(git -C "$ROOT" rev-parse HEAD:tools/bench/install_vce_mtmd_loader_fix.py)" ||
  fail "MTMD installer отсутствует в закреплённом checkout."
[[ "$(git -C "$ROOT" hash-object --no-filters "$MTMD_INSTALLER")" == "$MTMD_INSTALLER_BLOB_SHA" ]] ||
  fail "Рабочий MTMD installer отличается от Git."
[[ ! -d "$APP/Contents/Resources/runtime" ]] || fail "A/B требует отдельного проверенного legacy-окружения; signed runtime не меняется."
RESOLVER="$APP/Contents/Resources/start_server.command"
[[ -f "$RESOLVER" ]] &&
  /usr/bin/grep -Fq -- '${1:-}" == "--resolve-project"' "$RESOLVER" &&
  [[ "$(/bin/bash "$RESOLVER" --resolve-project)" == "$ROOT" ]] ||
  fail "Выбранное приложение использует другой checkout."
WATCHDOG="$ROOT/tools/bench/vce_runtime_watchdog.py"
[[ -f "$WATCHDOG" ]] || fail "Не найден watchdog в checkout: $WATCHDOG"
[[ -f "$ROOT/tools/bench/vce_observed_llama_cpp_run.py" ]] || fail "Не найден observer: $ROOT/tools/bench/vce_observed_llama_cpp_run.py"

# The .pth hook is installed only for a stopped local app and its specified API.
if [[ "$API" =~ ^http://(127[.]0[.]0[.]1|localhost)(:([0-9]{1,5}))?/?$ ]]; then
  API_PORT="${BASH_REMATCH[3]:-80}"
else
  fail "Укажите локальный HTTP API на 127.0.0.1 или localhost."
fi
(( 10#$API_PORT >= 1 && 10#$API_PORT <= 65535 )) || fail "Недопустимый порт API."
API="${API%/}"
API_PIDS="$(/usr/sbin/lsof -nP -tiTCP:"$API_PORT" -sTCP:LISTEN 2>/dev/null || true)"
APP_PIDS="$(/usr/bin/pgrep -f "$APP/Contents/MacOS/" 2>/dev/null || true)"
if [[ -n "$API_PIDS" || -n "$APP_PIDS" ]] || curl -fsS --max-time 2 "$API/openapi.json" >/dev/null 2>&1; then
  printf 'API listener PID(s): %s\n' "${API_PIDS:-не обнаружены}"
  printf 'VideoContext Engine PID(s): %s\n' "${APP_PIDS:-не обнаружены}"
  fail "VideoContext Engine ещё работает. Заверши приложение через VideoContext Engine → Quit (⌘Q), дождись закрытия API на порту $API_PORT и запусти команду снова. Нельзя подключить .pth-хук к уже работающему Python-процессу."
fi

note "Ставлю venv-scoped mtmd resolver hook до запуска API."
"$PY" "$MTMD_INSTALLER" --report "$OUT_ROOT/mtmd_installer_report.json"

note "Запускаю нативное приложение VideoContext Engine."
open -a "$APP"

note "Жду локальный API $API (до 120 секунд)."
API_READY=0
for _ in $(seq 1 60); do
  if curl -fsS --max-time 2 "$API/openapi.json" >/dev/null 2>&1; then API_READY=1; break; fi
  sleep 2
done
[[ "$API_READY" == "1" ]] || fail "Локальный API не поднялся. Проверь ~/Library/Logs/VideoContext Engine/server.log."

# API and settings schema preflight happens before either video request.
"$PY" - "$API" "$ORIGINAL_API_SETTINGS" <<'PY'
import json
import sys
import urllib.request
from pathlib import Path

api, snapshot = sys.argv[1:]
def get(path):
    with urllib.request.urlopen(api.rstrip("/") + path, timeout=15) as response:
        return json.load(response)

spec = get("/openapi.json")
operation = spec.get("paths", {}).get("/api/v1/analyze", {}).get("post", {})
schema = operation.get("requestBody", {}).get("content", {}).get("multipart/form-data", {}).get("schema", {})
ref = schema.get("$ref")
if ref:
    schema = spec.get("components", {}).get("schemas", {}).get(ref.rsplit("/", 1)[-1], {})
props = schema.get("properties", {})
if "runtime_profile" not in props:
    raise SystemExit("STOP: API lacks runtime_profile; no video was submitted.")
settings = get("/api/v1/ui-settings")
required = {
    "inference_backend", "enable_ocr_cache", "llama_cpp_vlm_model", "llama_cpp_vlm_mmproj",
    "llama_cpp_vlm_context", "llama_cpp_text_llm_model", "vlm_model", "text_llm_model",
}
missing = sorted(required - set(settings))
if missing:
    raise SystemExit("STOP: API lacks A/B settings: " + ", ".join(missing))
Path(snapshot).write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print("API runtime_profile + MLX/llama.cpp setting schema: verified")
print("Original active settings snapshot:", snapshot)
PY

# Verify the pinned llama.cpp fork and the exact package-native library pair.
"$PY" - "$LLAMA_CPP_PINNED_COMMIT" <<'PY'
import ctypes.util
import importlib.metadata
import json
import sys
from pathlib import Path
import llama_cpp
import llama_cpp.llama_cpp as llama_core
import llama_cpp.mtmd_cpp as mtmd_cpp

expected_commit = sys.argv[1]
try:
    dist = importlib.metadata.distribution("llama-cpp-python")
    direct_url = json.loads(dist.read_text("direct_url.json") or "{}")
except Exception as exc:
    raise SystemExit(
        "STOP: llama-cpp-python has no PEP 610 direct_url.json; reinstall from "
        "requirements-llama-cpp-metal.txt pinned to " + expected_commit + ". " + repr(exc)
    )
actual_commit = (direct_url.get("vcs_info") or {}).get("commit_id")
if actual_commit != expected_commit:
    raise SystemExit(
        f"STOP: installed llama-cpp-python commit={actual_commit!r}; expected pinned commit={expected_commit}. "
        "Reinstall with CMAKE_ARGS='-DGGML_METAL=on' FORCE_CMAKE=1 python -m pip install "
        "--force-reinstall --no-cache-dir -r requirements-llama-cpp-metal.txt"
    )
if getattr(llama_cpp, "__version__", None) != "0.4.6":
    raise SystemExit(
        f"STOP: unexpected llama_cpp.__version__={getattr(llama_cpp, '__version__', None)!r}; "
        "expected 0.4.6 from the pinned fork."
    )
for name in ("mtmd", "llama", "ggml", "ggml-base"):
    resolved = ctypes.util.find_library(name)
    if resolved is not None:
        raise SystemExit(f"STOP: system find_library({name!r}) still resolves {resolved!r}.")
package_lib_dir = (Path(llama_cpp.__file__).resolve().parent / "lib").resolve()
loaded = {
    "llama": Path(str(llama_core._lib._name)).resolve(),
    "mtmd": Path(str(mtmd_cpp._libmtmd._name)).resolve(),
}
for name, path in loaded.items():
    if path.parent != package_lib_dir or not path.is_file():
        raise SystemExit(
            f"STOP: {name} loaded from {path}; expected a library in {package_lib_dir}. "
            "Reinstall the pinned fork into this project's .venv."
        )
expected_mtmd = (package_lib_dir / "libmtmd.dylib").resolve()
if loaded["mtmd"] != expected_mtmd:
    raise SystemExit(f"STOP: wrong libmtmd path {loaded['mtmd']}; expected {expected_mtmd}")
getattr(mtmd_cpp._libmtmd, "mtmd_get_video_config")
if not callable(getattr(llama_core, "llama_supports_gpu_offload", None)) or not llama_core.llama_supports_gpu_offload():
    raise SystemExit("STOP: pinned llama-cpp-python was built without Metal GPU offload.")
print(json.dumps({
    "status": "passed",
    "llama_cpp_version": llama_cpp.__version__,
    "llama_cpp_vcs_commit": actual_commit,
    "libllama_path": str(loaded["llama"]),
    "libmtmd_path": str(loaded["mtmd"]),
    "mtmd_get_video_config": "present",
    "metal_gpu_offload": True,
}, ensure_ascii=False))
PY

# Resolve the pinned model and projector; initialize the native MTMD context with the
# same 8B Q4 model, handler, GPU layers and context size used by LlamaCppEngine.load_model.
# HF Hub requests get finite network timeouts; public model downloads do not require HF_TOKEN.
export HF_HUB_ETAG_TIMEOUT="${HF_HUB_ETAG_TIMEOUT:-60}"
export HF_HUB_DOWNLOAD_TIMEOUT="${HF_HUB_DOWNLOAD_TIMEOUT:-120}"
set +e
"$PY" - "$OUT_ROOT/mtmd_context_preflight.json" "$LLAMA_CPP_PINNED_COMMIT" "$VLM_HF_REPO_REVISION" <<'PY'
import inspect
import importlib.metadata
import json
import sys
from pathlib import Path

report_path, expected_fork_commit, hf_revision = sys.argv[1:]
report = {
    "status": "failed",
    "code": "MTMD_CONTEXT_FAILED",
    "fork_expected_commit": expected_fork_commit,
    "hf_repo": "Qwen/Qwen3-VL-8B-Instruct-GGUF",
    "hf_revision": hf_revision,
    "model_filename": "Qwen3VL-8B-Instruct-Q4_K_M.gguf",
    "mmproj_filename": "mmproj-Qwen3VL-8B-Instruct-F16.gguf",
}
llm = None
handler = None
try:
    import llama_cpp
    import llama_cpp.mtmd_cpp as mtmd_cpp
    from llama_cpp import Llama
    try:
        from llama_cpp.llama_multimodal import Qwen3VLChatHandler
    except ImportError:
        from llama_cpp.llama_chat_format import Qwen3VLChatHandler

    report["llama_cpp_version"] = getattr(llama_cpp, "__version__", None)
    dist = importlib.metadata.distribution("llama-cpp-python")
    direct_url = json.loads(dist.read_text("direct_url.json") or "{}")
    report["llama_cpp_vcs_commit"] = (direct_url.get("vcs_info") or {}).get("commit_id")
    report["mtmd_cpp_module_path"] = str(Path(mtmd_cpp.__file__).resolve())
    native_mtmd_path = Path(str(mtmd_cpp._libmtmd._name)).resolve()
    report["libmtmd_path"] = str(native_mtmd_path)
    if not native_mtmd_path.is_file():
        raise FileNotFoundError("mtmd_cpp native library is not a file: " + str(native_mtmd_path))

    # Check both the Python mtmd_cpp bindings and their underlying symbols before
    # loading large model weights. The real context init below remains the definitive test.
    mtmd_required_symbols = ("mtmd_init_from_file", "mtmd_get_video_config")
    missing_mtmd_bindings = [
        name for name in mtmd_required_symbols
        if not callable(getattr(mtmd_cpp, name, None))
    ]
    missing_mtmd_native_symbols = []
    for name in mtmd_required_symbols:
        try:
            getattr(mtmd_cpp._libmtmd, name)
        except AttributeError:
            missing_mtmd_native_symbols.append(name)
    report["mtmd_cpp_python_bindings"] = {
        name: callable(getattr(mtmd_cpp, name, None))
        for name in mtmd_required_symbols
    }
    report["mtmd_cpp_native_symbols"] = {
        name: name not in missing_mtmd_native_symbols
        for name in mtmd_required_symbols
    }
    if missing_mtmd_bindings or missing_mtmd_native_symbols:
        raise RuntimeError(
            "mtmd_cpp binding/native symbol mismatch; "
            f"missing_python={missing_mtmd_bindings}, "
            f"missing_native={missing_mtmd_native_symbols}"
        )

    signature = inspect.signature(Qwen3VLChatHandler.__init__)
    signature_parameters = signature.parameters
    accepts_arbitrary_kwargs = any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature_parameters.values()
    )
    report["qwen3vl_handler_signature"] = str(signature)
    report["qwen3vl_handler_accepts_kwargs"] = accepts_arbitrary_kwargs

    from huggingface_hub import hf_hub_download
    print("HF_PREFLIGHT: resolving pinned Qwen3-VL Q4 model; this may download several GB on first run.", flush=True)
    model_path = hf_hub_download(
        repo_id=report["hf_repo"],
        filename=report["model_filename"],
        revision=hf_revision,
    )
    report["model_path"] = str(Path(model_path).resolve())
    report["model_size_bytes"] = Path(model_path).stat().st_size
    print("HF_PREFLIGHT: model ready (" + str(report["model_size_bytes"]) + " bytes); resolving F16 mmproj.", flush=True)
    mmproj_path = hf_hub_download(
        repo_id=report["hf_repo"],
        filename=report["mmproj_filename"],
        revision=hf_revision,
    )
    report["mmproj_path"] = str(Path(mmproj_path).resolve())
    report["mmproj_size_bytes"] = Path(mmproj_path).stat().st_size
    print("HF_PREFLIGHT: model and mmproj files are present; initializing Qwen3-VL.", flush=True)
    if not Path(model_path).is_file() or not Path(mmproj_path).is_file():
        raise FileNotFoundError("Pinned HF model or mmproj did not resolve to a local file.")

    if "mmproj_path" in signature_parameters:
        init_keyword = "mmproj_path"
    elif accepts_arbitrary_kwargs:
        # Pinned JamePeng fork exposes (force_reasoning, add_vision_id, **kwargs)
        # and forwards **kwargs to MTMDChatHandler/MTMDBaseHandler, whose canonical
        # projector argument is mmproj_path. A VAR_KEYWORD signature is not rejection.
        init_keyword = "mmproj_path"
    elif "clip_model_path" in signature_parameters:
        init_keyword = "clip_model_path"
    else:
        raise TypeError(
            "Qwen3VLChatHandler accepts neither mmproj_path nor **kwargs: " + str(signature)
        )
    report["handler_init_keyword"] = init_keyword
    handler = Qwen3VLChatHandler(**{init_keyword: mmproj_path, "verbose": True, "use_gpu": True})
    report["handler_constructor"] = "passed"

    report["model_load"] = "started"
    llm = Llama(
        model_path=model_path,
        n_gpu_layers=-1,
        n_ctx=8192,
        verbose=True,
    )
    report["model_load"] = "passed"

    # Constructor alone only checks that the file exists. This call reaches
    # mtmd_init_from_file and capability detection against the loaded Qwen3-VL model.
    handler._init_mtmd_context(llm)
    report["mtmd_context"] = "passed"
    report["vision_capability"] = bool(getattr(handler, "is_support_vision", False))
    report["video_capability"] = bool(getattr(handler, "is_support_video", False))
    if not report["vision_capability"]:
        raise RuntimeError("The real mmproj initialized but reported no vision capability.")
    if not report["video_capability"]:
        raise RuntimeError("The real mmproj initialized but mtmd_cpp reported no video capability.")
    report["status"] = "passed"
    report["code"] = "MTMD_CONTEXT_READY"
except Exception as exc:
    report["error_type"] = type(exc).__name__
    report["error"] = str(exc)
    if report.get("model_load") == "passed":
        report["code"] = "MTMD_CONTEXT_FAILED"
    elif report.get("handler_init_keyword"):
        report["code"] = "VLM_MODEL_LOAD_FAILED"
    else:
        report["code"] = "REAL_MMPROJ_PREFLIGHT_FAILED"
finally:
    if handler is not None:
        try:
            handler.close()
        except Exception as close_exc:
            report.setdefault("cleanup_warnings", []).append("handler.close: " + repr(close_exc))
    if llm is not None:
        try:
            llm.close()
        except Exception as close_exc:
            report.setdefault("cleanup_warnings", []).append("llm.close: " + repr(close_exc))
Path(report_path).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps(report, ensure_ascii=False))
if report["status"] != "passed":
    print("STOP: " + report["code"] + ": " + str(report.get("error", "real mmproj preflight failed")), file=sys.stderr)
    raise SystemExit(42)
PY
MTMD_PREFLIGHT_EXIT=$?
set -e


# Whisper MPS DTW patch is required by the shared sequential profile.
"$PY" - <<'PY'
import inspect
import whisper.timing
source = inspect.getsource(whisper.timing)
if "x.cpu().double().numpy()" not in source:
    raise SystemExit("STOP: Whisper MPS DTW fix is not installed; no video was submitted.")
print("Whisper MPS DTW fix: verified")
PY

run_backend() {
  backend="$1"
  pass_dir="$2"
  mkdir -p "$pass_dir"
  note "Стартую $backend с воспроизводимым NSR профилем; активная настройка OCR cache сохраняется и записывается observer."
  set -- "$PY" "$WATCHDOG" --video "$VIDEO" --settings "$SETTINGS" --runner "$OBSERVER" --api-url "$API" --out-root "$pass_dir" --interval 1.0 --inference-backend "$backend" --observer-profile nsrspec --powermetrics --vmmap --sample-stacks
  if [[ -n "$SERVER_LOG" ]]; then
    set -- "$@" --server-log "$SERVER_LOG"
  fi
  "$@"
}

first_pass_ended() {
  "$PY" - "$OUT_ROOT/run1_mlx_metal" <<'PY'
import json
import sys
from pathlib import Path

summaries = list(Path(sys.argv[1]).glob("watchdog_*/watchdog_summary.json"))
if len(summaries) != 1:
    raise SystemExit(1)
try:
    watchdog = json.loads(summaries[0].read_bytes())
    observed = Path(watchdog["observed_run_directory"]).resolve(strict=True)
    if observed.parent != summaries[0].parent.resolve() / "observed_runs":
        raise ValueError("foreign observation")
    receipt = json.loads((observed / "response_summary.json").read_bytes())
    restore = json.loads((observed / "settings_restore.json").read_bytes())
    settled = receipt["request_outcome"] == "http_terminal" and restore["status"] in {"restored", "not_needed"}
except (OSError, ValueError, KeyError, TypeError):
    settled = False
raise SystemExit(0 if settled else 1)
PY
}

if [[ "$MTMD_PREFLIGHT_EXIT" -ne 0 ]]; then
  RUN1_EXIT=125
  RUN2_EXIT=125
  note "Реальный mmproj/MTMD preflight не прошёл. Оба анализа пропущены; видео не отправлялось."
else
  note "Прогон 1/2: mlx_metal (MLX/Metal VLM + Text LLM; PyTorch/MPS Whisper)."
  set +e
  run_backend "mlx_metal" "$OUT_ROOT/run1_mlx_metal"
  RUN1_EXIT=$?
  set -e
  printf 'RUN1_MLX_METAL_EXIT=%s\n' "$RUN1_EXIT"

  if [[ "$RUN1_EXIT" -ne 0 ]] && { [[ "$DIAGNOSTIC_LLAMA_CPP" != "1" ]] || ! first_pass_ended; }; then
    RUN2_EXIT=125
    note "Прогон 1 MLX baseline завершился ошибкой; llama.cpp пропущен. Диагностический запуск возможен только после подтверждённого завершения первого."
  else
    if [[ "$RUN1_EXIT" -ne 0 ]]; then
      RUN2_DIAGNOSTIC=1
      note "MLX baseline завершился ошибкой; llama.cpp запускается только для диагностики, не для A/B-сравнения."
    fi
    note "Прогон 2/2: llama_cpp_metal (GGUF VLM + Text LLM; PyTorch/MPS Whisper)."
    set +e
    run_backend "llama_cpp_metal" "$OUT_ROOT/run2_llama_cpp_metal"
    RUN2_EXIT=$?
    set -e
    printf 'RUN2_LLAMA_CPP_METAL_EXIT=%s\n' "$RUN2_EXIT"
  fi
fi

# Each observer restores its own fields. This outer check makes no writes.
verify_original_settings || fail "Живое восстановление не подтверждено. Проверь settings_restore_report.json."
note "Приватный архив будет сохранён при завершении."

"$PY" - "$OUT_ROOT/ab_summary.json" "$RUN1_EXIT" "$RUN2_EXIT" "$MTMD_INSTALLER_BLOB_SHA" "$MTMD_PREFLIGHT_EXIT" "$VIDEO" "$RUN2_DIAGNOSTIC" "$OUT_ROOT/run1_mlx_metal" "$OUT_ROOT/run2_llama_cpp_metal" <<'PY'
import json
import sys
from datetime import datetime
from pathlib import Path

path, run1, run2, mtmd_installer_blob_sha, preflight_exit, video_path, diagnostic_flag, run1_dir, run2_dir = sys.argv[1:]
run1_exit = int(run1)
run2_exit = int(run2)
preflight_exit_code = int(preflight_exit)
diagnostic_only = bool(int(diagnostic_flag))
# Compare common inputs, excluding per-request identity and backend selectors.
# The default observer omits both analysis prompts from multipart.
ANALYSIS_PROMPTS = ("visual_user_prompt", "summary_user_prompt")
NAME_PROMPT = "text_llm_name_reconciliation_prompt"
PROMPT_INPUTS = (*ANALYSIS_PROMPTS, NAME_PROMPT)

def read_comparison_inputs(run_dir, backend):
    root = Path(run_dir).resolve()
    summaries = list(root.glob("watchdog_*/watchdog_summary.json"))
    if len(summaries) != 1:
        return None
    try:
        watchdog = json.loads(summaries[0].read_bytes())
        observation = Path(watchdog["observed_run_directory"]).resolve(strict=True)
        if (observation.parent != summaries[0].parent.resolve() / "observed_runs"
                or not observation.name.startswith("run_") or watchdog["runner_exit_code"] != 0):
            return None
        request = json.loads((observation / "request_settings.json").read_bytes())
        restore = json.loads((observation / "settings_restore.json").read_bytes())
        if request.get("inference_backend") != backend or restore.get("status") not in {"restored", "not_needed"}:
            return None
        meta = json.loads((observation / "run_metadata.json").read_bytes())
        fields = request["effective_fields"]
        settings = request["backend_settings"]
        active = json.loads((observation / "active_server_settings_snapshot.json").read_bytes())
        if not all(isinstance(item, dict) for item in (fields, settings, active, meta)):
            return None
        job = request["job_id"]
        if (not isinstance(job, str) or not job or meta["job_id"] != job or fields.get("job_id", job) != job
                or meta["observer_profile"] != "nsrspec" or meta["inference_backend"] != backend
                or fields.get("inference_backend", backend) != backend
                or settings["inference_backend"] != backend or active["inference_backend"] != backend):
            return None
        cache = fields["enable_ocr_cache"]
        if type(cache) is not bool:
            return None
        digest = meta["video_sha256"]
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest.lower()):
            return None
        selectors = {"inference_backend", "llama_cpp_vlm_model", "llama_cpp_vlm_mmproj",
                     "llama_cpp_text_llm_model", "llama_cpp_text_context"}
        # Only explicitly sent nonempty multipart values prove the analysis
        # prompts here. An omitted or empty Form value may use a server default.
        # A settings snapshot or disk copy does not bind those defaults to this POST.
        prompts = {key: fields[key] for key in ANALYSIS_PROMPTS
                   if isinstance(fields.get(key), str) and fields[key]}
        if isinstance(active.get(NAME_PROMPT), str):
            prompts[NAME_PROMPT] = active[NAME_PROMPT]
        common = {
            "form": {k: v for k, v in fields.items() if k not in {"job_id", "inference_backend", *ANALYSIS_PROMPTS}},
            "profile": {k: v for k, v in settings.items() if k not in selectors},
        }
        return {"cache": cache, "video": digest.lower(),
                "common": json.dumps(common, sort_keys=True), "prompts": prompts}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None

first = read_comparison_inputs(run1_dir, "mlx_metal")
second = read_comparison_inputs(run2_dir, "llama_cpp_metal")
pair_present = first is not None and second is not None
ocr_cache_values_match = pair_present and first["cache"] == second["cache"]
video_sha256_match = pair_present and first["video"] == second["video"]
missing_inputs = {}
for label, record in (("run1", first), ("run2", second)):
    if record is None:
        missing_inputs[label] = ["comparison_receipt"]
    else:
        missing = [name for name in PROMPT_INPUTS if name not in record["prompts"]]
        if missing:
            missing_inputs[label] = missing

known_mismatches = []
parameter_mismatches = []
if pair_present:
    if not video_sha256_match:
        known_mismatches.append("video_sha256")
    if not ocr_cache_values_match:
        known_mismatches.append("enable_ocr_cache")
    if first["common"] != second["common"]:
        parameter_mismatches.append("common_request_or_profile")
    for name in PROMPT_INPUTS:
        if (name in first["prompts"] and name in second["prompts"]
                and first["prompts"][name] != second["prompts"][name]):
            parameter_mismatches.append(name)
known_mismatches.extend(parameter_mismatches)
comparison_parameters_match = False if parameter_mismatches else (None if missing_inputs else True)
evidence_status = ("known_mismatch" if known_mismatches
                   else "evidence_incomplete" if missing_inputs else "verified_match")
if preflight_exit_code != 0:
    run2_skipped_reason = "MTMD real-model preflight failed; neither analysis pass was submitted."
elif run1_exit != 0 and not diagnostic_only:
    run2_skipped_reason = "MLX baseline did not finish successfully; llama.cpp comparison pass was skipped."
elif diagnostic_only:
    run2_skipped_reason = "Diagnostic-only llama.cpp pass; MLX baseline failed, so no A/B comparison is valid."
else:
    run2_skipped_reason = None
data = {
    "created_at": datetime.now().astimezone().isoformat(),
    "mtmd_installer_blob_sha": mtmd_installer_blob_sha,
    "video_path": video_path,
    "baseline_gate_for_llama_cpp": not diagnostic_only,
    "diagnostic_only": diagnostic_only,
    "comparison_result_valid": (preflight_exit_code == 0 and run1_exit == 0 and run2_exit == 0
                                and not diagnostic_only and ocr_cache_values_match
                                and video_sha256_match and evidence_status == "verified_match"),
    "comparison_receipts_complete": pair_present,
    "comparison_input_evidence_status": evidence_status,
    "comparison_missing_inputs": missing_inputs,
    "comparison_known_mismatches": known_mismatches,
    "video_sha256_match": video_sha256_match,
    "comparison_parameters_match": comparison_parameters_match,
    "ocr_cache_state_match": None,
    "ocr_cache_note": "Equal flags do not establish equal cache contents or hits. The observer has no per-run OCR hit/miss data.",
    "comparison_inputs_note": ("Matching SHA-256 covers the video bytes buffered for the two POSTs. "
                               "The comparison uses recorded request fields, the common profile and the "
                               "name-reconciliation prompt exposed by the settings API. "
                               "The default observer omits the visual and summary prompts, so their effective "
                               "values are unproven; such runs are not accepted as a matching A/B comparison. "
                               "It does not attest unexposed settings or backend execution. ffprobe duration is read separately "
                               "from the source path and is not bound to the uploaded bytes."),
    "ocr_cache_values_match": ocr_cache_values_match,
    "mtmd_preflight_exit_code": preflight_exit_code,
    "mtmd_preflight_report": "mtmd_context_preflight.json",
    "runs": [
        {"pass": 1, "inference_backend": "mlx_metal", "role": "reference baseline", "exit_code": run1_exit, "directory": "run1_mlx_metal"},
        {"pass": 2, "inference_backend": "llama_cpp_metal", "role": "diagnostic-only" if diagnostic_only else "comparison backend", "exit_code": run2_exit, "directory": "run2_llama_cpp_metal", "skipped_reason": run2_skipped_reason},
    ],
    "settings_restored": True,
    "ocr_cache_enabled_during_runs": first["cache"] if ocr_cache_values_match else None,
    "note": ("Diagnostic-only llama.cpp run after an unsuccessful MLX baseline; no A/B winner may be declared. " if diagnostic_only else "Both passes use the explicit nsrspec comparison profile. ") + "Original API settings are restored and verified. GGUF selectors are only in llama_cpp_*; vlm_model/text_llm_model remain MLX identifiers."
}
Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps(data, ensure_ascii=False))
if preflight_exit_code != 0:
    raise SystemExit(42)
if not data["comparison_result_valid"]:
    print("Сравнение не зачтено; см. ab_summary.json.", file=sys.stderr)
    raise SystemExit(1)
PY
