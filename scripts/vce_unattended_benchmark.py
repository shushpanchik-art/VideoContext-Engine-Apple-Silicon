#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unattended one-factor-at-a-time VCE benchmark. Does not edit local VCE settings."""
from __future__ import annotations
import io
import os
import argparse, datetime as dt, hashlib, http.client, json, math, mimetypes, pathlib, re, sys, time, urllib.error, urllib.parse, urllib.request, uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from vce_core.benchmark_contract import (
    FAILED_STATUSES, analysis_response_problem, form_boolean, form_properties, required_stage_problem,
)

PROJECT_DEFAULT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_API_URL = "http://127.0.0.1:7555"
PARAMS = {
    "vlm_resolution": (128, 2048, [512, 768, 1024, 1280, 1536]),
    "scene_threshold": (0.01, 1.0, [0.15, 0.25, 0.40, 0.60, 0.80]),
    "min_scene_duration": (0.5, 60.0, [0.5, 1.0, 2.0, 4.0, 8.0]),
    "max_scene_duration": (5.0, 300.0, [8.0, 12.0, 20.0, 30.0, 60.0]),
    "keyframes_per_scene": (1, 5, [1, 2, 3, 4, 5]),
    "vlm_max_tokens_scene": (16, 1024, [128, 220, 384, 512, 768]),
    "vlm_max_tokens_summary": (16, 2048, [128, 256, 512, 1024, 1536]),
    "ffmpeg_ocr_interval": (1, 60, [1, 2, 5, 10, 20]),
}
PROMPT_LIMITS = {"visual_user_prompt": 1000, "summary_user_prompt": 2000}
PUBLIC_SETTING_KEYS = {
    "vlm_resolution", "scene_threshold", "min_scene_duration", "max_scene_duration",
    "keyframes_per_scene", "vlm_max_tokens_scene", "vlm_max_tokens_summary",
    "ffmpeg_ocr_interval", "ffmpeg_ocr_workers", "enable_ffmpeg_ocr",
    "vlm_model", "whisper_model", "whisper_acceleration", "analysis_mode",
    "skip_audio", "skip_visual", "enable_apple_ocr", "enable_audio_features",
    "generate_summary", "text_llm_enabled", "text_llm_model",
    "text_llm_max_tokens", "generate_json", "generate_txt",
}
# OCR worker field is detected from the local API's OpenAPI schema; names are not guessed.
def now(): return dt.datetime.now().astimezone().isoformat(timespec="seconds")
def sha256_file(path):
    h=hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4*1024*1024), b""): h.update(chunk)
    return h.hexdigest()
def http_json(url, timeout=10):
    req=urllib.request.Request(url, headers={"Accept":"application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r: return json.loads(r.read().decode("utf-8"))
def post_form(url, fields, timeout=60, file_path=None, file_field="video_file"):
    """Send standard multipart form fields and, when supplied, an actual uploaded video file."""
    boundary="----VCE"+uuid.uuid4().hex
    chunks=[]
    for k,v in fields.items():
        if file_path is not None and k == file_field:
            continue
        chunks += [f"--{boundary}\r\n".encode(), f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode(), str(v).encode("utf-8"), b"\r\n"]
    end = f"--{boundary}--\r\n".encode()
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}", "Accept": "application/json"}

    def send(body):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    if file_path is None:
        return send(b"".join(chunks) + end)

    path = pathlib.Path(file_path)
    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    # Use a stable ASCII upload filename to avoid multipart header issues with emoji filenames.
    chunks += [
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="{file_field}"; filename="benchmark_video{path.suffix.lower()}"\r\n'.encode("ascii"),
        f"Content-Type: {media_type}\r\n\r\n".encode("ascii"),
    ]
    tail = b"\r\n" + end

    def body(source, remaining):
        yield from chunks
        while remaining:
            part = source.read(min(remaining, io.DEFAULT_BUFFER_SIZE))
            if not part:
                raise OSError("Видео закончилось раньше заявленного размера.")
            remaining -= len(part)
            yield part
        yield tail

    with path.open("rb") as source:
        size = os.fstat(source.fileno()).st_size
        headers["Content-Length"] = str(sum(map(len, chunks)) + size + len(tail))
        return send(body(source, size))


def five_values(key, current, schema=None):
    lo, hi, defaults = PARAMS[key]
    schema = schema or {}
    lo = max(lo, schema.get("minimum", lo))
    hi = min(hi, schema.get("maximum", hi))
    if lo > hi:
        raise ValueError(f"{key}: диапазон API не пересекается с диапазоном бенчмарка.")
    try:
        center = float(current)
    except (TypeError, ValueError):
        center = defaults[2]
    if not math.isfinite(center):
        center = defaults[2]
    integer = isinstance(defaults[0], int)
    if integer:
        lo, hi = math.ceil(lo), math.floor(hi)
        if lo > hi:
            raise ValueError(f"{key}: API не допускает целочисленных значений.")
    candidates = [center * .85, center * 1.15, center * .5, center * 1.8, defaults[2], *defaults]
    values = []
    for value in candidates:
        rounded = int(round(value)) if integer else round(value, 3)
        bounded = max(lo, min(hi, rounded))
        if bounded not in values:
            values.append(bounded)
    return values[:5]


def openapi_fields(base_url):
    props = form_properties(http_json(base_url + "/openapi.json"))
    if "video_file" not in props:
        raise RuntimeError("POST /api/v1/analyze не объявляет video_file; видео не будет отправлено.")
    return props


def apply_prompt_limits(current, props):
    """Omit a long prompt only when the endpoint advertises that exact default."""
    effective = dict(current)
    adjustments = {}
    for key, fallback_limit in PROMPT_LIMITS.items():
        value = effective.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"{key}: ожидалась строка.")
        info = props.get(key, {})
        limit = info.get("maxLength")
        if type(limit) is not int:
            limit = fallback_limit
        if len(value) <= limit:
            continue
        if info.get("default") != value:
            raise ValueError(f"{key}: {len(value)} символов, API принимает до {limit}. "
                             "Эквивалентный default API не подтверждён.")
        effective.pop(key)
        adjustments[key] = {"original_characters": len(value), "api_max_characters": limit,
                            "method": "omitted; identical OpenAPI default verified"}
    return effective, adjustments

