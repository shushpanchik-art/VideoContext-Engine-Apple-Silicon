"""Checks shared by the local runners for the VCE analysis API."""
import html
import math


TRUE_VALUES = frozenset({"true", "1", "t", "yes", "y", "on"})
FALSE_VALUES = frozenset({"false", "0", "f", "no", "n", "off"})
FAILED_STATUSES = frozenset({"failed", "error", "cancelled", "canceled", "stopped", "partial", "incomplete"})


def markdown_profile(value):
    """Keep a profile label within one Markdown table cell."""
    text = html.escape(str(value), quote=False)
    return "<br>".join(text.splitlines()).replace("|", "&#124;")


def form_boolean(value):
    return str(value).strip().lower() in TRUE_VALUES


def form_properties(openapi, endpoint="/api/v1/analyze"):
    content = openapi.get("paths", {}).get(endpoint, {}).get("post", {}).get("requestBody", {}).get("content", {})
    for media in ("multipart/form-data", "application/x-www-form-urlencoded"):
        schema = content.get(media, {}).get("schema", {})
        if "$ref" in schema:
            target = schema["$ref"].rsplit("/", 1)[-1]
            schema = openapi.get("components", {}).get("schemas", {}).get(target, {})
        if schema.get("properties"):
            return schema["properties"]
    return {}


def skipped_stages(meta):
    """Use the response field even when empty. Older responses may nest it."""
    if "skipped" in meta:
        skipped = meta["skipped"]
    else:
        params = meta.get("params")
        skipped = params.get("skipped") if isinstance(params, dict) else None
    return skipped if isinstance(skipped, dict) else {}


def flatten_timing_metrics(value, prefix=""):
    """Return durations in seconds. Parent labels such as runtime carry no unit."""
    if isinstance(value, dict):
        rows = []
        for key, item in value.items():
            name = f"{prefix}.{key}" if prefix else str(key)
            rows.extend(flatten_timing_metrics(item, name))
        return rows
    leaf = prefix.rsplit(".", 1)[-1].lower()
    if (isinstance(value, (int, float)) and not isinstance(value, bool)
            and leaf.rsplit("_", 1)[-1] in {"time", "seconds", "duration", "latency", "overlap"}):
        return [(prefix, value)]
    return []


def _positive(value):
    if type(value) is int:
        return value > 0
    return type(value) is float and math.isfinite(value) and value > 0


def analysis_response_problem(payload):
    if not isinstance(payload, dict):
        return "VCE не вернул объект результата."
    status = str(payload.get("status", "")).strip().lower()
    detail = payload.get("detail") or payload.get("error")
    if detail or status in FAILED_STATUSES:
        return str(detail or status)
    meta = payload.get("meta")
    segments = payload.get("segments")
    if (not isinstance(meta, dict) or not meta or not isinstance(segments, list)
            or not all(isinstance(segment, dict) for segment in segments)
            or type(meta.get("scene_count")) is not int or meta["scene_count"] != len(segments)
            or not segments):
        return "В ответе нет согласованных метаданных и непустого списка сцен."
    return None


def required_stage_problem(payload, fields):
    """Check execution evidence for stages explicitly enabled in a benchmark request."""
    meta = payload["meta"]
    segments = payload["segments"]
    timings = meta.get("timings")
    timings = timings if isinstance(timings, dict) else {}
    stage = payload.get("text_llm")
    stage = stage if isinstance(stage, dict) else {}
    status = str(stage.get("status", "")).strip().lower()
    if stage.get("error") or status in FAILED_STATUSES:
        return f"Text LLM: {stage.get('error') or status}"
    if form_boolean(fields.get("text_llm_enabled")) and status != "success":
        return f"Text LLM: ожидаемый этап не подтверждён ({status or 'нет статуса'})."

    skipped = meta.get("skipped")
    skipped = skipped if isinstance(skipped, dict) else {}
    mode = fields.get("analysis_mode", "full")
    if mode != "ocr_only" and "skip_audio" in fields and not form_boolean(fields["skip_audio"]):
        whisper = timings.get("whisper")
        if skipped.get("audio") or not isinstance(whisper, dict) or not _positive(whisper.get("inference_time")):
            return "ASR: запрошенное распознавание не подтверждено."
    if mode == "full" and "skip_visual" in fields and not form_boolean(fields["skip_visual"]):
        vlm = timings.get("vlm")
        params = meta.get("params")
        disabled_mid_run = isinstance(params, dict) and params.get("run_vlm") is False
        if (disabled_mid_run or skipped.get("visual") or not isinstance(vlm, dict)
                or not _positive(vlm.get("inference_time"))
                or not all(isinstance(scene.get("visual_description"), str)
                           and scene["visual_description"].strip() for scene in segments)):
            return "VLM: полный запрошенный этап не подтверждён."
    if form_boolean(fields.get("enable_apple_ocr")):
        ocr = timings.get("apple_ocr")
        if not isinstance(ocr, dict) or not ocr.get("enabled") or not _positive(ocr.get("inference_time")):
            return "Apple OCR: запрошенный этап не подтверждён."
    if form_boolean(fields.get("enable_ffmpeg_ocr")):
        ocr = timings.get("ffmpeg_ocr")
        if (not isinstance(ocr, dict) or not ocr.get("available")
                or not _positive(ocr.get("inference_time")) or ocr.get("message")):
            return "FFmpeg OCR: нет подтверждения полного этапа без ошибок."
    if form_boolean(fields.get("generate_summary")):
        summary = meta.get("global_summary")
        if not isinstance(summary, str) or not summary.strip():
            return "Сводка: запрошенный результат отсутствует."
    return None
