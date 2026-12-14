"""Local OCR-S inference from a frozen selector and Apple Vision, without network."""
import base64
import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time

import numpy as np

from .ocr_s_frames import identity
from .ocr_s_text import combine
from .ocr_s_visual import decisions, features, probabilities, SCHEMA

ROOT = Path(__file__).resolve().parent.parent
MODEL = ROOT / "vce_core" / "ocr_s_model.json"
NATIVE = ROOT / "bin" / "ocr-s-features"


def _vector(image, previous, interval, native):
    visual, gray = features(image, previous, interval)
    embed = np.frombuffer(base64.b64decode(native["visual"], validate=True), dtype="<f4").astype(np.float64)
    if embed.shape != (768,) or not np.isfinite(embed).all():
        raise ValueError("invalid Apple Vision feature print")
    embed /= max(float(np.linalg.norm(embed)), 1e-12)
    ordinary, structured = combine(native)
    return np.concatenate([visual, embed, ordinary, structured]), gray


def _check(cancel):
    if cancel.is_set():
        raise InterruptedError("OCR-S cancelled")


def _read_json(stream, cancel, *, timing_frame=None):
    read_started = time.perf_counter_ns() if timing_frame is not None else 0
    limit = time.monotonic() + 90
    data = bytearray()
    while b"\n" not in data:
        _check(cancel)
        if time.monotonic() > limit:
            raise TimeoutError("Apple Vision returned no result")
        if not select.select([stream], [], [], 0.25)[0]:
            continue
        block = os.read(stream.fileno(), 65536)
        if not block:
            raise RuntimeError("Apple Vision exited early")
        data.extend(block)
        if len(data) > 16 * 1024 * 1024:
            raise ValueError("Apple Vision result exceeds maximum size")
    if data.count(b"\n") != 1 or not data.endswith(b"\n"):
        raise ValueError("Apple Vision response framing")
    parse_started = time.perf_counter_ns() if timing_frame is not None else 0
    row = json.loads(data)
    if timing_frame is not None:
        stages = {"pipe_read": parse_started - read_started,
                  "json_parse": time.perf_counter_ns() - parse_started}
        record = {"ocr_s_reader_timing": {"frame": timing_frame, "stage_ns": stages}}
        print(json.dumps(record, separators=(",", ":")), file=sys.stderr, flush=True)
    if "error" in row:
        raise ValueError("Apple Vision failed to extract features")
    return row


def select_video(batches, cancel):
    """Score all candidates together. batches yields (scene index, original frames)."""
    raw = MODEL.read_bytes()
    model = json.loads(raw)
    if model["schema"] != SCHEMA or len(model["mean"]) != 1130:
        raise ValueError("incompatible OCR-S model")
    by_scene = {}
    rows, vectors, references = [], [], []
    gray, last = None, None
    diagnostics = os.environ.get("VCE_OCR_S_TIMINGS") == "1"
    with tempfile.TemporaryDirectory(prefix="vce-ocr-s-") as work:
        with subprocess.Popen([str(NATIVE)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=None if diagnostics else subprocess.DEVNULL, bufsize=0) as proc:
            try:
                for scene_index, frames in batches:
                    by_scene[scene_index] = []
                    for frame in frames:
                        _check(cancel)
                        image = frame["original_image"].convert("RGB")
                        reference = identity(frame, image)
                        pts = reference.source_time
                        number = len(rows) + 1
                        file = Path(work) / f"frame-{number:04}.png"
                        try:
                            image.save(file)
                            proc.stdin.write((json.dumps(str(file)) + "\n").encode())
                            native = _read_json(proc.stdout, cancel, timing_frame=number if diagnostics else None)
                        finally:
                            file.unlink(missing_ok=True)
                        vec, gray = _vector(image, gray, float(pts-last) if last is not None else None, native)
                        rows.append({"pts": float(pts), "ordinal": number,
                                     "pixels": reference.pixels_sha256})
                        vectors.append(vec)
                        references.append((scene_index, reference))
                        last = pts
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        proc.kill()
    if not rows:
        raise ValueError("OCR-S received no decodable frames")
    result = decisions(probabilities(vectors, model), rows, model["default_threshold"], None)
    for (scene, reference), item in zip(references, result, strict=True):
        if item["send_to_vlm"]:
            by_scene[scene].append(reference)
    return by_scene, {"mode": "ocr-s", "model_sha256": hashlib.sha256(raw).hexdigest(),
                      "threshold": model["default_threshold"], "candidates": len(rows),
                      "selected": sum(map(len, by_scene.values())), "unavailable": []}