def pick_worker_field(props):
    for name,info in props.items():
        text=(name+" "+str(info.get("description",""))).lower()
        if ("worker" in text or "parallel" in text) and ("tesseract" in text or "ocr" in text):
            return name
    return None
def make_plan(current, worker_field, props):
    plan=[("baseline",{})]
    for key in PARAMS:
        if key not in props:
            raise RuntimeError(f"Параметр {key!r} отсутствует в OpenAPI локального движка. Не буду подменять его другим параметром.")
        for i,value in enumerate(five_values(key,current.get(key,PARAMS[key][2][2]),props[key]),1):
            plan.append((f"{key}-{i}",{key:value}))
    if worker_field:
        if worker_field not in props:
            raise RuntimeError("Поле числа OCR-воркеров не подтверждено OpenAPI.")
        schema = props[worker_field]
        lo, hi = max(1, math.ceil(schema.get("minimum", 1))), min(8, math.floor(schema.get("maximum", 8)))
        if lo > hi:
            raise ValueError("Пустой диапазон числа OCR-воркеров.")
        center = current.get(worker_field, 2)
        if type(center) is not int:
            center = 2
        candidates = [lo, center - 1, center, center + 1, hi, *range(lo, hi + 1)]
        values = list(dict.fromkeys(max(lo, min(hi, value)) for value in candidates))
        for index, value in enumerate(values[:5], 1):
            plan.append((f"{worker_field}-{index}", {worker_field: value}))
    else:
        raise RuntimeError("OpenAPI локального движка не объявляет поле параллельных Tesseract/OCR-воркеров; остановка вместо выдумывания имени.")
    # Explicit baseline comparison with optional FFmpeg/Tesseract OCR toggled.
    ocr_field=None
    for name,info in props.items():
        text=(name+" "+str(info.get("description",""))).lower()
        if "ffmpeg" in text and "ocr" in text and any(w in text for w in ("enable","additional","tesseract","experimental")):
            if info.get("type")=="boolean" or "bool" in str(info.get("type","")).lower():
                ocr_field=name; break
    if not ocr_field:
        raise RuntimeError("OpenAPI не подтверждает boolean-переключатель дополнительного FFmpeg/Tesseract OCR.")
    plan.append((f"{ocr_field}-opposite", {ocr_field: not form_boolean(current.get(ocr_field))}))
    return plan,ocr_field
def await_analysis(response, fields, record, base_url):
    if isinstance(response, dict) and not (response.get("detail") or response.get("error")):
        job_id = response.get("job_id") or response.get("task_id") or response.get("progress_id")
        status = str(response.get("status", "")).strip().lower()
        if job_id and "segments" not in response and status not in FAILED_STATUSES:
            deadline = time.monotonic() + 6 * 60 * 60
            url = base_url + "/api/v1/progress/" + urllib.parse.quote(str(job_id), safe="")
            while time.monotonic() < deadline:
                try:
                    progress = http_json(url, timeout=10)
                except (OSError, ValueError) as exc:
                    record["progress_poll_error"] = str(exc)
                    progress = None
                if isinstance(progress, dict):
                    record["latest_progress"] = progress
                    status = str(progress.get("status", "")).strip().lower()
                    if status in FAILED_STATUSES:
                        raise RuntimeError(progress.get("message") or status)
                    if status in {"done", "completed", "success"}:
                        response = progress.get("result", progress)
                        record["terminal_result"] = response
                        break
                time.sleep(10)
            else:
                record["request_outcome"] = "unknown"
                raise TimeoutError("Истекли 6 часов ожидания завершения задания.")
    problem = analysis_response_problem(response) or required_stage_problem(response, fields)
    if problem:
        raise RuntimeError(problem)


def run_one(name, overrides, current, props, video, results_dir, index, total, run_id, base_url):
    fields = {key: current[key] for key in props if key in current and current[key] is not None}
    fields.update(overrides)
    fields.update({"video_url": "", "response_format": "json", "generate_txt": False, "generate_json": False})
    # The benchmark stores its own JSON. All analysis choices, including the
    # summary switch, come from the frozen base settings and the one override.
    fields = {key: json.dumps(value, ensure_ascii=False) if isinstance(value, (bool, dict, list)) else value
              for key, value in fields.items()}
    start=time.monotonic()
    record={"run_id":run_id,"index":index,"total":total,"name":name,"started_at":now(),"overrides":overrides,"settings_snapshot":{k:fields.get(k) for k in overrides}, "video_filename":video.name,"video_size_bytes":video.stat().st_size,"video_sha256":sha256_file(video) if video.stat().st_size<100_000_000 else None}
    try:
        try:
            response = post_form(base_url + "/api/v1/analyze", fields, timeout=60 * 60 * 6, file_path=video)
        except urllib.error.HTTPError:
            raise
        except (OSError, ValueError, http.client.HTTPException):
            record["request_outcome"] = "unknown"
            raise
        record["api_response"]=response
        await_analysis(response, fields, record, base_url)
        record["status"]="completed"
    except urllib.error.HTTPError as exc:
        try:
            response_body = exc.read().decode("utf-8", "replace")
        except Exception:
            response_body = ""
        record["status"] = "error"
        record["http_status"] = exc.code
        record["http_response_body"] = response_body[:10000]
        record["error"] = f"HTTP {exc.code} {exc.reason}"
    except Exception as exc:
        record["status"]="error"; record["error"]=repr(exc)
    record["duration_seconds"]=round(time.monotonic()-start,2)
    record["finished_at"]=now()
    out=results_dir/f"{index:03d}_{re.sub(r'[^a-zA-Z0-9_.-]+','_',name)}.json"
    out.write_text(json.dumps(record,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    return out,record
def main():
    ap = argparse.ArgumentParser(
        description="Run the VCE one-factor-at-a-time benchmark locally; results are never published automatically."
    )
    ap.add_argument("--video", type=pathlib.Path, required=True, help="Explicit path to the source video.")
    ap.add_argument("--project", type=pathlib.Path, default=PROJECT_DEFAULT, help="Local VideoContext Engine checkout.")
    ap.add_argument("--api-url", default=DEFAULT_API_URL, help="Base URL of the local VCE API.")
    ap.add_argument("--dry-run", action="store_true", help="Validate the plan without analysing the video.")
    ap.add_argument("--results-dir", type=pathlib.Path, help="Local output directory (must be outside the project checkout).")
    args = ap.parse_args()

    video = args.video.expanduser().resolve()
    project = args.project.expanduser().resolve()
    base_url = args.api_url.rstrip("/")
    if not video.is_file():
        raise RuntimeError(f"Видео не найдено: {video}")
    if not (project / "VideoContextEngine_v3.19.py").is_file():
        raise RuntimeError(f"Движок не найден: {project}")
    if not (project / ".venv/bin/python").exists():
        print("WARN: .venv не обнаружено; API будет использовать уже запущенный сервер.", file=sys.stderr)

    try:
        http_json(base_url + "/openapi.json", timeout=5)
    except Exception as exc:
        raise RuntimeError(f"VCE API недоступен на {base_url}; запустите VideoContext Engine и повторите команду.") from exc

    log_path = pathlib.Path.home() / "Library/Logs/VideoContext Engine/server.log"
    if log_path.is_file():
        tail = log_path.read_text(encoding="utf-8", errors="replace")[-2_000_000:]
        job_ids = list(dict.fromkeys(re.findall(r"/api/v1/progress/(ui_[A-Za-z0-9_-]+)", tail)))[-20:]
        for job_id in reversed(job_ids):
            try:
                progress = http_json(base_url + "/api/v1/progress/" + urllib.parse.quote(job_id, safe=""), timeout=5)
            except Exception:
                continue
            if progress.get("status") == "running":
                raise RuntimeError(
                    f"VCE уже выполняет задание {job_id} ({progress.get('message', 'без описания')}); benchmark не запущен."
                )

    props = openapi_fields(base_url)
    active = http_json(base_url + "/api/v1/ui-settings")
    if not isinstance(active, dict):
        raise RuntimeError("Активные настройки API не являются JSON-объектом.")
    current = {key: field["default"] for key, field in props.items() if "default" in field}
    for key in ("video_file", "video_url", "local_video_token", "job_id"):
        current.pop(key, None)
    current.update(active)
    if "recognition_languages_json" in props and active.get("recognition_languages"):
        current["recognition_languages_json"] = active["recognition_languages"]
    if "runtime_profile" in current:
        current.pop("enable_mlx_whisper", None)
    current, prompt_adjustments = apply_prompt_limits(current, props)
    for key, adjustment in prompt_adjustments.items():
        print(
            f"WARN: {key} был длиннее лимита API ({adjustment['original_characters']} > "
            f"{adjustment['api_max_characters']}); используется побайтно совпадающий default API.",
            file=sys.stderr,
        )
    worker = pick_worker_field(props)
    plan, ocr_field = make_plan(current, worker, props)
    print(
        f"Preflight OK. План: {len(plan)} прогонов; файл {video.name}; "
        f"OCR toggle={ocr_field}; workers={worker}."
    )
    if args.dry_run:
        for index, (name, overrides) in enumerate(plan, 1):
            print(f"{index:03d}/{len(plan)} {name}: {overrides or '(current settings)'}")
        print("Dry run завершён. Видео не отправлялось; публикации нет.")
        return 0

    run_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    if args.results_dir:
        results_dir = args.results_dir.expanduser().resolve()
    else:
        results_dir = pathlib.Path.home() / "Downloads" / "VCE_benchmark_runs" / run_id
    try:
        results_dir.relative_to(project)
    except ValueError:
        pass
    else:
        raise RuntimeError("Папка результатов должна находиться вне checkout проекта; используйте ~/Downloads.")
    if results_dir.exists() and any(results_dir.iterdir()):
        raise RuntimeError(f"Папка результатов не пуста: {results_dir}")
    results_dir.mkdir(parents=True, exist_ok=True)

    public_settings = {key: current[key] for key in sorted(PUBLIC_SETTING_KEYS) if key in current}
    manifest = {
        "run_id": run_id,
        "created_at": now(),
        "video_filename": video.name,
        "video_size_bytes": video.stat().st_size,
        "video_sha256": sha256_file(video),
        "base_settings": public_settings,
        "prompt_adjustments": prompt_adjustments,
        "plan": [{"name": name, "overrides": overrides} for name, overrides in plan],
        "storage": "local_only",
        "note": "Per-run JSON files contain full VCE responses and may contain private video-derived text. Do not commit or upload them.",
    }
    (results_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("Результаты будут храниться только локально:", results_dir)

    attempted = completed = 0
    for index, (name, overrides) in enumerate(plan, 1):
        print(f"[{index}/{len(plan)}] {name} — {now()}", flush=True)
        out, record = run_one(
            name, overrides, current, props, video, results_dir, index, len(plan), run_id, base_url
        )
        print(f"  -> {record['status']} ({record['duration_seconds']}s); сохранено {out.name}", flush=True)
        attempted += 1
        completed += record["status"] == "completed"
        if record.get("request_outcome") == "unknown":
            print("Исход запроса неизвестен; следующие прогоны не запущены.", file=sys.stderr)
            break
        if index == 1 and record["status"] != "completed":
            print("Baseline завершился ошибкой; остальные прогоны не запущены.", file=sys.stderr)
            break
        del record  # Full responses are already persisted by run_one.

    summary = {
        "run_id": run_id,
        "finished_at": now(),
        "total_runs": len(plan),
        "attempted": attempted,
        "completed": completed,
        "errors": attempted - completed,
        "not_run": len(plan) - attempted,
        "storage": "local_only",
    }
    (results_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("Полные ответы VCE и извлечённый текст остались на этом Mac; загрузки в GitHub не было.")
    return 0 if summary["completed"] == len(plan) else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        raise SystemExit(2)
