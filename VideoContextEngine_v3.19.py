#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
VideoContext Engine v3.19
-------------------------
Author: dolphin-creator (https://github.com/dolphin-creator)
Project: VideoContext Engine
License: MIT

Description:
Local-first microservice for video understanding (Scene Detection + Whisper + Qwen3-VL).

-------------------------
DEPENDENCY INSTALLATION (copy and paste):

# macOS (Apple Silicon / Intel) – CPU or Metal:
#   python -m pip install --upgrade pip
#   pip install fastapi uvicorn[standard] opencv-python yt-dlp pillow numpy openai-whisper huggingface_hub
#   pip install mlx-vlm torchvision

# Windows / Linux – CPU, or GPU with an existing PyTorch CUDA setup:
#   python -m pip install --upgrade pip
#   pip install fastapi uvicorn[standard] opencv-python yt-dlp pillow numpy openai-whisper huggingface_hub
#   pip install llama-cpp-python

(Note: Whisper requires PyTorch. Install it with `pip install torch` if needed.)

-------------------------
- Technical prompts (including JSON structure) are defined in the code.
- Users can add instructions through the prompt fields.
- One VLM call per scene produces a description and JSON tags.
- Keyframes per scene are configurable from 1 to 5; the default is 1.
- Audio features are enabled by default and can be disabled.
- Global summary generation is enabled by default and can be disabled.
- Detailed timings include Whisper, VLM, and total processing time.
- VLM token limits are configurable; defaults are 1024 and 2048.
- `safe_json_parse` attempts bounded recovery for scene and summary JSON.
- If JSON parsing fails, plain text is reduced to the `description` or `summary` value.
- RAM behavior is controlled by saved settings:
    - `ram_mode = "ram+"` preloads and caches models.
        * Preloads the VLM and Whisper model.
        * Keeps models cached in memory.
    - `ram_mode = "ram-"` loads and unloads models for each request.
        * Loads and unloads Whisper and VLM for each request.
- The machine-readable API schema is available at `/openapi.json` for diagnostic tools.
"""

import os
import gc
import cv2
import time
import shutil
import base64
import asyncio
import platform
import numpy as np
import yt_dlp
import json
import re
import hashlib
import concurrent.futures
import tempfile
import secrets
import subprocess
import threading
import contextvars

from typing import Optional, Dict, Any, List, Union, Literal
from io import BytesIO
from pathlib import Path
from fractions import Fraction
from vce_core.source_frame_clock import SourceFrameScan, SourceFrameTailMismatch, source_snapshot
from vce_core.standalone_timeline import PresentationSource, clocked_audio, accept_audio_segments
from vce_core.video_timeline_error import VideoTimelineError
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Request
from fastapi.responses import PlainTextResponse, HTMLResponse, FileResponse, RedirectResponse
from fastapi.openapi.utils import get_openapi
from PIL import Image

import whisper
import torch

VCE_MLX_RUNTIME_DIAGNOSTICS: contextvars.ContextVar = contextvars.ContextVar(
    "vce_mlx_runtime_diagnostics", default=None
)
import concurrent.futures as _vce_mlx_concurrent_futures
import functools as _vce_mlx_functools

# mlx-vlm creates a thread-local generation stream at import time. Keep model
# loading and all generation calls on the same dedicated OS thread.
_VCE_MLX_EXECUTOR = _vce_mlx_concurrent_futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="vce-mlx-metal"
)


async def _vce_mlx_run(fn, *args, **kwargs):
    loop = asyncio.get_running_loop()
    call = _vce_mlx_functools.partial(_vce_mlx_invoke_traced, fn, *args, **kwargs)
    return await loop.run_in_executor(_VCE_MLX_EXECUTOR, contextvars.copy_context().run, call)


async def _vce_backend_run(fn, *args, **kwargs):
    """Run llama.cpp backend work on the dedicated executor without emitting MLX traces."""
    loop = asyncio.get_running_loop()
    call = _vce_mlx_functools.partial(fn, *args, **kwargs)
    return await loop.run_in_executor(_VCE_MLX_EXECUTOR, contextvars.copy_context().run, call)


def _vce_request_diagnostics(variable: contextvars.ContextVar) -> Dict[str, Any]:
    """Return a request-local diagnostics map, never shared between API requests."""
    value = variable.get()
    if value is None:
        value = {}
        variable.set(value)
    return value


def _vce_public_runtime_summary(value: Any) -> Dict[str, Any]:
    """Keep only compact device facts in product responses; full evidence stays in logs."""
    if not isinstance(value, dict):
        return {}
    allowed = ("device", "device_verified", "mlx_version")
    return {key: value[key] for key in allowed if key in value}
import sys as _vce_mlx_trace_sys
import threading as _vce_mlx_trace_threading


def _vce_mlx_trace_stream(value):
    if value is None:
        return None
    try:
        device = str(value.device)
    except Exception:
        device = None
    return {"type": type(value).__name__, "repr": repr(value), "device": device}


def _vce_loaded_backend_module(name: str):
    """Observe a completed import without initializing/retrying a native backend.

    Cleanup and diagnostics must never import MLX: a failed native initializer
    may leave registered C++ types behind even when Python removes sys.modules.
    Skip modules still initializing on another thread as well.
    """
    module = _vce_mlx_trace_sys.modules.get(name)
    if module is None or getattr(getattr(module, "__spec__", None), "_initializing", False):
        return None
    return module


def _vce_mlx_trace_runtime(phase: str, function_name: str, error: str = "") -> None:
    # Snapshot the executor thread around the VCE call into mlx-vlm.
    # This records device/stream wiring, not per-operator GPU execution.
    trace = {
        "phase": phase,
        "function": function_name,
        "pid": os.getpid(),
        "thread_name": _vce_mlx_trace_threading.current_thread().name,
        "thread_ident": _vce_mlx_trace_threading.get_ident(),
        "thread_native_id": getattr(_vce_mlx_trace_threading, "get_native_id", lambda: None)(),
    }
    if error:
        trace["error"] = error[:1000]
    try:
        mx = _vce_loaded_backend_module("mlx.core")
        if mx is None:
            raise RuntimeError("MLX is not loaded or is still initializing; snapshot skipped")
        trace["mlx_default_device"] = str(mx.default_device())
        trace["mlx_gpu_available"] = bool(mx.is_available(mx.gpu))
        trace["metal_available"] = bool(mx.metal.is_available())
        for label, getter in (
            ("default_gpu_stream", lambda: mx.default_stream(mx.gpu)),
            ("default_cpu_stream", lambda: mx.default_stream(mx.cpu)),
        ):
            try:
                trace[label] = _vce_mlx_trace_stream(getter())
            except Exception as exc:
                trace[label] = {"error": repr(exc)[:500]}
    except Exception as exc:
        trace["mlx_snapshot_error"] = repr(exc)[:1000]

    for module_name in ("mlx_vlm.generate.common", "mlx_vlm.generate.dispatch"):
        module = _vce_mlx_trace_sys.modules.get(module_name)
        if module is None:
            trace[module_name + ".loaded"] = False
            continue
        trace[module_name + ".loaded"] = True
        try:
            trace[module_name + ".generation_stream"] = _vce_mlx_trace_stream(
                getattr(module, "generation_stream", None)
            )
        except Exception as exc:
            trace[module_name + ".generation_stream_error"] = repr(exc)[:500]
    print("[VCE MLX TRACE] " + json.dumps(trace, ensure_ascii=False, sort_keys=True), flush=True)


def _vce_mlx_invoke_traced(fn, *args, **kwargs):
    function_name = (
        str(getattr(fn, "__module__", "unknown")) + "." +
        str(getattr(fn, "__qualname__", getattr(fn, "__name__", type(fn).__name__)))
    )
    lower_name = function_name.lower()
    should_trace = any(token in lower_name for token in (
        "load_model", "describe_scene", "run_text_llm_postprocess"
    ))
    if should_trace:
        _vce_mlx_trace_runtime("before", function_name)
    try:
        result = fn(*args, **kwargs)
    except BaseException as exc:
        if should_trace:
            _vce_mlx_trace_runtime("error", function_name, repr(exc))
        raise
    if should_trace:
        _vce_mlx_trace_runtime("after", function_name)
    return result
import contextlib as _vce_mlx_contextlib


def _vce_prepare_mlx_vlm_runtime():
    """Repair mlx-vlm thread-local generation stream and wired_limit device-info lookup."""
    import mlx.core as mx

    if not mx.metal.is_available() or not mx.is_available(mx.gpu):
        raise RuntimeError("VCE VLM requires the MLX/Metal GPU")
    mx.set_default_device(mx.gpu)
    # Do not assert mx.default_device() here: MLX 0.32.4 exposes a process-global
    # default, and another thread's mx.stream(mx.cpu) context can temporarily
    # change the value observed here. The generation stream below is explicitly GPU.

    # mlx-vlm creates generation_stream at import time. Rebind the module-level
    # stream inside the dedicated executor thread used for model load/inference.
    import importlib as _vce_importlib
    _vce_mlx_vlm_common = _vce_importlib.import_module("mlx_vlm.generate.common")
    _vce_mlx_vlm_dispatch = _vce_importlib.import_module("mlx_vlm.generate.dispatch")
    autoregressive = _vce_importlib.import_module("mlx_vlm.generate.ar")

    _vce_generation_stream = mx.new_thread_local_stream(mx.gpu)
    _vce_mlx_vlm_common.generation_stream = _vce_generation_stream
    _vce_mlx_vlm_dispatch.generation_stream = _vce_generation_stream
    # The token generator imports the stream by name before this initialization.
    autoregressive.generation_stream = _vce_generation_stream

    # mlx-vlm 0.7.10 calls mx.device_info() with no device after checking only
    # mx.metal.is_available(). CPU device_info lacks the GPU-only working-set key.
    if not getattr(_vce_mlx_vlm_common.wired_limit, "_vce_gpu_info_compat", False):
        @_vce_mlx_contextlib.contextmanager
        def _vce_wired_limit(model, streams=None):
            if not mx.metal.is_available():
                yield
                return
            _vce_max_rec_size = mx.device_info(mx.gpu).get(
                "max_recommended_working_set_size"
            )
            if _vce_max_rec_size is None:
                # No recommended Metal working-set size: leave the current limit alone.
                yield
                return

            _vce_model_bytes = _vce_mlx_vlm_common.tree_reduce(
                lambda acc, x: acc + x.nbytes if isinstance(x, mx.array) else acc,
                model,
                0,
            )
            if _vce_model_bytes > 0.9 * _vce_max_rec_size:
                _vce_model_mb = _vce_model_bytes // 2**20
                _vce_max_rec_mb = _vce_max_rec_size // 2**20
                print(
                    f"[VCE MLX] Model needs {_vce_model_mb} MB, near recommended "
                    f"Metal working-set limit {_vce_max_rec_mb} MB."
                )

            _vce_old_limit = mx.set_wired_limit(_vce_max_rec_size)
            try:
                yield
            finally:
                try:
                    if streams is not None:
                        for _vce_stream in streams:
                            mx.synchronize(_vce_stream)
                    else:
                        mx.synchronize()
                finally:
                    # A Metal synchronization error must not leave the raised limit installed.
                    mx.set_wired_limit(_vce_old_limit)

        _vce_wired_limit._vce_gpu_info_compat = True
        _vce_mlx_vlm_common.wired_limit = _vce_wired_limit
        # dispatch.py imports wired_limit by name, so replace that alias too.
        _vce_mlx_vlm_dispatch.wired_limit = _vce_wired_limit

    _vce_default_device_observed = str(mx.default_device())
    print(
        "[VCE MLX] Applied GPU-aware wired_limit and rebound mlx-vlm generation stream "
        f"to {mx.gpu}; process-global default observed={_vce_default_device_observed}."
    )


import threading as _vce_threading
_VCE_MLX_WHISPER_LOCK = _vce_threading.Lock()


def _vce_mlx_whisper_model_id(model_name: str, *, allow_custom_repo=False) -> str:
    """Map VCE's Whisper preset names to compatible MLX Whisper checkpoints."""
    name = str(model_name).strip()
    if not name:
        raise ValueError("Whisper model name cannot be empty.")
    if "/" in name or os.path.exists(name):
        return name
    key = name.lower().replace("_", "-")
    aliases = {
        "tiny": "mlx-community/whisper-tiny",
        "base": "mlx-community/whisper-base",
        "small": "mlx-community/whisper-small",
        "medium": "mlx-community/whisper-medium",
        "large": "mlx-community/whisper-large-v3-mlx",
        "large-v1": "mlx-community/whisper-large-v1",
        "large-v2": "mlx-community/whisper-large-v2",
        "large-v3": "mlx-community/whisper-large-v3-mlx",
        "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
        "turbo": "mlx-community/whisper-large-v3-turbo",
    }
    if key in aliases:
        return aliases[key]
    if allow_custom_repo:
        repo = os.environ.get("VCE_MLX_WHISPER_REPO", "").strip()
        if repo:
            # Use the same path/preset resolver; do not reinterpret an explicit
            # adapter override or retry this fallback for an unsupported value.
            return _vce_mlx_whisper_model_id(repo)
    raise ValueError(
        f"Unsupported Whisper preset {name!r}. Use a known preset or a local/Hugging Face model path."
    )


class _VCEWhisperMLXCPU:
    """mlx-whisper adapter that pins each MLX operation to a CPU thread-local stream."""

    def __init__(self, model_name: str):
        # Process environment intentionally overrides the saved/API-selected MLX Whisper model.
        model_override = os.environ.get("VIDEOCONTEXT_MLX_WHISPER_MODEL", "").strip()
        self.model_name = model_override or model_name
        self.model_path = _vce_mlx_whisper_model_id(
            self.model_name, allow_custom_repo=not model_override
        )
        self.device = "cpu"
        print(
            f"[VCE Whisper] backend=mlx-whisper device=cpu stream=mx.cpu "
            f"model={self.model_path}; weights load on first transcription."
        )

    def transcribe(self, audio_path: str, **kwargs: Any) -> Dict[str, Any]:
        import mlx.core as mx
        import mlx_whisper

        started = time.perf_counter()
        cpu_stream = mx.new_thread_local_stream(mx.cpu)
        with _VCE_MLX_WHISPER_LOCK:
            with mx.stream(cpu_stream):
                result = mlx_whisper.transcribe(
                    audio_path,
                    path_or_hf_repo=self.model_path,
                    **kwargs,
                )
                mx.synchronize(cpu_stream)
        elapsed = time.perf_counter() - started
        _vce_request_diagnostics(VCE_MLX_RUNTIME_DIAGNOSTICS)["whisper"] = {
            "backend": "mlx-whisper",
            "device": "cpu",
            "stream": "mx.cpu",
            "model": self.model_path,
            "inference_seconds_including_first_load": round(elapsed, 3),
            "model_load_included_in_first_inference": True,
        }
        print(
            "[VCE runtime] "
            + json.dumps(_vce_request_diagnostics(VCE_MLX_RUNTIME_DIAGNOSTICS)["whisper"], ensure_ascii=False, sort_keys=True)
        )
        return result

    def release(self) -> None:
        """Release mlx-whisper's private global model cache in RAM- mode."""
        import gc

        with _VCE_MLX_WHISPER_LOCK:
            module = _vce_loaded_backend_module("mlx_whisper.transcribe")
            holder = getattr(module, "ModelHolder", None)
            if holder is not None and getattr(holder, "model_path", None) == self.model_path:
                holder.model = None
                holder.model_path = None
            gc.collect()
def _vce_configure_mlx_metal(stage: str) -> Dict[str, Any]:
    """Select the MLX GPU on native Apple Silicon and fail closed without Metal."""
    if platform.system() != "Darwin" or platform.machine().lower() not in {"arm64", "aarch64"}:
        raise RuntimeError(
            f"[VCE MLX] {stage}: MLX/Metal requires native Apple Silicon macOS; "
            f"got {platform.system()}/{platform.machine()}."
        )
    import mlx.core as mx

    if not mx.metal.is_available() or not mx.is_available(mx.gpu):
        raise RuntimeError(f"[VCE MLX] {stage}: Metal GPU is unavailable; CPU fallback is disabled.")
    mx.set_default_device(mx.gpu)

    # mx.default_device() is process-global in MLX 0.32.4. A concurrent
    # with mx.stream(cpu_stream) can temporarily make its value appear to be
    # CPU in this thread. Do not use that shared snapshot as the probe target
    # or as a fail-fast check. Pin the probe operations to the GPU stream.
    gpu_probe_stream = mx.default_stream(mx.gpu)
    probe = mx.arange(1, 4, stream=gpu_probe_stream)
    probe = mx.multiply(probe, 2, stream=gpu_probe_stream)
    mx.eval(probe)
    mx.synchronize(gpu_probe_stream)
    if [float(x) for x in probe.tolist()] != [2.0, 4.0, 6.0]:
        raise RuntimeError(f"[VCE MLX] {stage}: explicit GPU-stream smoke test returned an unexpected result.")

    try:
        mlx_version = __import__("importlib.metadata", fromlist=["version"]).version("mlx")
    except Exception:
        mlx_version = "unknown"
    try:
        device_info = {str(k): str(v) for k, v in mx.device_info(mx.gpu).items()}
    except Exception:
        device_info = {}
    default_device = mx.default_device()
    default_device_observed = str(default_device)
    info = {
        "backend": "MLX",
        "accelerator": "Metal",
        "stage": stage,
        "mlx_version": mlx_version,
        # Backward-compatible field: this is the explicitly configured target,
        # not a claim that every operator in the model ran on this device.
        "device": str(mx.gpu),
        "device_verified": True,
        "configured_device": str(mx.gpu),
        "device_source": "explicit_gpu_target",
        "default_device_observed": default_device_observed,
        "device_semantics": "configured target; not per-operator execution proof",
        "device_observation_note": (
            "mx.default_device() is process-global and can temporarily reflect a concurrent "
            "mx.stream(mx.cpu) context; see default_device_observed."
        ),
        "gpu_probe_stream": repr(gpu_probe_stream),
        "gpu_stream_smoke_test": "passed",
        "device_info": device_info,
        "metal_smoke_test": "passed",
    }
    _vce_request_diagnostics(VCE_MLX_RUNTIME_DIAGNOSTICS)[stage] = info
    _vce_request_diagnostics(VCE_BACKEND_DIAGNOSTICS)[stage] = info
    if default_device.type != mx.gpu:
        print(
            f"[VCE warning] {stage}: GPU target and explicit GPU stream probe passed, "
            f"but process-global mx.default_device() snapshot was {default_device_observed}. "
            "This snapshot may reflect another thread's mx.stream() context.",
            flush=True,
        )
    print(f"[VCE runtime] {json.dumps(info, ensure_ascii=False, sort_keys=True)}")
    return info


VCE_RUNTIME_PROFILE_BASELINE = "baseline_mps_sequential"
VCE_RUNTIME_PROFILE_MLX_PARALLEL = "mlx_parallel"
VCE_RUNTIME_PROFILES = {
    VCE_RUNTIME_PROFILE_BASELINE,
    VCE_RUNTIME_PROFILE_MLX_PARALLEL,
}


def _vce_normalize_runtime_profile(value: Optional[str] = None) -> str:
    if value is None or not str(value).strip():
        stored_profile = USER_SETTINGS.get("runtime_profile") if isinstance(USER_SETTINGS, dict) else None
        profile = str(stored_profile or VCE_RUNTIME_PROFILE_BASELINE).strip().lower()
    else:
        profile = str(value).strip().lower()
    if profile not in VCE_RUNTIME_PROFILES:
        raise ValueError(
            f"Unsupported runtime_profile {profile!r}; expected one of {sorted(VCE_RUNTIME_PROFILES)}"
        )
    return profile


def resolve_whisper_device(
    acceleration_enabled: bool = True,
    runtime_profile: Optional[str] = None,
) -> str:
    """Resolve the actual Whisper device for the selected, explicitly named runtime profile."""
    profile = _vce_normalize_runtime_profile(runtime_profile)
    if profile == VCE_RUNTIME_PROFILE_MLX_PARALLEL:
        # MLX Whisper is pinned to its CPU stream so it can overlap MLX/Metal VLM.
        return "cpu"
    if acceleration_enabled and platform.system() == "Darwin":
        try:
            if torch.backends.mps.is_available():
                return "mps"
        except Exception:
            # Backend probing is optional; an unavailable MPS API falls back to CPU.
            pass
    return "cpu"


def _vce_whisper_cache_key(
    model_name: str,
    runtime_profile: Optional[str] = None,
    acceleration_enabled: bool = True,
) -> str:
    profile = _vce_normalize_runtime_profile(runtime_profile)
    device = resolve_whisper_device(acceleration_enabled, profile)
    return f"{profile}|{device}|{str(model_name).strip()}"


def _vce_device_type_name(value: Any) -> str:
    """Normalize torch.device and indexed strings (e.g. mps / mps:0) to device type."""
    device_type = getattr(value, "type", value)
    return str(device_type).strip().lower().split(":", 1)[0]


def load_whisper_model(
    model_name: str,
    acceleration_enabled: bool = True,
    runtime_profile: Optional[str] = None,
):
    """Load PyTorch Whisper/MPS for the sequential baseline or MLX Whisper for parallel mode."""
    profile = _vce_normalize_runtime_profile(runtime_profile)
    if profile == VCE_RUNTIME_PROFILE_MLX_PARALLEL:
        return _VCEWhisperMLXCPU(model_name)

    device = resolve_whisper_device(acceleration_enabled, profile)
    print(f"[VCE Whisper] backend=openai-whisper device={device} model={model_name}", flush=True)
    model = whisper.load_model(model_name, device=device)
    observed_device = str(getattr(model, "device", device))
    _vce_request_diagnostics(VCE_MLX_RUNTIME_DIAGNOSTICS)["whisper"] = {
        "backend": "openai-whisper",
        "device": observed_device,
        "requested_device": device,
        "model": model_name,
        "device_verified": bool(
            _vce_device_type_name(observed_device)
            and _vce_device_type_name(observed_device) == _vce_device_type_name(device)
        ),
    }
    print(
        "[VCE runtime] "
        + json.dumps(_vce_request_diagnostics(VCE_MLX_RUNTIME_DIAGNOSTICS)["whisper"], ensure_ascii=False, sort_keys=True),
        flush=True,
    )
    return model

# Optional: suppress the Hugging Face tokenizer warning
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

# --- SETTINGS ---

VCE_EMBEDDED_LOCAL = os.environ.get("VCE_EMBEDDED_LOCAL") == "1"
VCE_VERIFY_INSTALL = VCE_EMBEDDED_LOCAL and os.environ.get("VCE_VERIFY_INSTALL") == "1"
if VCE_EMBEDDED_LOCAL:
    from vce_core.settings_location import settings_location
    SETTINGS_FILE = settings_location(__file__)
else:
    SETTINGS_FILE = Path(__file__).with_name("videocontext_settings.json")

def load_user_settings() -> Dict[str, Any]:
    try:
        loaded = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("settings root must be a JSON object")
        return loaded
    except FileNotFoundError:
        print(f"⚠️ Settings file not found: {SETTINGS_FILE}; using built-in defaults")
        return {}
    except Exception as exc:
        print(f"⚠️ Could not read {SETTINGS_FILE}: {exc}; using built-in defaults")
        return {}

USER_SETTINGS = load_user_settings()

def setting(name: str, fallback: Any) -> Any:
    return USER_SETTINGS.get(name, fallback)



def _vce_dev_docs_enabled() -> bool:
    return os.getenv("VCE_DEV_DOCS", "").strip().lower() in {"1", "true", "yes", "on"}


def _vce_bounded_timeout_seconds(name: str, fallback: int, minimum: int, maximum: int) -> int:
    try:
        configured = int(setting(name, fallback))
    except (TypeError, ValueError):
        configured = fallback
    return max(minimum, min(configured, maximum))


def _vce_media_conversion_timeout_seconds() -> int:
    return _vce_bounded_timeout_seconds("media_conversion_timeout", 3600, 60, 7200)


def _vce_validate_legacy_mlx_whisper_flag(
    legacy_flag: Optional[bool], runtime_profile: str
) -> None:
    """Reject conflicting deprecated API input instead of silently ignoring it."""
    if legacy_flag is None:
        return
    selected_parallel = runtime_profile == VCE_RUNTIME_PROFILE_MLX_PARALLEL
    if bool(legacy_flag) != selected_parallel:
        raise HTTPException(
            422,
            "enable_mlx_whisper больше не выбирает профиль; передайте согласованный runtime_profile.",
        )

WHISPER_CACHE: Dict[str, Any] = {}

# --- CONFIGURATION GLOBALE ---

PORT_SERVEUR = 48973 if VCE_VERIFY_INSTALL else 7555

DEFAULT_VLM_MODEL_MLX = "mlx-community/Qwen3-VL-8B-Instruct-4bit"
DEFAULT_VLM_REPO_GGUF = "Qwen/Qwen3-VL-8B-Instruct-GGUF"
DEFAULT_VLM_MODEL_GGUF = "Qwen3VL-8B-Instruct-Q4_K_M.gguf"
DEFAULT_MMPROJ_GGUF = "mmproj-Qwen3VL-8B-Instruct-F16.gguf"
DEFAULT_VLM_GGUF_REVISION = "f982a07559d4a2f6c8744d840bf6fccab30eea96"  # model + mmproj from one HF snapshot
DEFAULT_TEXT_LLM_REPO_GGUF = "gguf/Qwen3.5-9B-GGUF"
DEFAULT_TEXT_LLM_MODEL_GGUF = "qwen3.5-9b-Q4_K_M.gguf"
VCE_INFERENCE_BACKEND_MLX = "mlx_metal"
VCE_INFERENCE_BACKEND_LLAMA_CPP = "llama_cpp_metal"
VCE_BACKEND_DIAGNOSTICS: contextvars.ContextVar = contextvars.ContextVar(
    "vce_backend_diagnostics", default=None
)
DEFAULT_WHISPER_MODEL = "large"

DEFAULT_SCENE_THRESHOLD = 0.15
DEFAULT_MIN_DURATION = 1.5
MAX_TOTAL_VIDEO_DURATION = 4 * 60 * 60  # 4h max


DEFAULT_VLM_MAX_TOKENS_SCENE = 1024
DEFAULT_VLM_MAX_TOKENS_SUMMARY = 2048

if platform.system() == "Darwin":
    ACTIVE_DEFAULT_VLM = DEFAULT_VLM_MODEL_MLX
else:
    ACTIVE_DEFAULT_VLM = DEFAULT_VLM_MODEL_GGUF

ALLOWED_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"}

gpu_lock = asyncio.Lock()
CANCEL_EVENTS: Dict[str, threading.Event] = {}

JOB_PROGRESS: Dict[str, Dict[str, Any]] = {}
JOB_PROGRESS_PHASE_BOUNDS = {
    "starting": (0.5, 1.5, 4.0),
    "validated": (1.5, 2.8, 3.0),
    "detect_scenes": (2.8, 4.5, 10.0),
    "scenes_detected": (4.5, 4.5, 0.0),
    "whisper": (4.5, 18.0, 50.0),
    "whisper_done": (18.0, 18.0, 0.0),
    "load_vlm": (18.0, 20.0, 8.0),
    "scene_analysis": (20.0, 76.0, 16.0),
    "summary": (76.0, 80.0, 18.0),
    "release_models": (80.0, 80.5, 4.0),
    "text_llm_loading_cached": (80.5, 84.5, 25.0),
    "text_llm_loading_cold": (80.5, 88.0, 180.0),
    "text_llm_generating_cached": (84.5, 97.6, 100.0),
    "text_llm_generating_cold": (88.0, 97.6, 120.0),
    "text_llm_repair": (97.6, 98.7, 45.0),
    "compile_output": (99.0, 99.6, 3.0),
    "completed": (100.0, 100.0, 0.0),
}

# Cold start allocates a much larger weight to the one-time HF model download.
# Stage weights shrink proportionally before text LLM so the bar stays monotonic.
JOB_PROGRESS_PHASE_BOUNDS_COLD = {
    "starting": (0.3, 1.0, 4.0),
    "validated": (1.0, 2.0, 3.0),
    "detect_scenes": (2.0, 4.0, 10.0),
    "scenes_detected": (4.0, 4.0, 0.0),
    "whisper": (4.0, 9.0, 50.0),
    "whisper_done": (9.0, 9.0, 0.0),
    "load_vlm": (9.0, 10.0, 8.0),
    "scene_analysis": (10.0, 35.0, 16.0),
    "summary": (35.0, 37.0, 18.0),
    "release_models": (37.0, 37.5, 4.0),
    "text_llm_loading_cached": (37.5, 82.5, 25.0),
    "text_llm_loading_cold": (37.5, 82.5, 240.0),
    "text_llm_generating_cached": (82.5, 97.5, 100.0),
    "text_llm_generating_cold": (82.5, 97.5, 120.0),
    "text_llm_repair": (97.5, 98.6, 45.0),
    "compile_output": (99.0, 99.6, 3.0),
    "completed": (100.0, 100.0, 0.0),
}


# Report post-processing lives in the importable, model-free core module so it can be
# unit-tested without ML dependencies. The engine re-exports it for backward compatibility.
from vce_core.text_reconcile import (
    _text_llm_normalize_list,
    postprocess_text_llm_payload,
)


def set_job_progress(
    job_id: str,
    phase: str,
    percent: Optional[float] = None,
    message: str = "",
    *,
    indeterminate: bool = False,
    **extra: Any,
) -> None:
    """Store weighted stage bounds; GET /progress interpolates gradually within a stage."""
    if not job_id:
        return
    now = time.time()
    previous = JOB_PROGRESS.get(job_id, {})
    status = extra.pop("status", "running")
    old_phase = str(previous.get("phase", ""))
    scene_index = extra.get("scene_index")
    scene_total = extra.get("scene_total")
    same_scene_changed = phase == "scene_analysis" and scene_index is not None and scene_index != previous.get("scene_index")
    reset_clock = old_phase != phase or same_scene_changed
    job_started_at = float(previous.get("started_at", now))
    phase_started_at = now if reset_clock else float(previous.get("phase_started_at", now))

    model_cached = bool(extra.get("model_cached", previous.get("model_cached", True)))
    active_bounds = JOB_PROGRESS_PHASE_BOUNDS if model_cached else JOB_PROGRESS_PHASE_BOUNDS_COLD
    if phase == "text_llm_loading":
        bounds_key = "text_llm_loading_cached" if model_cached else "text_llm_loading_cold"
        lo, hi, expected = active_bounds[bounds_key]
        extra["model_cached"] = model_cached
    elif phase == "text_llm_generating":
        bounds_key = "text_llm_generating_cached" if model_cached else "text_llm_generating_cold"
        lo, hi, expected = active_bounds[bounds_key]
        extra["model_cached"] = model_cached
    elif phase == "scene_analysis":
        phase_lo, phase_hi, expected = active_bounds[phase]
        if scene_index is not None and scene_total:
            total = max(1, int(scene_total))
            idx = max(1, min(total, int(scene_index)))
            lo = phase_lo + (idx - 1) * (phase_hi - phase_lo) / total
            hi = phase_lo + idx * (phase_hi - phase_lo) / total
            expected = max(7.0, min(28.0, float(extra.get("scene_expected_seconds", 15.0))))
        else:
            lo, hi, expected = phase_lo, min(phase_hi, phase_lo + 1.5), 6.0
    elif phase in active_bounds:
        lo, hi, expected = active_bounds[phase]
    else:
        lo = float(previous.get("percent", 0) or 0)
        hi = max(lo, float(percent if percent is not None else lo))
        expected = 10.0

    # For discrete milestones, never use the old hard-coded, unweighted percentages.
    # Milestones must follow the selected warm/cold profile (otherwise a cold run
    # could jump forward to warm-profile percentages after scene detection).
    fixed_milestones = {
        "starting": active_bounds["starting"][1],
        "validated": active_bounds["validated"][1],
        "scenes_detected": active_bounds["scenes_detected"][1],
        "whisper_done": active_bounds["whisper_done"][1],
        "release_models": active_bounds["release_models"][1],
        "compile_output": active_bounds["compile_output"][0],
        "completed": active_bounds["completed"][1],
    }
    dynamic = phase in {
        "detect_scenes", "whisper", "load_vlm", "scene_analysis", "summary",
        "text_llm_loading", "text_llm_generating", "text_llm_repair",
    }
    if phase in fixed_milestones:
        current_percent = fixed_milestones[phase]
        dynamic = False
    elif phase == "scene_analysis" and percent is not None and scene_index is not None:
        current_percent = hi
        dynamic = False
    elif dynamic:
        current_percent = lo
    elif percent is not None:
        current_percent = max(lo, min(hi, float(percent)))
    else:
        current_percent = lo

    if status in {"failed", "stopped"}:
        current_percent = float(previous.get("last_reported_percent", previous.get("percent", current_percent)) or current_percent)
        dynamic = False

    # Keep the bar monotonic, except that a new job is initialized from zero.
    last = float(previous.get("last_reported_percent", previous.get("percent", 0.0)) or 0.0)
    if phase not in {"starting"}:
        current_percent = max(current_percent, last)

    record: Dict[str, Any] = {
        "job_id": job_id,
        "phase": str(phase),
        "status": status,
        "percent": round(max(0.0, min(current_percent, 100.0)), 1),
        "indeterminate": bool(indeterminate and percent is None and status == "running"),
        "progress_dynamic": bool(dynamic and status == "running"),
        "progress_start_percent": round(max(0.0, min(lo, 100.0)), 2),
        "progress_end_percent": round(max(0.0, min(hi, 100.0)), 2),
        "progress_expected_seconds": max(1.0, float(extra.pop("expected_seconds", expected))) if dynamic else 1.0,
        "message": str(message)[:300],
        "started_at": job_started_at,
        "phase_started_at": phase_started_at,
        "updated_at": now,
        "elapsed_seconds": round(max(0.0, now - job_started_at), 1),
        "last_reported_percent": round(max(0.0, min(current_percent, 100.0)), 1),
        # Carry the cache state across every intermediate stage, not only LLM callbacks.
        "model_cached": model_cached,
    }
    if phase == "scene_analysis" and scene_index is not None and scene_total:
        record["scene_index"] = int(scene_index)
        record["scene_total"] = int(scene_total)
    record.update(extra)
    JOB_PROGRESS[job_id] = record
    if len(JOB_PROGRESS) > 128:
        oldest = sorted(JOB_PROGRESS.items(), key=lambda pair: float(pair[1].get("updated_at", 0)))
        for old_id, _ in oldest[:max(1, len(JOB_PROGRESS) - 96)]:
            if old_id != job_id:
                JOB_PROGRESS.pop(old_id, None)








LOCAL_VIDEO_SELECTIONS: Dict[str, str] = {}
OUTPUT_FILE_REGISTRY: Dict[str, tuple[Path, str]] = {}

# --- SYSTEM PROMPTS ---

BASE_VISUAL_PROMPT = """
Describe only what the frames of this scene visibly show. Return one JSON object with:
- "description": brief factual description with relevant readable text.
- "tags": an object with "people_count" (integer), "place_type", "main_action",
  "emotional_tone", and "movement_level" ("low", "medium", or "high").
Copy relevant labels, numbers, units and signs exactly. Keep each value with its own label.
Check OCR against the frame. Omit uncertain text and details. Attribute speech to the speaker.
Count people in the scene, excluding avatars and portraits shown in an interface.
Use "other" if the location cannot be determined.
Match the requested language, or the predominant scene language.
""".strip()

BASE_SUMMARY_PROMPT = """
You are summarizing a video based on scene-level notes (audio + visual context).

Write a global summary of the video, answering:
- What is it about (main topic / content)?
- In what context does it happen (place, type of situation)?
- What is the overall tone (calm, tense, professional, intimate, etc.)?

Rules:
- Use clear, natural language.
- Use the language of the user instructions when present; otherwise use the predominant language in the source material.
- If you return JSON, use exactly: {"summary": "..."} and nothing else.
""".strip()


# --- MOTEUR VLM ---

def release_accelerator_memory(stage: str = "") -> None:
    """Release unused PyTorch MPS and MLX allocator caches between model stages."""
    gc.collect()
    try:
        torch = _vce_loaded_backend_module("torch")
        if torch is not None and hasattr(torch, "mps") and torch.backends.mps.is_available():
            try:
                torch.mps.synchronize()
            except Exception:
                # Synchronization only improves cache cleanup; continue if unsupported.
                pass
            torch.mps.empty_cache()
    except Exception as exc:
        print(f"⚠️ Не удалось очистить кэш PyTorch MPS ({stage}): {exc}")
    try:
        mx = _vce_loaded_backend_module("mlx.core")
        if mx is not None:
            clear_cache = getattr(mx, "clear_cache", None)
            if callable(clear_cache):
                clear_cache()
            else:
                # Compatibility fallback for versions exposing this only under mx.metal.
                metal_api = getattr(mx, "metal", None)
                metal_clear_cache = getattr(metal_api, "clear_cache", None)
                if callable(metal_clear_cache):
                    metal_clear_cache()
                else:
                    raise RuntimeError("В этой версии MLX нет доступного clear_cache API")
    except Exception as exc:
        print(f"⚠️ Не удалось очистить кэш MLX ({stage}): {exc}")
    gc.collect()


def is_gpu_memory_error(exc: BaseException) -> bool:
    """Return True only for allocation failures that may recover after smaller inputs.

    A command-buffer timeout or SubmissionsIgnored is not an allocation OOM:
    Metal may already have stopped accepting commands, so retrying VLM kernels
    at smaller image sizes only delays the outer fail-safe.
    """
    message = str(exc).lower()
    return any(token in message for token in (
        "insufficient memory",
        "outofmemory",
        "out of memory",
        "kIOGPUCommandBufferCallbackErrorOutOfMemory".lower(),
        "failed to allocate",
        "allocation failed",
        "bad_alloc",
    ))


def resize_images_for_oom_retry(images: List[Image.Image], max_side: int) -> List[Image.Image]:
    """Make smaller copies for a bounded retry; never mutate OCR source images."""
    resized: List[Image.Image] = []
    resampling = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS
    for image in images:
        candidate = image.copy()
        if max(candidate.size) > max_side:
            candidate.thumbnail((max_side, max_side), resampling)
        resized.append(candidate)
    return resized


def ensure_opencv_compatible_video(file_path: str) -> str:
    """Return file_path if OpenCV can decode it; otherwise make a temporary H.264 proxy."""
    path = Path(file_path).expanduser().resolve()
    if not path.is_file() or path.stat().st_size == 0:
        raise HTTPException(400, f"Видео не найдено или файл пуст: {path.name}")

    cap = cv2.VideoCapture(str(path))
    opened = cap.isOpened()
    ret, frame = cap.read() if opened else (False, None)
    cap.release()
    if opened and ret and frame is not None:
        return str(path)

    ffprobe = shutil.which("ffprobe")
    ffmpeg = shutil.which("ffmpeg")
    if not ffprobe:
        raise HTTPException(
            400,
            f"OpenCV не смог прочитать видео «{path.name}», а ffprobe не найден. "
            "Установите FFmpeg (ffmpeg и ffprobe) и повторите выбор файла."
        )
    try:
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False, timeout=_vce_bounded_timeout_seconds("ffprobe_timeout", 45, 5, 300),
        )
    except Exception as exc:
        raise HTTPException(400, f"Не удалось проверить видео «{path.name}» через ffprobe: {exc}") from exc

    try:
        probe_data = json.loads(probe.stdout or "{}")
    except json.JSONDecodeError:
        probe_data = {}
    video_streams = [
        stream for stream in (probe_data.get("streams") or [])
        if stream.get("codec_type") == "video"
    ]
    if probe.returncode != 0 or not video_streams:
        details = (probe.stderr or "").strip()[-600:]
        raise HTTPException(
            400,
            f"Файл «{path.name}» не содержит читаемого видеопотока или повреждён. "
            f"ffprobe: {details or 'видеопоток не обнаружен'}"
        )

    if not ffmpeg:
        raise HTTPException(
            400,
            f"Видеопоток в «{path.name}» найден, но OpenCV не может его декодировать. "
            "FFmpeg не найден для создания совместимой временной копии."
        )

    codec = str(video_streams[0].get("codec_name") or "неизвестный")
    fd, proxy_path = tempfile.mkstemp(prefix="vce_compatible_", suffix=".mp4")
    import os
    os.close(fd)
    os.unlink(proxy_path)  # FFmpeg creates the output file itself.
    conversion_timeout = _vce_media_conversion_timeout_seconds()
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(path),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", "scale=1920:1920:force_original_aspect_ratio=decrease:force_divisible_by=2",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", proxy_path,
    ]
    try:
        converted = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False, timeout=conversion_timeout,
        )
        if converted.returncode != 0 or not Path(proxy_path).is_file() or Path(proxy_path).stat().st_size == 0:
            details = (converted.stderr or "").strip()[-1000:]
            raise RuntimeError(details or f"ffmpeg завершился с кодом {converted.returncode}")
        test_cap = cv2.VideoCapture(proxy_path)
        proxy_opened = test_cap.isOpened()
        proxy_read, _ = test_cap.read() if proxy_opened else (False, None)
        test_cap.release()
        if not proxy_opened or not proxy_read:
            raise RuntimeError("OpenCV не смог открыть даже преобразованный H.264-файл.")
    except Exception as exc:
        try:
            Path(proxy_path).unlink(missing_ok=True)
        except OSError:
            # The original validation error is more useful than a secondary proxy cleanup error.
            pass
        raise HTTPException(
            400,
            f"Видео «{path.name}» определяется как {codec}, но не декодируется OpenCV. "
            f"Не удалось создать совместимую копию: {exc}"
        ) from exc

    print(
        f"⚠️ OpenCV не открыл «{path.name}» (кодек {codec}); "
        "анализ продолжится на временной H.264-копии. Оригинал не изменён."
    )
    return proxy_path


class VLMProvider:
    def __init__(self):
        self.current_model_path = None
        self.last_load_time: float = 0.0

    def load_model(self, model_path: str):
        raise NotImplementedError

    def describe_scene(
        self,
        images: List[Image.Image],
        prompt: str,
        max_tokens: int,
    ) -> str:
        raise NotImplementedError

    def unload_model(self):
        pass


def _vce_report_vlm_retry(metadata, original_sizes, effective_sizes):
    """Report dimensions of the images actually accepted by a successful retry."""
    if metadata is not None and list(original_sizes) != list(effective_sizes):
        metadata.update(
            reason="metal_oom_retry",
            requested_image_sizes=[list(size) for size in original_sizes],
            effective_image_sizes=[list(size) for size in effective_sizes],
        )


class MLXEngine(VLMProvider):
    _supports_vlm_retry_metadata = True

    def __init__(self):
        super().__init__()
        self.model = None
        self.processor = None
        self.config = None
        self._generate_fn = None

    def load_model(self, model_path: str):
        if (self.model is not None and self.processor is not None and self.config is not None
                and callable(self._generate_fn) and self.current_model_path == model_path):
            print(f"🍎 [MLX] VLM model already loaded : {model_path}")
            self.last_load_time = 0.0
            return

        print(f"🍎 [MLX] Loading VLM : {model_path}")
        t0 = time.time()
        try:
            # Process environment intentionally overrides the saved mlx_device setting.
            device_override = os.environ.get(
                "VIDEOCONTEXT_MLX_DEVICE", str(setting("mlx_device", "metal"))
            ).strip().lower()
            if device_override not in {"auto", "metal"}:
                raise ValueError(
                    "VIDEOCONTEXT_MLX_DEVICE must be auto or metal in CPU/Metal parallel mode"
                )
            _vce_configure_mlx_metal("vlm")
            _vce_prepare_mlx_vlm_runtime()
            from mlx_vlm import load, generate
            from mlx_vlm.utils import load_config

            self.unload_model()
            self.last_load_time = 0.0

            model, processor = load(model_path, trust_remote_code=True)
            config = load_config(model_path)
            if model is None or processor is None or config is None or not callable(generate):
                raise RuntimeError("MLX VLM loader returned an incomplete model bundle.")
            # Publish all members and the matching key only after every step succeeds.
            self.model, self.processor, self.config, self._generate_fn = model, processor, config, generate
            self.current_model_path = model_path
            self.last_load_time = time.time() - t0
            print(f"✅ [MLX] VLM loaded in {self.last_load_time:.2f}s")
        except ImportError:
            raise RuntimeError(
                "Install 'mlx-vlm' in the active environment (python -m pip install mlx-vlm torchvision)."
            )

    def describe_scene(
        self,
        images: List[Image.Image],
        prompt: str,
        max_tokens: int,
        *,
        retry_metadata=None,
    ) -> str:
        if not self.model:
            raise RuntimeError("The MLX VLM model is not loaded.")

        from mlx_vlm.prompt_utils import apply_chat_template

        num_images = max(1, len(images))
        formatted_prompt = apply_chat_template(
            self.processor,
            self.config,
            prompt,
            num_images=num_images,
        )

        imgs = images if len(images) > 1 else images[0]

        try:
            output = self._generate_fn(
                self.model,
                self.processor,
                formatted_prompt,
                imgs,
                max_tokens=max_tokens,
                verbose=False,
            )
        except Exception as original_error:
            if not is_gpu_memory_error(original_error):
                raise
            last_error = original_error
            retry_succeeded = False
            original_sizes = [image.size for image in images]
            for retry_side in (768, 512):
                retry_images = resize_images_for_oom_retry(images, retry_side)
                if [image.size for image in retry_images] == original_sizes:
                    continue
                retry_input = retry_images if len(retry_images) > 1 else retry_images[0]
                release_accelerator_memory(f"VLM OOM retry {retry_side}px")
                print(
                    f"⚠️ VLM OOM: повторная попытка с кадрами до {retry_side}px; "
                    "модель и аудиоанализ сохраняются."
                )
                try:
                    output = self._generate_fn(
                        self.model,
                        self.processor,
                        formatted_prompt,
                        retry_input,
                        max_tokens=max_tokens,
                        verbose=False,
                    )
                    print(f"✅ VLM восстановился на разрешении до {retry_side}px.")
                    _vce_report_vlm_retry(retry_metadata, original_sizes, [image.size for image in retry_images])
                    retry_succeeded = True
                    break
                except Exception as retry_error:
                    if not is_gpu_memory_error(retry_error):
                        raise
                    last_error = retry_error
                    release_accelerator_memory(f"VLM OOM retry failed {retry_side}px")
            if not retry_succeeded:
                raise RuntimeError(
                    "Недостаточно памяти Metal для VLM даже после уменьшения кадра до 768/512px. "
                    "Закройте другие приложения, использующие GPU, и повторите анализ."
                ) from last_error
        text = output.text if hasattr(output, "text") else str(output)
        return text.strip()

    def unload_model(self):
        self.model = None
        self.processor = None
        self.config = None
        self._generate_fn = None
        self.current_model_path = None
        gc.collect()


def _vce_hf_gguf_file(
    repo_id: str,
    filename_or_path: str,
    revision: Optional[str] = None,
) -> str:
    """Resolve a local GGUF or download it from an exact, auditable HF revision."""
    candidate = Path(str(filename_or_path)).expanduser()
    # Explicit local paths remain supported. A bare filename with a pinned revision
    # must come from that exact HF snapshot, never from an arbitrary current directory.
    if candidate.is_absolute() or candidate.parent != Path("."):
        if candidate.is_file():
            return str(candidate.resolve())
        raise RuntimeError(f"GGUF-файл не найден: {candidate}")
    if revision is None and candidate.is_file():
        return str(candidate.resolve())
    try:
        from huggingface_hub import hf_hub_download
    except ImportError as exc:
        raise RuntimeError("Для загрузки GGUF установите huggingface_hub.") from exc
    print(
        f"⬇️ [llama.cpp] Загрузка {repo_id}/{candidate.name}"
        + (f" @ {revision}" if revision else "")
        + " в кэш Hugging Face…",
        flush=True,
    )
    return hf_hub_download(repo_id=repo_id, filename=candidate.name, revision=revision)


def _vce_require_llama_metal():
    if platform.system() != "Darwin" or platform.machine().lower() not in {"arm64", "aarch64"}:
        raise RuntimeError("llama.cpp/Metal доступен только на macOS с Apple Silicon.")
    try:
        from llama_cpp import llama_cpp as native
    except ImportError as exc:
        raise RuntimeError("llama-cpp-python не установлен. Установите Metal-сборку по docs/LLAMA_CPP_METAL_BACKEND.md.") from exc
    supports = getattr(native, "llama_supports_gpu_offload", None)
    if not callable(supports) or not supports():
        raise RuntimeError("Установленный llama-cpp-python собран без GPU offload. Нужна сборка с CMAKE_ARGS='-DGGML_METAL=on'.")
    return native


def _vce_qwen3vl_mmproj_init_keyword(handler_class: Any) -> str:
    """Resolve the projector keyword, including constructors forwarding **kwargs."""
    import inspect

    signature = inspect.signature(handler_class.__init__)
    parameters = signature.parameters
    if "mmproj_path" in parameters:
        return "mmproj_path"
    if "clip_model_path" in parameters:
        return "clip_model_path"
    if any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    ):
        # Qwen3VLChatHandler in the pinned fork forwards **kwargs to
        # MTMDBaseHandler, whose canonical projector argument is mmproj_path.
        return "mmproj_path"
    raise RuntimeError(
        "Qwen3VLChatHandler.__init__ accepts neither mmproj_path, "
        "clip_model_path, nor **kwargs: " + str(signature)
    )


class LlamaCppEngine(VLMProvider):
    """Explicit Qwen3-VL GGUF backend. It is never selected by the MLX baseline."""
    def __init__(self):
        super().__init__()
        self.llm = None
        self.chat_handler = None
        self.mmproj_path = None

    def load_model(self, model_path: str, context_size: Optional[int] = None):
        _vce_require_llama_metal()
        import inspect
        import llama_cpp
        import llama_cpp.llama_cpp as llama_core
        import llama_cpp.mtmd_cpp as mtmd_cpp
        from llama_cpp import Llama
        try:
            from llama_cpp.llama_multimodal import Qwen3VLChatHandler
        except ImportError:
            try:
                from llama_cpp.llama_chat_format import Qwen3VLChatHandler
            except ImportError as exc:
                raise RuntimeError(
                    "В этой версии llama-cpp-python отсутствует Qwen3VLChatHandler. "
                    "Установите закреплённую Qwen3-VL capable fork-сборку по docs/LLAMA_CPP_METAL_BACKEND.md."
                ) from exc

        mmproj_name = str(setting("llama_cpp_vlm_mmproj", DEFAULT_MMPROJ_GGUF))
        context_size = int(context_size or setting("llama_cpp_vlm_context", 8192))
        mmproj_path = _vce_hf_gguf_file(
            DEFAULT_VLM_REPO_GGUF, mmproj_name, revision=DEFAULT_VLM_GGUF_REVISION
        )
        model_file = _vce_hf_gguf_file(
            DEFAULT_VLM_REPO_GGUF, model_path, revision=DEFAULT_VLM_GGUF_REVISION
        )
        handler_signature = inspect.signature(Qwen3VLChatHandler.__init__)
        handler_init_keyword = _vce_qwen3vl_mmproj_init_keyword(Qwen3VLChatHandler)
        print("[VCE llama.cpp] " + json.dumps({
            "llama_cpp_version": getattr(llama_cpp, "__version__", None),
            "libllama_path": str(Path(llama_core._lib._name).resolve()),
            "libmtmd_path": str(Path(mtmd_cpp._libmtmd._name).resolve()),
            "qwen3vl_handler_signature": str(handler_signature),
            "handler_init_keyword": handler_init_keyword,
            "hf_model_revision": DEFAULT_VLM_GGUF_REVISION,
            "mmproj_path": mmproj_path,
        }, ensure_ascii=False, sort_keys=True), flush=True)
        cache_key = model_file + "|" + mmproj_path + "|n_ctx=" + str(context_size)
        if self.llm is not None and self.current_model_path == cache_key:
            self.last_load_time = 0.0
            return

        print(f"🧠 [llama.cpp/Metal VLM] Загрузка {model_file}", flush=True)
        started = time.perf_counter()
        self.llm = None
        handler_kwargs = {handler_init_keyword: mmproj_path, "verbose": True, "use_gpu": True}
        # Select the supported constructor keyword by signature. Do not catch arbitrary
        # TypeError from inside the handler: native mmproj/context errors must stay visible.
        self.chat_handler = Qwen3VLChatHandler(**handler_kwargs)
        self.llm = Llama(
            model_path=model_file,
            chat_handler=self.chat_handler,
            n_gpu_layers=-1,
            n_ctx=context_size,
            verbose=True,
        )
        # Initialize MTMD now, rather than deferring mmproj failure until the first scene.
        init_mtmd_context = getattr(self.chat_handler, "_init_mtmd_context", None)
        if not callable(init_mtmd_context):
            raise RuntimeError("Qwen3VLChatHandler lacks _init_mtmd_context; this fork build is unsupported.")
        init_mtmd_context(self.llm)
        if not bool(getattr(self.chat_handler, "is_support_vision", False)):
            raise RuntimeError("Qwen3-VL mmproj initialized but did not report vision capability.")
        self.current_model_path = cache_key
        self.mmproj_path = mmproj_path
        self.last_load_time = time.perf_counter() - started
        _vce_request_diagnostics(VCE_BACKEND_DIAGNOSTICS)["vlm"] = {
            "backend": "llama.cpp",
            "accelerator": "Metal",
            "model": model_file,
            "mmproj": mmproj_path,
            "mmproj_revision": DEFAULT_VLM_GGUF_REVISION,
            "llama_cpp_version": getattr(llama_cpp, "__version__", None),
            "libllama_path": str(Path(llama_core._lib._name).resolve()),
            "libmtmd_path": str(Path(mtmd_cpp._libmtmd._name).resolve()),
            "qwen3vl_handler_signature": str(handler_signature),
            "handler_init_keyword": handler_init_keyword,
            "mtmd_context_initialized": True,
            "gpu_layers_requested": -1,
            "gpu_offload_supported": True,
            "metal_offload_requested": True,
            "load_seconds": round(self.last_load_time, 3),
        }
        print("[VCE runtime] " + json.dumps(_vce_request_diagnostics(VCE_BACKEND_DIAGNOSTICS)["vlm"], ensure_ascii=False, sort_keys=True), flush=True)

    def describe_scene(self, images: List[Image.Image], prompt: str, max_tokens: int) -> str:
        if self.llm is None:
            raise RuntimeError("Qwen3-VL llama.cpp model is not loaded.")
        contents = []
        for img in images:
            buffered = BytesIO()
            img.save(buffered, format="JPEG", quality=92)
            encoded = base64.b64encode(buffered.getvalue()).decode("ascii")
            contents.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded}})
        contents.append({"type": "text", "text": prompt})
        response = self.llm.create_chat_completion(
            messages=[{"role": "user", "content": contents}],
            max_tokens=max_tokens,
            temperature=0.0,
        )
        return str(response["choices"][0]["message"]["content"] or "").strip()

    def unload_model(self):
        self.llm = None
        self.chat_handler = None
        self.mmproj_path = None
        self.current_model_path = None
        gc.collect()


def _vce_normalize_inference_backend(value: Optional[str] = None) -> str:
    selected = str(value if value is not None else setting("inference_backend", VCE_INFERENCE_BACKEND_MLX)).strip().lower()
    if selected not in {VCE_INFERENCE_BACKEND_MLX, VCE_INFERENCE_BACKEND_LLAMA_CPP}:
        raise RuntimeError(f"Неизвестный inference_backend: {selected}")
    return selected


def _vce_selected_vlm_model() -> str:
    if _vce_normalize_inference_backend() == VCE_INFERENCE_BACKEND_LLAMA_CPP:
        return str(setting("llama_cpp_vlm_model", DEFAULT_VLM_MODEL_GGUF))
    return str(setting("vlm_model", DEFAULT_VLM_MODEL_MLX))


def get_vlm_engine() -> VLMProvider:
    if _vce_normalize_inference_backend() == VCE_INFERENCE_BACKEND_LLAMA_CPP:
        return LlamaCppEngine()
    return MLXEngine() if platform.system() == "Darwin" else LlamaCppEngine()


# --- SCENE AND VIDEO UTILITIES ---

def compute_hsv_histogram(frame_bgr: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist(
        [hsv],
        [0, 1],
        None,
        [50, 60],
        [0, 180, 0, 256],
    )
    cv2.normalize(hist, hist, alpha=0, beta=1, norm_type=cv2.NORM_MINMAX)
    return hist.flatten()


_VCE_FFPROBE_PTS_TOLERANCE_SECONDS = 2e-6

def _vce_video_packet_end(executable, path, origin, decoded_pts=None, *, witness=False, allow_unknown_span=False, qualify_unknown_span=False):
    """Read the final displayed packet's span, not DTS, FPS or audio duration."""
    packets = subprocess.run([executable, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,duration_time,flags", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=_vce_bounded_timeout_seconds("ffprobe_timeout", 45, 5, 300))
    try:
        return _vce_video_packet_span(packets, origin, decoded_pts, witness=witness,
                                      allow_unknown_span=allow_unknown_span)
    except VideoTimelineError as original:
        if not qualify_unknown_span or witness or original.reason != "packet_duration_unknown":
            raise
        # Qualify only the already acquired packet records, never start another probe.
        try:
            pts, end = _vce_video_packet_span(packets, origin, witness=True, allow_unknown_span=True)
        except VideoTimelineError:
            raise original from None
        if end is not None:
            raise original
        return pts, None


def _vce_video_packet_span(packets, origin, decoded_pts=None, *, witness=False, allow_unknown_span=False):
    if packets.returncode or (witness and packets.stderr):
        raise VideoTimelineError("packet_probe_failed", "Cannot verify last video packet duration")
    last_pts, last_span = None, None
    duplicate_terminal = False
    terminal_tick = predecessor_tick = None
    if witness:
        # ffprobe pts_time is decimal seconds with up to six fractional digits.
        # Compare raw integer microseconds before converting/subtracting origin.
        tick_pattern = re.compile(r"(-?)([0-9]{1,20})(?:\.([0-9]{1,6}))?")
    for line in packets.stdout.splitlines():
        fields = line.split(",")
        if len(fields) >= 3 and "D" in fields[2]:
            continue
        if witness and (len(fields) < 3 or "C" in fields[2]):
            raise VideoTimelineError("packet_pts_unknown", "Incomplete video packet evidence")
        if len(fields) < 2:
            continue
        try:
            pts = float(fields[0]) - origin
        except ValueError:
            pts = float("nan")
        if witness and not np.isfinite(pts):
            raise VideoTimelineError("packet_pts_unknown", "Incomplete video packet evidence")
        if not np.isfinite(pts):
            continue
        if witness:
            raw = tick_pattern.fullmatch(fields[0])
            if raw is None:
                raise VideoTimelineError("packet_pts_unknown", "Incomplete video packet evidence")
            sign, seconds, fraction = raw.groups()
            tick = int(seconds) * 1_000_000 + int((fraction or "").ljust(6, "0"))
            if sign:
                tick = -tick
            if terminal_tick is None or tick > terminal_tick:
                predecessor_tick, terminal_tick = terminal_tick, tick
            elif predecessor_tick is None or tick > predecessor_tick:
                predecessor_tick = tick
        if last_pts is not None and pts < last_pts:
            continue
        try:
            span = float(fields[1])
        except ValueError:
            span = None
        if last_pts is not None and pts == last_pts:
            if witness:
                duplicate_terminal = True
            if span != last_span:
                # Reject only if the ambiguous packet remains the final one.
                last_span = float("nan")
                continue
        else:
            duplicate_terminal = False
        last_pts, last_span = pts, span
    tolerance = _VCE_FFPROBE_PTS_TOLERANCE_SECONDS
    # Bound the two raw-to-normalized float rounding errors by half an ULP
    # at each conversion/subtraction; if uncertainty could cross the existing
    # matching tolerance, this pair cannot identify the terminal frame.
    if witness and predecessor_tick is not None:
        step = sum(abs(float(np.spacing(value))) for value in
                   (terminal_tick / 1_000_000, predecessor_tick / 1_000_000,
                    last_pts, predecessor_tick / 1_000_000 - origin)) / 2
        separation = terminal_tick - predecessor_tick
        duplicate_terminal |= (separation <= round(2 * tolerance * 1_000_000)
                               or separation / 1_000_000 <= 2 * tolerance + step)
    if duplicate_terminal:
        raise VideoTimelineError("packet_pts_unknown", "Final video packet presentation timestamp is not uniquely distinguishable")
    if last_pts is None or last_span is None or not np.isfinite(last_span) or last_span <= 0:
        if witness and allow_unknown_span and last_pts is not None:
            # A qualified terminal PTS can remain evidence without a known span.
            return last_pts, None
        raise VideoTimelineError("packet_duration_unknown", "Final video packet duration unavailable; refusing guessed scene end")
    if decoded_pts is not None and abs(last_pts - decoded_pts) > _VCE_FFPROBE_PTS_TOLERANCE_SECONDS:
        raise VideoTimelineError("packet_pts_mismatch", "Last decoded PTS does not match the last displayed video packet",
                                 decoded_pts=decoded_pts, packet_pts=last_pts, packet_duration=last_span, origin=origin)
    end = last_pts + last_span
    return (last_pts, end) if witness else end


def _vce_video_timeline(path, *, audio_only=False):
    """Use the media container presentation clock for every stream selection."""
    executable = _vce_which_binary("ffprobe")
    if not executable:
        raise ValueError("ffprobe required to verify video/audio timestamp alignment")
    try:
        snapshot = source_snapshot(path)
    except OSError:
        snapshot = None
    probe = subprocess.run([executable, "-v", "error", "-show_entries",
        "stream=index,codec_type,start_time,start_pts,duration,time_base:format=start_time,duration", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=_vce_bounded_timeout_seconds("ffprobe_timeout", 45, 5, 300))
    if probe.returncode:
        raise VideoTimelineError("stream_probe_failed", "Cannot verify media timeline")
    data = json.loads(probe.stdout)
    streams = data.get("streams", [])
    presentation = PresentationSource.from_metadata(data,audio_only=audio_only)
    video = next((x for x in streams if x.get("codec_type") == "video"), None)
    if audio_only or video is None:
        return {"presentation_source": presentation, "source_snapshot": snapshot, "video_unavailable": True}
    format_start = data.get("format", {}).get("start_time")
    origin = format_start
    start = video.get("start_time")
    if origin in (None, "N/A") or start in (None, "N/A"):
        raise VideoTimelineError("unknown_start", "Media start timestamps unavailable; refusing assumed AV alignment")
    origin = float(origin)
    offset = float(start) - origin
    if not np.isfinite(offset):
        raise ValueError("Nonfinite media timeline offset")
    duration = video.get("duration")
    terminal_packet = None
    single_video = sum(s.get("codec_type") == "video" for s in streams) == 1
    if duration not in (None, "N/A"):
        end = offset + float(duration)
    else:
        # Matroska commonly lacks stream.duration; container duration may
        # include a longer audio tail and cannot establish a video boundary.
        if single_video:
            try:
                pts, end = _vce_video_packet_end(executable, path, origin, witness=True, allow_unknown_span=True)
            except VideoTimelineError as exc:
                if exc.reason != "packet_duration_unknown":
                    raise
                pts, end = None, None
            try:
                same_source = snapshot is not None and source_snapshot(path) == snapshot
            except OSError:
                same_source = False
            if not same_source:
                raise VideoTimelineError("packet_source_changed", "Video changed during packet verification")
            if pts is not None:
                terminal_packet = (snapshot, pts, end)
        else:
            end = _vce_video_packet_end(executable, path, origin)
    if end is not None and (not np.isfinite(end) or end <= offset):
        raise ValueError("Invalid video stream duration")
    time_base = video.get("time_base")
    return {"presentation_source": presentation, "offset": offset, "end": end, "origin": origin, "ffprobe": executable, "format_start": format_start,
             "format_duration": data.get("format", {}).get("duration"),
            "single_video": single_video,
            "single_source_start_pts": video.get("start_pts") if single_video else None,
            "first_video_start_pts": video.get("start_pts"),
            "terminal_packet": terminal_packet, "source_snapshot": snapshot,
            "time_base": time_base if isinstance(time_base, str) and re.fullmatch(r"\d+/\d+", time_base) else None}


class TimestampVideoReader:
    """Bounded sequential PTS reader. Never seek into an undecodable open GOP.

    OpenCV POS_MSEC may use a nonzero decoder origin. Pair relative decoded PTS
    with the original first display point before claiming presentation times. Preserve real gaps;
    return the displayed (preceding) frame with its actual timestamp, not a
    fabricated frame at the requested time. Only two decoded frames are held.
    """
    def __init__(self, path, exact_index=None, *, source_presentation=None, decoder_anchor=None, presentation_witness=None, calibrating=False):
        self.path = str(path)
        self.exact_index = exact_index if exact_index and exact_index.same_file(path) else None
        self.ordinal = self.previous_ordinal = -1
        if source_presentation is None:
            self.source_path, timeline = self.path, _vce_video_timeline(path)
        else:
            self.source_path, timeline = source_presentation
            if timeline.get("source_snapshot") != source_snapshot(self.source_path):
                raise VideoTimelineError("packet_source_changed", "Original media changed during preparation")
        try:
            self.prepared_stat = source_snapshot(self.path)
        except OSError:
            self.prepared_stat = None
        self.presentation_index = None
        self.presentation_stat = None
        self.source_first_relative = 0.0
        if presentation_witness is not None:
            self.presentation_index, self.presentation_stat = presentation_witness
            if (not self.presentation_index.ready or not self.presentation_index.ticks
                    or not self.presentation_index.same_file(self.source_path)
                    or self.prepared_stat != self.presentation_stat):
                raise VideoTimelineError("packet_source_changed", "Paired presentation source changed")
            self.source_first_relative = (self.presentation_index.ticks[0] - self.presentation_index.start) * self.presentation_index.scale
        self.offset = timeline["offset"]
        self.end_time = timeline["end"]
        self.timeline = timeline
        self.cap = cv2.VideoCapture(self.path)
        self.previous = None
        self.lookahead = None
        self.last_pts = None
        self.last_interval = None
        self.decoder_first_pts = None
        self.decoder_anchor = decoder_anchor
        self.calibrating = calibrating
        self.eof = False

    def isOpened(self):
        return self.cap.isOpened()

    def release(self):
        self.cap.release()
        self.previous = self.lookahead = None

    def _next(self, pixels_from=None):
        if pixels_from is None:
            ok, frame = self.cap.read()
        else:
            # FFmpeg grab advances and decodes PTS; retrieve converts to BGR.
            # Scene detection only consumes pixels on its actual sample boundary.
            ok, frame = self.cap.grab(), None
        if not ok:
            self.eof = True
            return None
        raw_pts = float(self.cap.get(cv2.CAP_PROP_POS_MSEC)) / 1000.0
        if self.decoder_first_pts is None:
            if self.decoder_anchor is not None and raw_pts != self.decoder_anchor:
                raise VideoTimelineError("decoder_origin_changed", "Decoded source clock differs between readers")
            if not self.calibrating and raw_pts != 0.0 and (self.decoder_anchor is None or self.presentation_index is None):
                raise VideoTimelineError("decoder_origin_unverified", "Nonzero decoder origin lacks original presentation pairing")
            self.decoder_first_pts = raw_pts
        pts = raw_pts - self.decoder_first_pts + self.source_first_relative + self.offset
        if not np.isfinite(pts) or (self.last_pts is not None and pts <= self.last_pts):
            raise VideoTimelineError(
                "non_monotonic_pts", "Video PTS missing/non-monotonic; refusing fabricated frame timestamps",
                previous_pts=self.last_pts, decoded_pts=pts if np.isfinite(pts) else None,
                offset=self.offset, origin=self.timeline["origin"], time_base=self.timeline.get("time_base"),
            )
        if pixels_from is not None and pts + 1e-7 >= pixels_from:
            ok, frame = self.cap.retrieve()
            if not ok:
                raise ValueError("Could not retrieve decoded scene sample")
        if self.last_pts is not None:
            self.last_interval = pts - self.last_pts
        self.last_pts = pts
        self.ordinal += 1
        return pts, frame

    def _calculated_final_end(self, last_decoded_pts):
        # A presentation estimate only, not a witness requiring another frame.
        fps = float(self.cap.get(cv2.CAP_PROP_FPS) or 0.0)
        if np.isfinite(fps) and fps > 0:
            interval = 1.0 / fps
        else:
            interval = self.last_interval
        if interval is not None and np.isfinite(interval) and interval > 0:
            end = last_decoded_pts + interval
            if np.isfinite(end) and end > last_decoded_pts:
                return end
        raise VideoTimelineError("packet_duration_unknown", "No reasonable calculated video duration is available")

    def final_end(self, last_decoded_pts):
        # This result exists only when timeline construction already completed the
        # video-only metadata pass, with one unambiguous source video stream.
        if terminal := self.timeline.get("terminal_packet"):
            snapshot, pts, end = terminal
            try:
                same_source = source_snapshot(self.source_path) == snapshot
            except OSError:
                same_source = False
            if not same_source:
                raise VideoTimelineError("packet_source_changed", "Video changed since packet verification")
            if abs(pts - last_decoded_pts) > _VCE_FFPROBE_PTS_TOLERANCE_SECONDS:
                raise VideoTimelineError("packet_pts_mismatch",
                                         "Last decoded PTS does not match the last displayed video packet",
                                         decoded_pts=last_decoded_pts, packet_pts=pts,
                                         origin=self.timeline["origin"], time_base=self.timeline.get("time_base"))
            return end if end is not None else self._calculated_final_end(last_decoded_pts)
        if self.end_time is None:
            return self._calculated_final_end(last_decoded_pts)
        if self.end_time > last_decoded_pts + _VCE_FFPROBE_PTS_TOLERANCE_SECONDS:
            return self.end_time
        # Stream-copy edits can put a valid displayed frame at the declared
        # stream end. Reconcile with that exact frame's packet, not nominal FPS.
        try:
            end = _vce_video_packet_end(
                self.timeline["ffprobe"], self.source_path, self.timeline["origin"], last_decoded_pts,
                qualify_unknown_span=self.timeline.get("single_video") is True)
            if isinstance(end, tuple):
                pts, _ = end
                snapshot = self.timeline.get("source_snapshot")
                try:
                    same_source = snapshot is not None and source_snapshot(self.source_path) == snapshot
                except OSError:
                    same_source = False
                if not same_source:
                    raise VideoTimelineError("packet_duration_unknown",
                        "Final video packet duration unavailable; refusing guessed scene end")
                if abs(pts - last_decoded_pts) > _VCE_FFPROBE_PTS_TOLERANCE_SECONDS:
                    raise VideoTimelineError("packet_pts_mismatch",
                        "Last decoded PTS does not match the last displayed video packet",
                        decoded_pts=last_decoded_pts, packet_pts=pts, origin=self.timeline["origin"])
                return self._calculated_final_end(last_decoded_pts)
        except VideoTimelineError as exc:
            exc.measurements.update(offset=self.offset, stream_end=self.end_time,
                                    time_base=self.timeline.get("time_base"))
            raise
        if not np.isfinite(end) or end <= last_decoded_pts:
            raise VideoTimelineError(
                "end_before_decoded_pts", "Video end precedes last decoded PTS",
                offset=self.offset, origin=self.timeline["origin"], time_base=self.timeline.get("time_base"),
                stream_end=self.end_time, decoded_pts=last_decoded_pts,
                packet_end=end if np.isfinite(end) else None,
            )
        return end

    def read_at(self, target):
        if self.presentation_index is not None and (
                not self.presentation_index.same_file(self.source_path)
                or source_snapshot(self.path) != self.presentation_stat):
            raise VideoTimelineError("packet_source_changed", "Paired presentation source changed")
        target = float(target)
        if target < 0 or not np.isfinite(target):
            raise ValueError("Invalid frame target")
        if self.previous is not None and target < self.previous[0]:
            self.release()
            self.cap = cv2.VideoCapture(self.path)
            self.previous = self.lookahead = self.last_pts = None
            self.last_interval = None
            self.decoder_first_pts = None
            self.ordinal = self.previous_ordinal = -1
            self.eof = False
        while True:
            if self.lookahead is None and not self.eof:
                self.lookahead = self._next()
            if self.lookahead is None:
                ix = self.presentation_index or self.exact_index
                previous = self.previous
                upcoming = self.ordinal + 1
                # A verified earlier decode can prove this sampling reader
                # missed a frame already due. A true gap still uses the prior
                # displayed frame. Never initiate another scan from here.
                if (ix is not None and previous is not None and self.previous_ordinal == self.ordinal
                        and 0 < upcoming < len(ix.ticks) and ix.ticks[upcoming] > ix.ticks[upcoming - 1]
                        and self.presentation_frame(previous)):
                    tick = ix.ticks[upcoming]
                    relative = (tick - ix.start) * ix.scale
                    due = self.offset + relative
                    if previous[0] < due <= target and ix.matches(upcoming, tick, relative):
                        raise VideoTimelineError(
                            "decoded_tail_incomplete", "Video decoder stopped before a confirmed later source frame",
                            decoded_pts=previous[0], source_tick=tick, origin=self.timeline["origin"],
                            time_base=self.timeline.get("time_base"),
                        )
                return previous
            if self.lookahead[0] > target + 1e-7:
                return self.previous
            self.previous, self.lookahead = self.lookahead, None
            self.previous_ordinal = self.ordinal

    def presentation_frame(self, item):
        if self.decoder_anchor is None and self.decoder_first_pts != 0.0:
            return {}
        if self.presentation_index is None:
            return self.source_frame(item)
        if (item is not self.previous or self.cap.getBackendName() != "FFMPEG"
                or source_snapshot(self.path) != self.presentation_stat):
            return {}
        return self.presentation_index.identity(self.source_path, self.previous_ordinal, item[0] - self.offset) or {}

    def source_frame(self, item):
        if self.decoder_anchor is None and self.decoder_first_pts != 0.0:
            return {}
        if not self.exact_index or not self.cap.isOpened() or self.cap.getBackendName()!="FFMPEG" or item is not self.previous:
            return {}
        return self.exact_index.identity(self.path, self.previous_ordinal, item[0]-self.offset) or {}



def detect_scenes(video_path: str, threshold: float, min_duration: float,
                  max_duration: float, histogram_max_side=None, on_frame=None, source_index_out=None,
                  source_presentation=None, decoder_anchor_out=None, presentation_witness_out=None) -> List[Dict[str, float]]:
    reader = TimestampVideoReader(video_path, source_presentation=source_presentation, calibrating=True)
    if not reader.isOpened():
        raise ValueError("Could not read the video.")
    scan = None
    converted = source_presentation is not None and Path(reader.source_path).resolve() != Path(video_path).resolve()
    pair_required = converted
    # The declared stream start is not necessarily its first displayed frame.
    # Read the first actual original AVFrame before calibrating any decoder.
    # An ordinary zero-relative source can close this first-frame witness early;
    # converted/nonzero anchors or requested exact evidence reuse the full scan.
    pair_timeline = dict(reader.timeline, single_source_start_pts=reader.timeline.get(
        "first_video_start_pts", reader.timeline.get("single_source_start_pts")))
    try:
        scan = SourceFrameScan(reader.source_path, pair_timeline, _vce_bounded_timeout_seconds("ffprobe_timeout", 45, 5, 300))
        tick = scan.first_tick()
        reader.source_first_relative = (tick - scan.index.start) * scan.index.scale
        if not np.isfinite(reader.source_first_relative) or reader.source_first_relative + reader.offset < 0:
            raise ValueError("First actual video frame outside verified presentation clock")
    except (ValueError, TypeError, OSError, ArithmeticError, TimeoutError) as exc:
        if scan is not None:
            scan.close()
        reader.release()
        raise VideoTimelineError("prepared_timeline_unverified", "Cannot establish first actual original video frame") from exc
    scenes, last_hist = [], None
    start_sec, next_sample, last_pts = 0.0, 0.0, None
    first_pts = None
    try:
        while True:
            if on_frame is not None:
                on_frame()
            item = reader._next(next_sample) if source_index_out is not None and reader.cap.getBackendName() == "FFMPEG" else reader._next()
            if item is None:
                break
            curr_sec, frame = item
            if first_pts is None:
                first_pts = curr_sec
                # Nonzero original/decoder anchors require complete pairing;
                # a zero-relative untransformed source need not decode twice.
                pair_required = converted or reader.decoder_first_pts != 0.0 or reader.source_first_relative != 0.0
                exact_requested = (source_index_out is not None and reader.timeline.get("single_video") is True
                                   and reader.cap.getBackendName() == "FFMPEG")
                if pair_required and reader.cap.getBackendName() != "FFMPEG":
                    raise VideoTimelineError("prepared_timeline_unverified", "Cannot pair decoder with original frame timestamps")
                if not pair_required and not exact_requested:
                    scan.close()
                    scan = None
            last_pts = curr_sec
            if scan:
                try:
                    scan.consume(curr_sec - reader.offset)
                except (ValueError, OSError, ArithmeticError, TimeoutError) as exc:
                    if pair_required:
                        raise VideoTimelineError("prepared_timeline_mismatch", "Decoded frame timestamp differs from original") from exc
                    scan.close()
                    scan = None
            if curr_sec + 1e-7 < next_sample:
                continue
            next_sample = curr_sec + 1.0
            if histogram_max_side is not None and max(frame.shape[:2]) > histogram_max_side:
                frame = resize_keep_aspect(frame, histogram_max_side)
            hist = compute_hsv_histogram(frame)
            change = last_hist is not None and (1.0 - cv2.compareHist(last_hist, hist, cv2.HISTCMP_CORREL)) > threshold
            if ((change and curr_sec - start_sec >= min_duration)
                    or curr_sec - start_sec >= max_duration):
                scenes.append({"start": start_sec, "end": curr_sec})
                start_sec = curr_sec
            last_hist = hist
        if pair_required and last_pts is None:
            raise VideoTimelineError("prepared_timeline_unverified", "No displayed frame can be paired with original")
        if last_pts is not None:
            # Use exact end where known; otherwise a calculated presentation envelope.
            final_end = reader.final_end(last_pts)
            if final_end > start_sec:
                scenes.append({"start": start_sec, "end": final_end})
        if scan:
            try:
                index = scan.finish(paired_source=reader.timeline.get("source_snapshot"))
                if (source_index_out is not None and not converted
                        and reader.timeline.get("single_video") is True and reader.cap.getBackendName() == "FFMPEG"):
                    source_index_out.append(index)
                prepared_same = reader.prepared_stat is not None and source_snapshot(reader.path) == reader.prepared_stat
                if pair_required and not prepared_same:
                    raise VideoTimelineError("packet_source_changed", "Prepared video changed during frame pairing")
                if presentation_witness_out is not None and prepared_same:
                    presentation_witness_out.append((index, reader.prepared_stat))
                # Same presentation clock, not a second timeline. The first
                # displayed frame may follow the beginning of the speech scene.
                if (scenes and first_pts is not None and first_pts > scenes[0]["start"]
                        and index.identity(reader.source_path, 0, first_pts - reader.offset) is not None):
                    scenes[0]["first_display_pts"] = first_pts
            except SourceFrameTailMismatch as exc:
                raise VideoTimelineError(
                    "decoded_tail_incomplete", "Video decoder stopped before a confirmed later source frame",
                    decoded_pts=last_pts, source_tick=exc.source_tick,
                    origin=reader.timeline["origin"], time_base=reader.timeline.get("time_base"),
                ) from exc
            except (ValueError, OSError, ArithmeticError, TimeoutError) as exc:
                if pair_required:
                    raise VideoTimelineError("prepared_timeline_mismatch", "Decoded frame sequence differs from original") from exc
    finally:
        if scan:
            scan.close()
        reader.release()
    if decoder_anchor_out is not None:
        decoder_anchor_out.append(reader.decoder_first_pts)
    return scenes




def _vce_auto_download_dimension(
    vlm_resolution: int,
    analysis_mode: str,
    skip_visual: bool,
    enable_apple_ocr: bool,
) -> int:
    """Choose a source raster from the active VLM/OCR settings, not yt-dlp's largest format."""
    try:
        requested_vlm_side = int(vlm_resolution)
    except (TypeError, ValueError):
        requested_vlm_side = 1280

    mode = str(analysis_mode or "full").strip().lower()
    run_vlm = mode == "full" and not bool(skip_visual)
    run_ocr = bool(enable_apple_ocr)

    if run_vlm:
        target_side = max(640, requested_vlm_side)
    elif run_ocr:
        target_side = 1280
    else:
        target_side = 640

    if run_ocr:
        target_side = max(target_side, 1280)

    target_side = max(640, min(target_side, 3840))
    return min(4320, int(round(target_side * 1.15)))


def _vce_download_format_selector(max_dimension: int | None) -> str:
    """Select the best muxed format within a strict cap; merge A/V only within that cap."""
    if max_dimension is None:
        return "best[ext=mp4]/best"
    cap = max(480, min(int(max_dimension), 4320))
    return (
        f"best[width<={cap}][height<={cap}][ext=mp4]/"
        f"best[width<={cap}][height<={cap}]/"
        f"bestvideo[width<={cap}][height<={cap}]+bestaudio"
    )


def download_video_from_url(url: str, output_template: str, max_dimension: int | None = None, progress_hook=None) -> str:
    ydl_opts = {
        "format": _vce_download_format_selector(max_dimension),
        "outtmpl": output_template,
        "quiet": True,
        "noplaylist": True,
        "retries": 5,
        "fragment_retries": 10,
        "socket_timeout": 30,
        "merge_output_format": "mp4",
        "progress_hooks": [progress_hook] if progress_hook is not None else [],
        "no_warnings": True,
        "match_filter": yt_dlp.utils.match_filter_func(
            f"duration < {MAX_TOTAL_VIDEO_DURATION}"
        ),
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        try:
            info = ydl.extract_info(url, download=True)
            return ydl.prepare_filename(info)
        except yt_dlp.utils.DownloadError as e:
            if "video is too long" in str(e).lower():
                raise ValueError("The video exceeds the maximum allowed duration.")
            raise e


def sanitize_filename(filename: str) -> str:
    name = os.path.basename(filename)
    safe_name = "".join(
        [c for c in name if c.isalnum() or c in (" ", ".", "_", "-")]
    )
    return safe_name.strip()[:60] or "video_output"


def validate_video_file(file_path: str) -> float:
    cap = cv2.VideoCapture(file_path)
    if not cap.isOpened():
        raise HTTPException(400, "Invalid or unreadable video file.")

    fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
    frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0
    cap.release()

    duration = frames / fps if fps > 0 else 0
    if duration > MAX_TOTAL_VIDEO_DURATION:
        raise HTTPException(
            400, f"Video is too long ({duration / 60:.1f} min)."
        )
    return duration


def resize_keep_aspect(frame: np.ndarray, max_side: int) -> np.ndarray:
    """Resize a frame so its longest side is max_side, without distortion."""
    height, width = frame.shape[:2]
    if height <= 0 or width <= 0:
        return frame
    scale = float(max_side) / float(max(height, width))
    new_width = max(1, int(round(width * scale)))
    new_height = max(1, int(round(height * scale)))
    interpolation = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
    return cv2.resize(frame, (new_width, new_height), interpolation=interpolation)


def sample_keyframes_for_scene(
    cap: cv2.VideoCapture,
    scene: Dict[str, float],
    base_res: int,
    max_frames: int,
) -> List[Dict[str, Any]]:
    start = scene["start"]
    end = scene["end"]
    duration = max(0.001, end - start)

    n = max(1, min(max_frames, 5))

    if n == 1:
        times = [start + 0.5 * duration]
    else:
        times = [start + (k / (n + 1)) * duration for k in range(1, n + 1)]

    frames = []
    if scene.get("audio_only"):
        return frames
    for slot, t in enumerate(times):
        item = cap.read_at(t)
        if item is None and slot == 0 and "first_display_pts" in scene:
            first = scene["first_display_pts"]
            index = cap.presentation_index or cap.exact_index
            index_path = cap.source_path if cap.presentation_index is not None else cap.path
            # Only a positive first-display witness from the paired source
            # scan can distinguish a leading non-image interval from failure.
            if (index is not None and (cap.presentation_index is not None or cap.timeline.get("single_video") is True)
                    and (cap.decoder_anchor is not None or cap.decoder_first_pts == 0.0)
                    and cap.cap.getBackendName() == "FFMPEG"
                    and cap.previous is None and cap.ordinal == 0
                    and cap.lookahead is not None and t < first == cap.lookahead[0]
                    and index.identity(index_path, 0, first - cap.offset) is not None):
                if first >= end:
                    # An audio-only scene precedes every actual video frame.
                    return []
                missing = next((i for i, target in enumerate(times) if target >= first), len(times))
                upper = times[missing] if missing < len(times) else end
                # Correct only nonexistent candidates before selection; keep
                # every nominal target that was already in the display range.
                times[:missing] = [first + (i + 1) / (missing + 1) * (upper - first)
                                   for i in range(missing)]
                t = times[0]
                item = cap.read_at(t)
        if item is None:
            raise ValueError("No decoded frame at requested scene time")
        actual_time, frame = item
        exact = cap.source_frame(item) if hasattr(cap, "source_frame") else {}
        original_pil_img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        if max(frame.shape[:2]) == base_res:
            pil_img = original_pil_img.copy()
        else:
            frame = resize_keep_aspect(frame, base_res)
            pil_img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        frames.append({"time": round(actual_time, 6), "requested_time": round(t, 6),
                       **exact, "frame_pts": actual_time, "frame_target": t, "image": pil_img, "original_image": original_pil_img})

    return frames




# VCE_RECOGNITION_LANGUAGES_V1
_VCE_RECOGNITION_LANGUAGE_CATALOG = {
    "ru": {"name": "Русский", "vision": "ru-RU"},
    "en": {"name": "English", "vision": "en-US"},
    "pt": {"name": "Português", "vision": "pt-BR"},
    "es": {"name": "Español", "vision": "es-ES"},
    "fr": {"name": "Français", "vision": "fr-FR"},
    "de": {"name": "Deutsch", "vision": "de-DE"},
    "it": {"name": "Italiano", "vision": "it-IT"},
    "nl": {"name": "Nederlands", "vision": "nl-NL"},
    "pl": {"name": "Polski", "vision": "pl-PL"},
    "tr": {"name": "Türkçe", "vision": "tr-TR"},
    "uk": {"name": "Українська", "vision": "uk-UA"},
    "zh": {"name": "中文（简体）", "vision": "zh-Hans"},
    "ja": {"name": "日本語", "vision": "ja-JP"},
    "ko": {"name": "한국어", "vision": "ko-KR"},
    "ar": {"name": "العربية", "vision": "ar-SA"},
}
_VCE_DEFAULT_RECOGNITION_LANGUAGES = ["ru", "en"]


def _vce_normalize_recognition_languages(value):
    """Normalize a user selection and reject unknown language identifiers."""
    if isinstance(value, str):
        raw = value.strip()
        if raw.startswith("["):
            try:
                value = json.loads(raw)
            except Exception as exc:
                raise ValueError("recognition_languages должен быть JSON-массивом") from exc
        else:
            value = [part.strip() for part in raw.split(",") if part.strip()]
    if not isinstance(value, (list, tuple)):
        raise ValueError("recognition_languages должен быть списком языковых кодов")
    result = []
    for item in value:
        code = str(item or "").strip().lower()
        if code not in _VCE_RECOGNITION_LANGUAGE_CATALOG:
            raise ValueError("Неподдерживаемый язык распознавания: " + code)
        if code not in result:
            result.append(code)
    if not result:
        raise ValueError("Выберите хотя бы один язык распознавания")
    return result


def _vce_legacy_apple_languages(value):
    """Migrate legacy Vision locale preferences to the shared language codes."""
    locale_to_code = {
        data["vision"].lower(): code
        for code, data in _VCE_RECOGNITION_LANGUAGE_CATALOG.items()
    }
    result = []
    for locale in value if isinstance(value, list) else []:
        code = locale_to_code.get(str(locale).strip().lower())
        if code and code not in result:
            result.append(code)
    return result or list(_VCE_DEFAULT_RECOGNITION_LANGUAGES)


def _vce_whisper_supported_languages():
    """Return language codes implemented by the installed Whisper tokenizer."""
    try:
        from whisper.tokenizer import LANGUAGES
        return set(LANGUAGES.keys())
    except Exception:
        try:
            from mlx_whisper.tokenizer import LANGUAGES
            return set(LANGUAGES.keys())
        except Exception:
            return set()


def _vce_vision_supported_languages():
    """Ask the installed macOS Vision framework for real OCR locale support."""
    try:
        import Vision
        request = Vision.VNRecognizeTextRequest.alloc().init()
        response = request.supportedRecognitionLanguagesAndReturnError_(None)
        values = response[0] if isinstance(response, tuple) else response
        return {str(item) for item in (values or [])}
    except Exception as exc:
        print("[VCE languages] Vision availability query failed: " + str(exc)[:240])
        return set()


def _vce_recognition_language_status():
    """Return per-engine availability; selection remains independent of missing backends."""
    whisper_languages = _vce_whisper_supported_languages()
    vision_languages = _vce_vision_supported_languages()
    rows = []
    for code, item in _VCE_RECOGNITION_LANGUAGE_CATALOG.items():
        rows.append({
            "code": code,
            "name": item["name"],
            "whisper": code in whisper_languages,
            "vision": item["vision"] in vision_languages,
        })
    return rows


def _vce_effective_vision_locales(recognition_languages=None):
    requested = _vce_normalize_recognition_languages(
        setting("recognition_languages", _VCE_DEFAULT_RECOGNITION_LANGUAGES)
        if recognition_languages is None else recognition_languages
    )
    available = _vce_vision_supported_languages()
    return [
        _VCE_RECOGNITION_LANGUAGE_CATALOG[code]["vision"]
        for code in requested
        if _VCE_RECOGNITION_LANGUAGE_CATALOG[code]["vision"] in available
    ]


def _vce_language_policy_prompt(recognition_languages=None):
    requested = _vce_normalize_recognition_languages(
        setting("recognition_languages", _VCE_DEFAULT_RECOGNITION_LANGUAGES)
        if recognition_languages is None else recognition_languages
    )
    names = [
        _VCE_RECOGNITION_LANGUAGE_CATALOG[code]["name"]
        for code in requested
    ]
    primary = _VCE_RECOGNITION_LANGUAGE_CATALOG[requested[0]]["name"]
    return (
        "\n\nСТРОГАЯ ЯЗЫКОВАЯ ПОЛИТИКА VCE. Разрешённые языки экранного текста: "
        + ", ".join(names) + ". Язык аналитических описаний и итогового конспекта: " + primary + ". "
        "Используй только надписи на выбранных языках. Расшифровка Whisper служит контекстом, даже если язык речи отличается. "
        "Не угадывай нечитаемый текст, имена, числа, команды или термины. Если фрагмент нельзя уверенно прочитать "
        "на разрешённом языке, пропусти его или явно отметь как неразборчивый. Сохраняй точное написание "
        "только для фактически различимых источников; не переводи и не переписывай исходные OCR/ASR-данные."
    )


def apple_vision_ocr(image: Image.Image, recognition_languages=None) -> str:

    """Extract visible text using macOS Vision via ocrmac; preserve reading order."""
    try:
        from ocrmac import ocrmac
    except Exception as exc:
        raise RuntimeError(
            "Apple OCR is enabled, but ocrmac is unavailable. Activate the project venv "
            "and run: python -m pip install ocrmac"
        ) from exc

    try:
        language_preference = _vce_effective_vision_locales(recognition_languages)
        if not language_preference:
            print("[VCE OCR] Apple Vision пропущен: среди выбранных языков нет установленных в Vision.")
            return ""
        rows = ocrmac.OCR(
            image,
            recognition_level=str(setting("apple_ocr_recognition_level", "accurate")),
            language_preference=language_preference,
            confidence_threshold=float(setting("apple_ocr_confidence", 0.30)),
            detail=True,
        ).recognize()
    except Exception as exc:
        print("[VCE OCR] Apple Vision не выполнил распознавание в выбранных языках: " + str(exc)[:300])
        return ""

    lines = []
    seen = set()
    for row in rows or []:
        if isinstance(row, (tuple, list)) and row:
            text = str(row[0])
            confidence = float(row[1]) if len(row) > 1 else 1.0
        else:
            text = str(row)
            confidence = 1.0
        text = re.sub(r"\s+", " ", text).strip()
        if not text or confidence < float(setting("apple_ocr_confidence", 0.30)):
            continue
        if text not in seen:
            seen.add(text)
            lines.append(text)
    return "\n".join(lines)


# --- AUDIO FEATURES ---


def _inside_scene(midpoint: float, start: float, end: float) -> bool:
    # Assign a word/segment to one and only one scene, even at scene boundaries.
    return start <= midpoint < end or (midpoint == end and start == end)


def _join_timed_text(items: List[tuple]) -> str:
    """Join Whisper's leading-space word tokens without adding spaces before punctuation."""
    output = ""
    for _time, fragment, is_word in sorted(items, key=lambda item: item[0]):
        fragment = str(fragment or "")
        if not fragment:
            continue
        if not is_word:
            fragment = fragment.strip()
            if not fragment:
                continue
            if output and not output[-1].isspace() and fragment[0] not in ",.!?;:%)]}»”’":
                output += " "
        elif output and not fragment[0].isspace() and not output[-1].isspace() and fragment[0] not in ",.!?;:%)]}»”’":
            output += " "
        output += fragment
    return output.strip()


def _vce_asr_interval(item):
    import math
    try:
        raw_left, raw_right = item["start"], item["end"]
        if isinstance(raw_left, bool) or isinstance(raw_right, bool):
            return None
        left, right = float(raw_left), float(raw_right)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return (left, right) if math.isfinite(left) and math.isfinite(right) and right > left else None


def _vce_asr_alignment(segment):
    """Keep actual word intervals and unaligned tokens separate from the source text."""
    raw_words = segment.get("words")
    raw_words = raw_words if isinstance(raw_words, list) else []
    timed, missing, all_tokens = [], [], []
    for word in raw_words:
        if not isinstance(word, dict):
            continue
        text = str(word.get("word") or word.get("text") or "")
        if not text.strip():
            continue
        all_tokens.append(text)
        interval = _vce_asr_interval(word)
        if interval is not None:
            timed.append((*interval, text))
        else:
            missing.append(text)
    whole = str(segment.get("text") or "").strip()
    if not whole:
        whole = _join_timed_text([(i, word, True) for i, word in enumerate(all_tokens)])
    uncertain = segment.get("timing_uncertain") is True
    return (None if uncertain else _vce_asr_interval(segment)), timed, missing, uncertain or not raw_words or len(timed) != len(raw_words), whole


def _vce_asr_whole_in_scene(bounds, timed, start, end):
    """Trust coarse ownership only if the interval and every measured word agree."""
    return (bounds is not None and start <= bounds[0] < bounds[1] <= end
            and all(bounds[0] <= left < right <= bounds[1] for left, right, _ in timed))


def _vce_asr_overlaps_scene(bounds, timed, start, end):
    return ((bounds is not None and bounds[0] < end and bounds[1] > start)
            or any(left < end and right > start for left, right, _ in timed))


def _vce_asr_unassigned_timing(scenes, whisper_segments):
    """Preserve unaligned tokens once, outside scene transcript and summary evidence."""
    scene_ranges = [(float(scene["start"]), float(scene["end"])) for scene in scenes]
    unassigned = []
    for index, segment in enumerate(whisper_segments or []):
        bounds, timed, missing, incomplete, whole = _vce_asr_alignment(segment)
        if not incomplete or not whole or any(
            _vce_asr_whole_in_scene(bounds, timed, start, end) for start, end in scene_ranges
        ):
            continue
        # With some valid timings, report only known missing tokens here. The full
        # original is already available by index in ASR accepted_segments.
        uncertain=segment.get("timing_uncertain") is True
        untimed_text = (whole if uncertain else
                        (_join_timed_text([(i, word, True) for i, word in enumerate(missing)])
                         if timed else whole))
        diagnostic_bounds=_vce_asr_interval(segment) if uncertain else bounds
        unassigned.append({
            "accepted_segment_index": index,
            "segment_bounds": list(diagnostic_bounds) if diagnostic_bounds is not None else None,
            "untimed_text": untimed_text,
            "affected_scene_indices": [i for i, (start, end) in enumerate(scene_ranges)
                                       if _vce_asr_overlaps_scene(diagnostic_bounds, timed, start, end)],
        })
    return unassigned


def transcript_for_scene(
    scene: Dict[str, float],
    whisper_segments: List[Dict[str, Any]],
) -> str:
    """Assign actual words by their midpoints; use the full text only in a proven scene."""
    start = float(scene["start"])
    end = float(scene["end"])
    if end <= start:
        return ""
    parts: List[tuple] = []
    for segment in whisper_segments or []:
        bounds, timed, _missing, incomplete, whole = _vce_asr_alignment(segment)
        if incomplete and whole and _vce_asr_whole_in_scene(bounds, timed, start, end):
            parts.append(((bounds[0] + bounds[1]) / 2.0, whole, False))
            continue
        for left, right, text in timed:
            midpoint = (left + right) / 2.0
            if _inside_scene(midpoint, start, end):
                parts.append((midpoint, text, True))
    return _join_timed_text(parts)


def _union_duration(intervals: List[tuple]) -> float:
    """Duration of the union of time intervals; overlapping words are not double-counted."""
    if not intervals:
        return 0.0
    intervals = sorted((float(a), float(b)) for a, b in intervals if b > a)
    if not intervals:
        return 0.0
    total = 0.0
    current_start, current_end = intervals[0]
    for interval_start, interval_end in intervals[1:]:
        if interval_start <= current_end:
            current_end = max(current_end, interval_end)
        else:
            total += current_end - current_start
            current_start, current_end = interval_start, interval_end
    total += current_end - current_start
    return max(0.0, total)
_VCE_QUARANTINED_PREFETCH = None


def _vce_prefetch_available():
    worker = _VCE_QUARANTINED_PREFETCH
    return worker is None or not worker.is_alive()


async def _vce_wait_for_prefetch(result_queue, cancel_event, stop, timeout=30.0):
    """Stay cancellable if the decoder does not publish to the queue."""
    import queue
    deadline = time.monotonic() + timeout
    while True:
        if cancel_event.is_set():
            stop.set()
            raise HTTPException(409, "Распознавание остановлено пользователем")
        try:
            return result_queue.get_nowait()
        except queue.Empty:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stop.set()
                raise HTTPException(504, detail={"reason": "frame_prefetch_deadline"})
            await asyncio.sleep(min(remaining, 0.05))


def _vce_defer_prefetch_cleanup(worker, url_directory, owned_source):
    """Keep source ownership with a stalled native decoder, not the completed request."""
    import threading
    global _VCE_QUARANTINED_PREFETCH
    _VCE_QUARANTINED_PREFETCH = worker

    def drain():
        worker.join()
        try:
            if url_directory is not None:
                url_directory.cleanup()
            for source in (owned_source if isinstance(owned_source, tuple) else (owned_source,)):
                if source:
                    Path(source).unlink(missing_ok=True)
        except OSError as exc:
            print(f"[VCE prefetch cleanup] Deferred removal failed: {exc!r}", flush=True)

    threading.Thread(target=drain, name="VCE-PrefetchDeferredCleanup", daemon=True).start()


def _vce_start_bounded_keyframe_prefetch(
    video_path: str,
    scenes: List[Dict[str, Any]],
    base_res: int,
    max_frames: int,
    queue_size: int = 1,
    max_frames_by_scene=None,
    source_presentation=None, decoder_anchor=None, presentation_witness=None, exact_index=None,
):
    """Prepare upcoming scene keyframes in a bounded queue on a single CPU worker."""
    import queue
    import threading

    result_queue = queue.Queue(maxsize=max(1, min(int(queue_size), 1)))
    stop_event = threading.Event()
    stats = {"worker_seconds": 0.0, "wait_seconds": 0.0, "fallback_count": 0}

    def put_item(item):
        while not stop_event.is_set():
            try:
                result_queue.put(item, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def producer():
        capture = None
        try:
            capture = TimestampVideoReader(video_path, exact_index, source_presentation=source_presentation, decoder_anchor=decoder_anchor, presentation_witness=presentation_witness)
            for scene_index, scene in enumerate(scenes):
                if stop_event.is_set():
                    break
                scene_started = time.perf_counter()
                try:
                    if capture is None or not capture.isOpened():
                        raise RuntimeError("Prefetch VideoCapture could not open the temporary video")
                    scene_max_frames = max_frames
                    if max_frames_by_scene is not None and scene_index < len(max_frames_by_scene):
                        scene_max_frames = max(1, min(5, int(max_frames_by_scene[scene_index])))
                    keyframes = sample_keyframes_for_scene(
                        capture,
                        scene,
                        base_res=base_res,
                        max_frames=scene_max_frames,
                    )
                    item = (scene_index, keyframes or [], None)
                except Exception as exc:
                    item = (scene_index, [], str(exc)[:300])
                finally:
                    stats["worker_seconds"] += time.perf_counter() - scene_started
                if not put_item(item):
                    break
        except Exception as exc:
            # Keep the main analysis alive; missing entries are recomputed synchronously.
            print("⚠️ [Frame prefetch] Worker error: " + str(exc)[:300])
        finally:
            if capture is not None:
                try:
                    capture.release()
                except Exception:
                    # Capture may already have been closed during cancellation.
                    pass
            if not stop_event.is_set():
                put_item((None, None, None))

    worker = threading.Thread(
        target=producer,
        name="VCE-KeyframePrefetch",
        daemon=True,
    )
    global _VCE_QUARANTINED_PREFETCH
    worker.start()
    _VCE_QUARANTINED_PREFETCH = worker
    return result_queue, stop_event, worker, stats


def compute_audio_features_for_scene(
    scene: Dict[str, float],
    whisper_segments: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Use word intervals or explicitly estimated whole segments, never guessed ownership."""
    start = float(scene["start"])
    end = float(scene["end"])
    duration = max(0.001, end - start)
    observed: List[tuple] = []
    estimated: List[tuple] = []
    word_count = 0
    partial = False

    for segment in whisper_segments or []:
        bounds, timed, _missing, incomplete, whole = _vce_asr_alignment(segment)
        whole_in_scene = incomplete and whole and _vce_asr_whole_in_scene(bounds, timed, start, end)
        source_partial = bool(segment.get("_vce_source_partial"))
        diagnostic_bounds=_vce_asr_interval(segment) if segment.get("timing_uncertain") else bounds
        if source_partial and _vce_asr_overlaps_scene(diagnostic_bounds, timed, start, end):
            partial = True
        if whole_in_scene and not source_partial:
            estimated.append(bounds)
            word_count += len(whole.split())
        elif incomplete and whole and _vce_asr_overlaps_scene(bounds, timed, start, end):
            partial = True

        for left, right, text in timed:
            if end > start and _inside_scene((left + right) / 2.0, start, end):
                clipped = (max(start, left), min(end, right))
                if source_partial:
                    observed.extend((max(clipped[0], a), min(clipped[1], b))
                                    for a,b in segment.get("_vce_source_support", ())
                                    if max(clipped[0],a)<min(clipped[1],b))
                else:
                    observed.append(clipped)
                if not whole_in_scene and re.search(r"\w", text, flags=re.UNICODE):
                    word_count += 1

    # Unassigned speech is not silence. Report only a lower bound from measured
    # word intervals, without mixing in an estimated span from another segment.
    intervals = observed if partial else observed + estimated
    speech_duration = min(duration, _union_duration(intervals))
    speech_ratio = min(1.0, speech_duration / duration)
    speaking_rate_wpm = (word_count / speech_duration * 60.0) if speech_duration > 0 else 0.0
    features = {
        "speech_duration": round(speech_duration, 3),
        "speaking_rate_wpm": None if partial else round(speaking_rate_wpm, 2),
        "speech_ratio": round(speech_ratio, 3),
        "silence_ratio": None if partial else round(max(0.0, 1.0 - speech_ratio), 3),
    }
    if partial:
        features["timing_basis"] = "word_timing_lower_bound"
    elif estimated:
        features["timing_basis"] = "segment_estimate"
    return features


# --- JSON RECOVERY AND CLEANUP ---

def safe_json_parse(text: str) -> Dict[str, Any]:
    text = (text or "").strip()
    if not text:
        return {}

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Malformed JSON is expected here; the tolerant parser tries recovery below.
        pass

    start = text.find("{")
    if start == -1:
        return {}

    candidate = text[start:].strip()

    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # The extracted candidate may still be truncated; continue with bounded repairs.
        pass

    for _ in range(3):
        open_curly = candidate.count("{")
        close_curly = candidate.count("}")
        if close_curly < open_curly:
            candidate += "}" * (open_curly - close_curly)

        open_brack = candidate.count("[")
        close_brack = candidate.count("]")
        if close_brack < open_brack:
            candidate += "]" * (open_brack - close_brack)

        last_brace = max(candidate.rfind("}"), candidate.rfind("]"))
        if last_brace != -1:
            candidate = candidate[: last_brace + 1].strip()

        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            # Try the next candidate when this fragment is not valid JSON.
            continue

    return {}


def _extract_field_loose(raw: str, field: str) -> str:
    """
    Extract a field value from JSON (for example, `summary` or `description`)
    inside possibly truncated text or a fenced JSON block.
    """
    if not raw:
        return ""

    text = raw.strip()
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)

    m = re.search(r'"%s"\s*:\s*(.*)' % re.escape(field), text, flags=re.DOTALL)
    if not m:
        return ""

    value = m.group(1)
    value = re.sub(r'^[\s`"{]+', "", value)

    for sep in ["```", "\n\n", "\n}", "}\n", "\n]", "]"]:
        pos = value.find(sep)
        if pos != -1:
            value = value[:pos]
            break

    value = value.rstrip("`}\n\r\t ")
    return value.strip()


def clean_raw_visual_text(raw: str) -> str:
    if not raw:
        return ""
    desc = _extract_field_loose(raw, "description")
    if desc:
        return desc
    text = raw.strip().lstrip("{").rstrip("}")
    return text.strip()


def _vce_fallback_summary_excerpt(context_log: str) -> str:
    """Return a bounded evidence excerpt without presenting it as a complete summary."""
    budget = 2000
    if len(context_log) <= budget:
        return context_log
    header = "[Неполный фрагмент исходных сцен: сводка без VLM не формировалась.]\n"
    gap = "\n[Средняя часть опущена; полный исходный контекст в данных анализа.]\n"
    remain = budget - len(header) - len(gap)
    front = remain // 2
    back = remain - front
    first = context_log[:front]
    last = context_log[-back:]
    # Retain whole boundary scenes where doing so retains useful material.
    end = first.rfind("\n")
    begin = last.find("\n")
    if end >= front // 2:
        first = first[:end]
    if 0 <= begin < back // 2:
        last = last[begin + 1:]
    return header + first + gap + last


def clean_raw_summary_text(raw: str) -> str:
    if not raw:
        return ""
    s = _extract_field_loose(raw, "summary")
    if s:
        return s
    s = _extract_field_loose(raw, "description")
    if s:
        return s
    text = raw.strip().lstrip("{").rstrip("}")
    return text.strip()
TEXT_LLM_NAME_RECONCILIATION_PROMPT_DEFAULT = r'''
### Согласование названий и собственных имён между источниками

При подготовке итогового отчёта сопоставляй распознанную речь (ASR), визуальное описание и текст на экране (OCR).

1. Не считай фонетическую запись ASR правильным написанием имени. Распознавание речи может искажать названия программ, брендов, продуктов,
аббревиатуры и имена собственные.
2. Используй читаемую надпись на экране для уточнения написания, если она явно относится к сущности, о которой говорит диктор в том же или
соседнем связанном эпизоде. Учитывай смысл фразы и последовательность событий, а не только сходство звучания.
3. Если связь между произнесённым названием и видимой надписью достаточно убедительна, используй написание с экрана в нормализованных полях
итогового отчёта: entities, topics, key_points, описаниях сцен и сводках. Не дублируй одну сущность под фонетическим вариантом ASR и написанием с
экрана.
4. Не изменяй исходные данные. Поля audio_transcript, ocr_text, visual_description и временные метки должны оставаться исходными. Нормализация
относится только к производным аналитическим полям.
5. Не считай любое слово на экране подтверждением услышанного названия. Надпись должна относиться к тому же продукту или объекту по контексту.
Если связь неоднозначна, противоречива или OCR ненадёжен, сохрани неопределённость и укажи, какие источники дают разные варианты.
6. Не придумывай официальное написание на основании одного только звучания или общих знаний. Приоритет доказательств: чёткая относящаяся к
объекту надпись на экране, контекст речи и видео, затем внешние сведения — если они доступны и разрешены. Не делай категоричного вывода, когда
доказательств недостаточно.
7. В итоговом отчёте различай три уровня: непосредственно наблюдаемое написание, вероятную идентификацию сущности и неподтверждённую гипотезу. Не
выдавай вероятную идентификацию за факт.'''.strip()

TEXT_LLM_DEFAULT_MODEL = "mlx-community/Qwen3.5-9B-MLX-4bit"
TEXT_LLM_DEFAULT_MAX_TOKENS = 8192


VCE_TEXT_LLM_GENERATION_DIAGNOSTICS: contextvars.ContextVar = contextvars.ContextVar(
    "vce_text_llm_generation_diagnostics", default=None
)


def _vce_llama_json_completion(instance, prompt: str, max_tokens: int, temperature: float, stream: bool):
    """Separate output-format policy from the analysis payload.

    No native JSON grammar and no reasoning_* kwargs are sent. Thinking control
    is not handled here; generated output is validated by the application.
    """
    diagnostics = _vce_request_diagnostics(VCE_TEXT_LLM_GENERATION_DIAGNOSTICS)
    diagnostics.clear()
    diagnostics.update({
        "requested_max_tokens": int(max_tokens),
        "streaming": bool(stream),
        "roles": ["system", "user"],
    })
    system = (
        "Ты — генератор итогового аналитического JSON для VideoContext Engine. "
        "Верни ровно один полный JSON-объект. "
        "Первым символом ответа должен быть {, последним — }. "
        "Не пересказывай задание и не объясняй ход работы. "
        "Не выводи рассуждения, черновики, заголовки или Markdown. "
        "Используй только сведения из сообщения пользователя. "
        "Соблюдай структуру, ключи, типы полей и ограничения, "
        "указанные в задании пользователя. "
        "Не выдумывай сведения и не заполняй поля неподтверждёнными фактами. "
        "Executive_summary должен быть непустым и содержать только "
        "подтверждённое данными содержание."
    )
    response = instance.create_chat_completion(
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        max_tokens=max_tokens,
        temperature=temperature,
        stream=stream,
    )

    if not stream:
        try:
            choice = (response.get("choices") or [{}])[0]
            diagnostics.update({
                "finish_reason": choice.get("finish_reason"),
                "usage": response.get("usage"),
                "message_keys": sorted((choice.get("message") or {}).keys()),
            })
        except Exception:
            diagnostics.setdefault("metadata_capture_error", "non_stream_metadata_unavailable")
        return response

    def _capture_stream_metadata():
        chunk_count = 0
        text_chars = 0
        finish_reason = None
        usage = None
        for chunk in response:
            chunk_count += 1
            try:
                choices = chunk.get("choices") or []
                if choices:
                    choice = choices[0] or {}
                    if choice.get("finish_reason") is not None:
                        finish_reason = choice.get("finish_reason")
                    delta = choice.get("delta") or {}
                    piece = delta.get("content")
                    if piece:
                        text_chars += len(str(piece))
                if chunk.get("usage") is not None:
                    usage = chunk.get("usage")
            except Exception:
                # Usage metadata is optional; preserve the generated chunk if it is malformed.
                pass
            yield chunk
        diagnostics.update({
            "finish_reason": finish_reason,
            "usage": usage,
            "stream_chunk_count": chunk_count,
            "stream_text_characters": text_chars,
        })

    return _capture_stream_metadata()


def _text_llm_clip(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[:max(0, limit - 14)].rstrip() + " …[обрезано]"




def _text_llm_extract_json_object(raw: str) -> Dict[str, Any]:
    """Find the first complete analysis object, ignoring prose and closed reasoning blocks."""
    text = str(raw or "").strip()
    while True:
        opening = re.search(r"<think\b[^>]*>", text, flags=re.IGNORECASE)
        if opening is None:
            break
        closing = re.search(r"</think\s*>", text[opening.end():], flags=re.IGNORECASE)
        if closing is None:
            # An unterminated reasoning block is not JSON evidence. Do not parse braces
            # that may merely be examples or scratch text inside that block.
            text = text[:opening.start()].strip()
            break
        close_end = opening.end() + closing.end()
        text = (text[:opening.start()] + text[close_end:]).strip()
    text = re.sub(r"^\s*\x60{3}(?:json)?\s*|\s*\x60{3}\s*$", "", text, flags=re.IGNORECASE).strip()

    decoder = json.JSONDecoder()
    for start, character in enumerate(text):
        if character != "{":
            continue
        try:
            payload, _end = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        summary = payload.get("executive_summary")
        if isinstance(summary, str) and summary.strip():
            return payload
    raise ValueError("Не найден полный JSON-объект с непустым executive_summary.")


def _text_llm_find_json_candidate_offset(raw: str) -> int:
    """Find a schema-shaped root object, ignoring prose braces and nested examples."""
    text = str(raw or "")
    root_keys = (
        '"executive_summary"', '"topics"', '"key_points"',
        '"entities"', '"scene_enrichment"', '"uncertainties"',
    )
    depth = 0
    in_string = False
    escaped = False
    in_think = False
    index = 0
    while index < len(text):
        character = text[index]
        if not in_string and text[index:index + 6].lower() == "<think":
            tag_end = text.find(">", index + 6)
            if tag_end < 0:
                break
            in_think = True
            index = tag_end + 1
            continue
        if not in_string and text[index:index + 7].lower() == "</think":
            tag_end = text.find(">", index + 7)
            if tag_end < 0:
                break
            in_think = False
            index = tag_end + 1
            continue
        if in_think:
            index += 1
            continue
        if in_string:
            if escaped:
                escaped = False
            elif ord(character) == 92:
                escaped = True
            elif character == '"':
                in_string = False
            index += 1
            continue
        if character == '"':
            in_string = True
        elif character == "{":
            if depth == 0:
                first_key = text[index + 1:].lstrip()
                if any(first_key.startswith(key) for key in root_keys):
                    return index
            depth += 1
        elif character == "}" and depth > 0:
            depth -= 1
        index += 1
    return -1


def _text_llm_parse_json(raw: str) -> Dict[str, Any]:
    payload = _text_llm_extract_json_object(raw)
    summary = payload.get("executive_summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("В JSON текстовой LLM отсутствует executive_summary.")

    payload["executive_summary"] = summary.strip()[:16000]
    payload["topics"] = _text_llm_normalize_list(payload.get("topics"), max(1, int(setting("text_llm_max_topics", 15))))
    payload["uncertainties"] = _text_llm_normalize_list(payload.get("uncertainties"), 30)

    clean_points = []
    for item in payload.get("key_points", []) if isinstance(payload.get("key_points"), list) else []:
        if not isinstance(item, dict):
            continue
        text_value = item.get("text")
        if not isinstance(text_value, str) or not text_value.strip():
            continue
        try:
            scene_id = int(item.get("scene_id"))
        except (TypeError, ValueError):
            scene_id = None
        clean_points.append({
            "scene_id": scene_id,
            "time": _text_llm_clip(item.get("time", ""), 32),
            "text": text_value.strip()[:700],
            "evidence": _text_llm_normalize_list(item.get("evidence"), 6),
        })
    payload["key_points"] = clean_points

    clean_entities = []
    for item in payload.get("entities", []) if isinstance(payload.get("entities"), list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
            continue
        ids = []
        if isinstance(item.get("scene_ids"), list):
            for scene_id in item["scene_ids"][:20]:
                try:
                    ids.append(int(scene_id))
                except (TypeError, ValueError):
                    # Ignore malformed optional entity links while preserving other valid IDs.
                    pass
        clean_entities.append({
            "name": item["name"].strip()[:200],
            "type": _text_llm_clip(item.get("type", "other"), 80),
            "scene_ids": ids,
        })
        if len(clean_entities) >= 60:
            break
    payload["entities"] = clean_entities

    clean_enrichment = []
    for item in payload.get("scene_enrichment", []) if isinstance(payload.get("scene_enrichment"), list) else []:
        if not isinstance(item, dict):
            continue
        try:
            scene_id = int(item.get("scene_id"))
        except (TypeError, ValueError):
            continue
        clean_enrichment.append({
            "scene_id": scene_id,
            "topic": _text_llm_clip(item.get("topic", ""), 240),
            "improved_description": _text_llm_clip(item.get("improved_description", ""), 1800),
            "key_points": _text_llm_normalize_list(item.get("key_points"), 10),
        })
    payload["scene_enrichment"] = clean_enrichment
    return payload
















def _vce_text_llm_coverage_note(total_scenes, sent_scenes, context_chars, char_limit, clipped):
    """Describe limitations in inputs, not missing facts that we cannot observe."""
    limits = []
    if sent_scenes < total_scenes:
        limits.append(f"передано {sent_scenes} сцен из {total_scenes}")
    if clipped:
        limits.append("часть текста источников сокращена")
    if char_limit > 0 and context_chars > char_limit:
        limits.append(f"подготовленный контекст {context_chars} символов превышает цель {char_limit}")
    if not limits:
        return "Все сцены включены в контекст."
    return "Анализ ограничен входным контекстом: " + "; ".join(limits) + ". Непереданные сведения не оценены."


def _vce_text_llm_coverage_uncertainties(uncertainties, note):
    """Reserve a slot for independently known limitations, even if the model fills the list."""
    if note == "Все сцены включены в контекст.":
        return uncertainties
    return [note] + [item for item in uncertainties if item != note][:29]


def run_text_llm_postprocess(
    model_path: str,
    source_name: str,
    video_duration: float,
    existing_summary: str,
    segments: List[Dict[str, Any]],
    max_tokens: int = TEXT_LLM_DEFAULT_MAX_TOKENS,
    progress_callback: Optional[Any] = None,
    recognition_languages=None,
) -> Dict[str, Any]:
    """Run text-only enrichment on exactly the selected MLX or llama.cpp backend."""
    import gc
    inference_backend = _vce_normalize_inference_backend()
    _vce_request_diagnostics(VCE_TEXT_LLM_GENERATION_DIAGNOSTICS).clear()
    if inference_backend == VCE_INFERENCE_BACKEND_LLAMA_CPP:
        _vce_require_llama_metal()
        from llama_cpp import Llama

        def load(path):
            model_file = _vce_hf_gguf_file(DEFAULT_TEXT_LLM_REPO_GGUF, path)
            instance = Llama(
                model_path=model_file,
                n_gpu_layers=-1,
                n_ctx=int(setting("llama_cpp_text_context", 32768)),
                verbose=True,
            )
            _vce_request_diagnostics(VCE_BACKEND_DIAGNOSTICS)["text_llm"] = {
                "backend": "llama.cpp",
                "accelerator": "Metal",
                "model": model_file,
                "gpu_layers_requested": -1,
                "gpu_offload_supported": True,
                "metal_offload_requested": True,
            }
            print("[VCE runtime] " + json.dumps(_vce_request_diagnostics(VCE_BACKEND_DIAGNOSTICS)["text_llm"], ensure_ascii=False, sort_keys=True), flush=True)
            return instance, object()

        def load_config(_path):
            return None

        def stream_generate(instance, _processor, prompt, max_tokens, temperature=0.1, **_kwargs):
            for chunk in _vce_llama_json_completion(instance, prompt, max_tokens, temperature, True):
                choices = chunk.get("choices") or []
                delta = (choices[0].get("delta") or {}) if choices else {}
                piece = delta.get("content")
                if piece:
                    yield str(piece)

        def generate(instance, _processor, prompt, max_tokens, temperature=0.1, **_kwargs):
            response = _vce_llama_json_completion(instance, prompt, max_tokens, temperature, False)
            choices = response.get("choices") or []
            return str((choices[0].get("message") or {}).get("content") or "") if choices else ""
    else:
        _vce_configure_mlx_metal("text_llm")
        _vce_prepare_mlx_vlm_runtime()
        from mlx_vlm import load, generate
        try:
            from mlx_vlm.generate import stream_generate
        except Exception:
            stream_generate = None
        from mlx_vlm.prompt_utils import apply_chat_template
        from mlx_vlm.utils import load_config

    model = processor = config = None
    try:
        if progress_callback:
            progress_callback("loading", 0, 0.0)
        print(f"🧠 [Text LLM] Загрузка {model_path} (текстовая постобработка)…")
        model, processor = load(model_path)
        config = load_config(model_path)
        if progress_callback:
            progress_callback("loaded", 0, 0.0)

        def make_context(text_limits: tuple[int, int, int]) -> Dict[str, Any]:
            audio_limit, ocr_limit, visual_limit = text_limits
            context_segments = []
            for seg in segments:
                tags = seg.get("visual_tags") if isinstance(seg.get("visual_tags"), dict) else {}
                compact_tags = {}
                for key, val in list(tags.items())[:12]:
                    compact_tags[str(key)[:80]] = _text_llm_clip(val, 120)
                context_segments.append({
                    "scene_id": int(seg.get("scene_id", 0) or 0),
                    "start": round(float(seg.get("start", 0) or 0), 2),
                    "end": round(float(seg.get("end", 0) or 0), 2),
                    "transcript": _text_llm_clip(seg.get("audio_transcript", ""), audio_limit),
                    "ocr_text": _text_llm_clip(seg.get("ocr_text", ""), ocr_limit),
                    "visual_description": _text_llm_clip(seg.get("visual_description", ""), visual_limit),
                    "visual_tags": compact_tags,
                })
            return {
                "source": _text_llm_clip(source_name, 500),
                "duration_seconds": round(float(video_duration or 0), 2),
                "existing_summary": _text_llm_clip(existing_summary, 4000),
                "scenes": context_segments,
            }

        limits = (600, 650, 650)
        context_max_chars = max(0, int(setting("text_llm_context_max_chars", 47000) or 0))
        context_max_scenes = max(0, int(setting("text_llm_context_max_scenes", 80) or 0))
        context = make_context(limits)
        context_json = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        for smaller in ((360, 400, 400), (220, 250, 250), (140, 160, 160)):
            if context_max_chars == 0 or len(context_json) <= context_max_chars:
                break
            context = make_context(smaller)
            context_json = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        total_context_scenes = len(context["scenes"])
        if context_max_scenes > 0 and len(context.get("scenes", [])) > context_max_scenes:
            all_scenes = context["scenes"]
            sample_count = min(context_max_scenes, len(all_scenes))
            indices = ([0] if sample_count == 1 else sorted({
                round(i * (len(all_scenes) - 1) / (sample_count - 1))
                for i in range(sample_count)
            }))
            context["scenes"] = [all_scenes[i] for i in indices]
            context_json = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        clipped_fields = any(
            str(scene.get(key, "")).endswith(" …[обрезано]")
            for scene in context["scenes"] for key in ("transcript", "ocr_text", "visual_description")
        )
        coverage_note = _vce_text_llm_coverage_note(
            total_context_scenes, len(context["scenes"]), len(context_json), context_max_chars, clipped_fields
        )

        summary_min_words = max(0, int(setting("text_llm_summary_min_words", 50)))
        summary_max_words = max(summary_min_words, int(setting("text_llm_summary_max_words", 90)))
        max_topics = max(1, int(setting("text_llm_max_topics", 15)))
        instruction = (
            "Ты — редактор и аналитик видеоконспектов. Верни только один валидный JSON-объект без Markdown и без текста вне JSON. "
            "Все аналитические формулировки пиши на языке " + _VCE_RECOGNITION_LANGUAGE_CATALOG[_vce_normalize_recognition_languages(setting("recognition_languages", _VCE_DEFAULT_RECOGNITION_LANGUAGES) if recognition_languages is None else recognition_languages)[0]]["name"] + "; разрешённые языки экранного текста: " + ", ".join(_VCE_RECOGNITION_LANGUAGE_CATALOG[code]["name"] for code in _vce_normalize_recognition_languages(setting("recognition_languages", _VCE_DEFAULT_RECOGNITION_LANGUAGES) if recognition_languages is None else recognition_languages)) + ". "
            "Учитывай расшифровку Whisper на языке источника; не реконструируй нечитаемые надписи. "
            "Сохраняй точное написание брендов, имён, стандартов, файлов, команд и технических терминов. "
            "Используй только переданные данные; не добавляй внешние сведения и не делай выводов, которые не подтверждаются исходными источниками. "
            "Не изменяй исходные аудиорасшифровки, OCR, визуальные описания и таймкоды. Они являются доказательным слоем. "
                            "OCR — основной источник точного написания видимых названий, нормативных обозначений, "
                            "атрибутов, дат и чисел, если текст читаем и однозначен. Не позволяй фонетическому "
                            "варианту ASR переопределить чёткую экранную подпись; сопоставляй источники по смыслу "
                            "и близости сцен. OCR тоже может ошибаться: при нечитабельной или противоречивой "
                            "надписи сохраняй неопределённость. "
            "Сопоставляй варианты названий только при наличии связанного по времени и смыслу подтверждения "
            "из речи, OCR или визуального контекста; исходные transcript/OCR не переписывай. "
                            f"Executive_summary: {summary_min_words}–{summary_max_words} слов, самостоятельный синтез цели, "
                            "последовательности этапов, конкретных параметров и фактического результата. "
                            "Не повторяй базовую сводку и не добавляй общие фразы. Разделяй то, что сказано "
                            "в аудио, и то, что показано на экране. "
            "Разделяй утверждения по источникам: не приписывай аудио визуальному ряду, OCR — речи, "
            "а наличие интерфейсного окна не считай доказательством результата операции без подтверждения. "
                            "Key_points: короткие подтверждённые аналитические тезисы, обычно до 30 слов каждый. "
                            "Охватывай всю запись, включая поздние самостоятельные факты. "
                            "Не копируй длинные OCR-строки или обрывки транскрипта. Не дублируй смысл между "
                            "соседними сценами: выделяй конкретное изменение, этап, атрибут, функцию или результат, "
                            "только если он подтверждён сценой. "
                            "Evidence — строгая привязка: speech указывай только если тезис подтверждается аудио; "
                            "ocr — только если подтверждается читаемым текстом; visual — если подтверждается "
                            "описанием изображения; tags — если следует из visual_tags. Не добавляй источник "
                            "только потому, что он существует. "
                            f"Topics — не более {max_topics} разных тем. Entities — только подтверждённые именованные "
                            "сущности с реальными scene_ids. Типы: person, organization, product, software, tool, "
                            "standard, regulation, document, concept, classification_system, other. Не включай "
                            "обычные подписи интерфейса как именованные сущности. "
                            "Scene_enrichment: для каждой сцены короткая тема, улучшенное описание в 1–2 предложениях "
                            "(ориентир до 45 слов) и 0–3 тезиса. Не вставляй в improved_description метки "
                            "«Визуально:», «Речь:», «Текст на экране:», дампы OCR, временные заголовки [Кадр ...] "
                            "или объединённые блоки исходных данных. Перескажи значимый экранный факт своими "
                            "словами; сохраняй точные числа/названия, если они важны. Сцены похожего интерфейса "
                            "должны различаться тем, что изменилось или какая функция показана. "
                            "Uncertainties: включай только реальные расхождения или явную проблему распознавания. "
                            "Не называй неопределённостью ситуацию, когда аудио и экран описывают разные, но "
                            "совместимые вещи. Если OCR явно содержит полное значение, не помечай его как "
                            "обрезанное. Если сомнений нет, верни []. Не делай выводов об архитектуре по "
                            "localhost/порту/названию базы. "
            "Не включай chain-of-thought, черновые рассуждения или служебные поля. Строго соблюдай структуру: "
            '{"executive_summary":"...","topics":["..."],"key_points":[{"scene_id":1,"time":"00:00:00","text":"...","evidence":["speech"]}],'
            '"entities":[{"name":"...","type":"standard","scene_ids":[1]}],"scene_enrichment":[{"scene_id":1,"topic":"...",'
            '"improved_description":"...","key_points":["..."]}],"uncertainties":["..."]}. '
            "Не используй scene_id, которых нет в контексте. Не утверждай, что проверка пройдена, если в источниках показано несоответствие. "
            + "\n\nПромпт согласования названий и собственных имён между ASR и OCR:\n"
            + str(setting("text_llm_name_reconciliation_prompt", TEXT_LLM_NAME_RECONCILIATION_PROMPT_DEFAULT)).strip()
             + "\n\n"
             + _vce_language_policy_prompt(recognition_languages)
             + coverage_note
            + "\n\nДанные анализа (JSON):\n"
            + context_json
        )
        if inference_backend == VCE_INFERENCE_BACKEND_LLAMA_CPP:
            # llama.cpp wraps this prompt as a user message in its chat completion call.
            formatted_prompt = instruction
        else:
            # For this constrained extraction task, avoid spending time on long reasoning output.
            try:
                formatted_prompt = apply_chat_template(processor, config, instruction, num_images=0, enable_thinking=True)
            except TypeError:
                formatted_prompt = apply_chat_template(processor, config, instruction, num_images=0)
        if progress_callback:
            progress_callback("generating", 0, 0.0)
        generation_limit = max(1024, int(max_tokens))
        raw = ""
        if stream_generate is not None:
            chunks = []
            started_stream = time.time()
            reported_tokens = 0
            try:
                for item in stream_generate(
                    model,
                    processor,
                    prompt=formatted_prompt,
                    max_tokens=generation_limit,
                    temperature=0.1,
                    enable_thinking=True,
                    thinking_budget=512,
                ):
                    piece = getattr(item, "text", None)
                    if piece is None and isinstance(item, str):
                        piece = item
                    if piece:
                        chunks.append(str(piece))
                    try:
                        current_tokens = int(getattr(item, "generation_tokens", 0) or 0)
                    except (TypeError, ValueError):
                        current_tokens = 0
                    # Some MLX-VLM versions expose token count; provide a monotonic fallback
                    # so progress remains live on versions that don't.
                    if current_tokens <= reported_tokens:
                        current_tokens = reported_tokens + 1
                    reported_tokens = current_tokens
                    elapsed_stream = max(0.001, time.time() - started_stream)
                    rate = reported_tokens / elapsed_stream
                    if progress_callback:
                        progress_callback("generating", reported_tokens, rate)
                raw = "".join(chunks)
            except TypeError as stream_error:
                # Version compatibility: retry without optional thinking argument.
                if not any(_kw in str(stream_error) for _kw in ("enable_thinking", "thinking_budget")):
                    print(f"⚠️ [Text LLM] Потоковая генерация недоступна, переключаюсь на обычную: {stream_error}")
                else:
                    try:
                        chunks = []
                        for item in stream_generate(
                            model, processor, prompt=formatted_prompt,
                            max_tokens=generation_limit, temperature=0.1,
                        ):
                            piece = getattr(item, "text", None)
                            if piece is None and isinstance(item, str): piece = item
                            if piece: chunks.append(str(piece))
                            reported_tokens += 1
                            if progress_callback:
                                elapsed_stream = max(0.001, time.time() - started_stream)
                                progress_callback("generating", reported_tokens, reported_tokens / elapsed_stream)
                        raw = "".join(chunks)
                    except Exception as fallback_stream_error:
                        print(f"⚠️ [Text LLM] Потоковая генерация недоступна, переключаюсь на обычную: {fallback_stream_error}")
                        raw = ""
            except Exception as stream_error:
                print(f"⚠️ [Text LLM] Потоковая генерация недоступна, переключаюсь на обычную: {stream_error}")
                raw = ""
        if not raw.strip():
            try:
                raw = generate(
                    model,
                    processor,
                    prompt=formatted_prompt,
                    max_tokens=generation_limit,
                    temperature=0.1,
                    verbose=False,
                    enable_thinking=True,
                )
            except TypeError:
                raw = generate(
                    model, processor, prompt=formatted_prompt,
                    max_tokens=generation_limit, temperature=0.1, verbose=False,
                )
            if not isinstance(raw, str):
                raw = getattr(raw, "text", None) or str(raw)
        first_brace_offset = _text_llm_find_json_candidate_offset(raw)
        _vce_request_diagnostics(VCE_TEXT_LLM_GENERATION_DIAGNOSTICS).update({
            "raw_length": len(raw),
            "first_brace_offset": first_brace_offset,
            "first_literal_brace_offset": raw.find("{"),
            "raw_tail_excerpt": _text_llm_clip(raw[-1500:], 1500),
            "raw_head_excerpt": _text_llm_clip(raw, 2000),
        })
        try:
            parsed = _text_llm_parse_json(raw)
        except Exception as parse_error:
            if first_brace_offset < 0:
                failure = ValueError(
                    "Qwen3.5 не начал формировать JSON-объект; repair-pass пропущен."
                )
                failure.raw_excerpt = _text_llm_clip(raw, 2000)
                failure.repair_raw_excerpt = ""
                failure.raw_length = len(raw)
                failure.first_brace_offset = -1
                failure.raw_tail_excerpt = _text_llm_clip(raw[-1500:], 1500)
                failure.primary_parse_error = str(parse_error)[:500]
                failure.repair_parse_error = "repair skipped: no opening brace in primary generation"
                failure.repair_skipped = True
                failure.generation_diagnostics = dict(_vce_request_diagnostics(VCE_TEXT_LLM_GENERATION_DIAGNOSTICS))
                failure.generation_diagnostics["repair_skipped"] = True
                raise failure from parse_error

            # First attempt a deterministic syntax-only repair if the optional helper exists.
            repaired_payload = None
            try:
                from json_repair import repair_json
                repaired_payload = repair_json(raw[first_brace_offset:], return_objects=True)
                if not isinstance(repaired_payload, dict):
                    repaired_payload = None
            except Exception:
                repaired_payload = None
            if repaired_payload is not None:
                # Run the same validation/sanitization path on repaired content.
                repaired_text = json.dumps(repaired_payload, ensure_ascii=False)
                parsed = _text_llm_parse_json(repaired_text)
            else:
                print(f"⚠️ [Text LLM] JSON не прошёл синтаксическую проверку ({parse_error}); выполняю один repair-pass.")
                if progress_callback:
                    progress_callback("repairing", 0, 0.0)
                repair_instruction = (
                    "Исправь ТОЛЬКО синтаксис следующего JSON. Не добавляй новые факты, не меняй содержание тезисов, "
                    "не объясняй ход решения. Верни один полный валидный JSON-объект, без Markdown. "
                    "Сохрани ключи executive_summary, topics, key_points, entities, scene_enrichment, uncertainties.\n\n"
                    "Невалидный JSON для исправления:\n" + raw[first_brace_offset:][:18000]
                )
                if inference_backend == VCE_INFERENCE_BACKEND_LLAMA_CPP:
                    repair_prompt = repair_instruction
                else:
                    try:
                        repair_prompt = apply_chat_template(processor, config, repair_instruction, num_images=0, enable_thinking=False)
                    except TypeError:
                        repair_prompt = apply_chat_template(processor, config, repair_instruction, num_images=0)
                try:
                    repaired_raw = generate(
                        model, processor, prompt=repair_prompt, max_tokens=generation_limit, temperature=0.0, verbose=False, enable_thinking=False
                    )
                except TypeError:
                    repaired_raw = generate(model, processor, prompt=repair_prompt, max_tokens=generation_limit, temperature=0.0, verbose=False)
                if not isinstance(repaired_raw, str):
                    repaired_raw = getattr(repaired_raw, "text", None) or str(repaired_raw)
                try:
                    parsed = _text_llm_parse_json(repaired_raw)
                except Exception as second_error:
                    failure = ValueError(
                        f"Qwen3.5 вернул некорректный JSON даже после одной попытки исправления: {second_error}"
                    )
                    failure.raw_excerpt = _text_llm_clip(raw, 2000)
                    failure.repair_raw_excerpt = _text_llm_clip(repaired_raw, 2000)
                    failure.raw_length = len(raw)
                    failure.first_brace_offset = first_brace_offset
                    failure.raw_tail_excerpt = _text_llm_clip(raw[-1500:], 1500)
                    failure.primary_parse_error = str(parse_error)[:500]
                    failure.repair_parse_error = str(second_error)[:500]
                    failure.repair_skipped = False
                    failure.generation_diagnostics = dict(_vce_request_diagnostics(VCE_TEXT_LLM_GENERATION_DIAGNOSTICS))
                    failure.generation_diagnostics["repair_skipped"] = False
                    print(
                        "[VCE Text LLM raw diagnostic] " + json.dumps({
                            "primary_excerpt": failure.raw_excerpt,
                            "primary_tail_excerpt": failure.raw_tail_excerpt,
                            "raw_length": failure.raw_length,
                            "first_brace_offset": failure.first_brace_offset,
                            "generation_diagnostics": failure.generation_diagnostics,
                            "repair_excerpt": failure.repair_raw_excerpt,
                            "primary_parse_error": failure.primary_parse_error,
                            "repair_parse_error": failure.repair_parse_error,
                        }, ensure_ascii=False),
                        flush=True,
                    )
                    raise failure from second_error
        parsed = postprocess_text_llm_payload(parsed, segments, existing_summary)
        if coverage_note != "Все сцены включены в контекст.":
            parsed["uncertainties"] = _vce_text_llm_coverage_uncertainties(parsed.get("uncertainties", []), coverage_note)
        return parsed
    finally:
        model = None
        processor = None
        config = None
        gc.collect()
        if inference_backend == VCE_INFERENCE_BACKEND_MLX:
            try:
                mx = _vce_loaded_backend_module("mlx.core")
                if mx is not None:
                    mx.clear_cache()
            except Exception:
                # Cache clearing is optional on non-MLX hosts and must not mask cleanup.
                pass


def format_text_llm_report(payload: Dict[str, Any], *, backend: str = "", model: str = "") -> str:
    title = "СМЫСЛОВОЙ АНАЛИЗ И СТРУКТУРИРОВАНИЕ"
    backend_label = {
        VCE_INFERENCE_BACKEND_LLAMA_CPP: "llama.cpp",
        VCE_INFERENCE_BACKEND_MLX: "MLX",
    }.get(backend)
    model_label = " ".join(str(model or "").split()).replace(chr(92), "/").rstrip("/").rsplit("/", 1)[-1]
    labels = [value for value in (backend_label, model_label) if value]
    if labels:
        title += " (" + " · ".join(labels) + ")"
    lines = ["", "=" * 56, title, "=" * 56]
    if payload.get("executive_summary"):
        lines.extend(["", "КРАТКОЕ РЕЗЮМЕ", payload["executive_summary"]])
    if payload.get("topics"):
        lines.extend(["", "ОСНОВНЫЕ ТЕМЫ"])
        lines.extend(f"- {item}" for item in payload["topics"])
    if payload.get("key_points"):
        lines.extend(["", "КЛЮЧЕВЫЕ ТЕЗИСЫ"])
        for item in payload["key_points"]:
            if isinstance(item, dict):
                prefix = f"[{item.get('time')}] " if item.get("time") else ""
                lines.append(f"- {prefix}{item.get('text', '')}")
    if payload.get("entities"):
        lines.extend(["", "СУЩНОСТИ И ТЕРМИНЫ"])
        lines.extend(f"- {item.get('name')} ({item.get('type', 'other')})" for item in payload["entities"] if isinstance(item, dict))
    enrichments = payload.get("scene_enrichment") or []
    if enrichments:
        lines.extend(["", "СТРУКТУРА ПО СЦЕНАМ"])
        for item in enrichments:
            if not isinstance(item, dict):
                continue
            lines.append(f"- Сцена {item.get('scene_id')}: {item.get('topic') or 'без отдельной темы'}")
            if item.get("improved_description"):
                lines.append(f"  {item['improved_description']}")
            for point in item.get("key_points", []):
                lines.append(f"  • {point}")
    if payload.get("uncertainties"):
        lines.extend(["", "ОГОВОРКИ И НЕОПРЕДЕЛЁННОСТИ"])
        lines.extend(f"- {item}" for item in payload["uncertainties"])
    return "\n".join(lines) + "\n"


def generate_text_report(
    filename: str,
    duration: float,
    segments: List[Dict[str, Any]],
    process_time: float,
    params: Dict[str, Any],
    global_summary: str = "",
) -> str:
    lines = [
        "### VIDEO CONTEXT",
        f"Source: {filename}",
        f"Duration: {duration:.2f}s | Processing: {process_time:.2f}s",
        f"Settings: resolution={params['resolution']}px | threshold={params['threshold']} "
        f"| Min={params['min_duration']}s | Max={params['max_duration']}s "
        f"| Keyframes/scene={params['keyframes_per_scene']} | ram_mode={params['ram_mode']}",
        "",
    ]

    if global_summary:
        lines.append("--- GLOBAL SUMMARY ---")
        lines.append(global_summary)
        lines.append("")
        lines.append("-" * 40)
        lines.append("")

    for seg in segments:
        lines.append(f"⏱️ [{seg['start']:.2f} - {seg['end']:.2f}] SCENE {seg['scene_id']}")

        if seg.get("audio_transcript"):
            lines.append(f"   🎙️ TRANSCRIPT: \"{seg['audio_transcript']}\"")

        af = seg.get("audio_features") or {}
        if af.get("timing_basis") == "word_timing_lower_bound":
            lines.append(f"   🔊 AudioFeatures : speech≥{af['speech_ratio']:.2f}; паузы и темп не определены.")
        elif af:
            if af.get("timing_basis") == "segment_estimate":
                lines.append("   🔊 Метрики речи оценены по границам целого аудиосегмента.")
            lines.append(
                f"   🔊 AudioFeatures : speech={af.get('speech_ratio', 0):.2f}, "
                f"silence={af.get('silence_ratio', 0):.2f}, "
                f"wpm={af.get('speaking_rate_wpm', 0):.1f}"
            )

        if seg.get("visual_description"):
            lines.append(f"   👀 VISUEL : {seg['visual_description']}")
        if seg.get("ocr_text"):
            lines.append("   🔎 APPLE OCR : " + seg["ocr_text"].replace("\n", " | "))

        vt = seg.get("visual_tags") or {}
        if vt:
            lines.append(
                "   🧩 Tags : "
                f"people={vt.get('people_count', '?')}, "
                f"place={vt.get('place_type', '?')}, "
                f"action={vt.get('main_action', '?')}, "
                f"tone={vt.get('emotional_tone', '?')}, "
                f"movement={vt.get('movement_level', '?')}"
            )

        lines.append("")

    return "\n".join(lines)


# --- API FASTAPI ---

vlm_engine: Optional[VLMProvider] = None
def _vce_cleanup_stale_temp_artifacts(
    project_root=None,
    temp_root=None,
    max_age_seconds=3600,
    now=None,
):
    """Delete only old VCE temporary media/partials; never touch model caches or reports."""
    import re as _vce_re
    import shutil as _vce_shutil
    import stat as _vce_stat
    import tempfile as _vce_tempfile
    import time as _vce_time
    from pathlib import Path as _vce_Path

    current_time = _vce_time.time() if now is None else float(now)
    cutoff = current_time - max(0, float(max_age_seconds))
    project_root = (
        _vce_Path(project_root).expanduser().resolve()
        if project_root is not None
        else _vce_Path(__file__).resolve().parent
    )
    temp_root = (
        _vce_Path(temp_root).expanduser().resolve()
        if temp_root is not None
        else _vce_Path(_vce_tempfile.gettempdir()).resolve()
    )

    removed_project = 0
    removed_system_temp = 0
    removed_temp_dirs = 0
    errors = 0

    media_suffixes = (
        ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi",
        ".m4a", ".mp3", ".wav", ".aac",
    )

    # URL downloads and multipart uploads are created in the engine project root
    # as temp_<unix-seconds>_<sanitized-name>.<extension>.
    try:
        project_items = list(project_root.iterdir())
    except OSError:
        project_items = []
        errors += 1

    for path in project_items:
        if not _vce_re.match(r"^temp_\d{10,}_", path.name):
            continue
        folded = path.name.casefold()
        is_partial = (
            folded.endswith((".part", ".ytdl"))
            or ".part-frag" in folded
        )
        is_media = folded.endswith(media_suffixes)
        if not (is_partial or is_media):
            continue
        try:
            info = path.lstat()
            if not _vce_stat.S_ISREG(info.st_mode) or info.st_mtime > cutoff:
                continue
            path.unlink()
            removed_project += 1
        except OSError:
            errors += 1

    # FFmpeg/OpenCV helper artifacts use these explicit VCE prefixes in macOS
    # temporary storage. Only entries older than the grace period are eligible.
    temp_file_prefixes = (
        "vce_compatible_",
        "vce_mp4_recovery_",
        "vce_audio_fallback_",
        "vce_audio_only_",
        "vce_ffmpeg_ocr_",
    )
    temp_dir_prefixes = ("vce_ffmpeg_tesseract_",)
    try:
        temp_items = list(temp_root.iterdir())
    except OSError:
        temp_items = []
        errors += 1

    for path in temp_items:
        if not path.name.startswith(temp_file_prefixes + temp_dir_prefixes):
            continue
        try:
            info = path.lstat()
            if info.st_mtime > cutoff:
                continue
            if _vce_stat.S_ISREG(info.st_mode):
                path.unlink()
                removed_system_temp += 1
            elif (
                _vce_stat.S_ISDIR(info.st_mode)
                and path.name.startswith(temp_dir_prefixes)
            ):
                _vce_shutil.rmtree(path)
                removed_temp_dirs += 1
        except OSError:
            errors += 1

    total = removed_project + removed_system_temp + removed_temp_dirs
    if total or errors:
        print(
            "[VCE cleanup] Старые временные артефакты: удалено "
            + str(total)
            + " (проект: " + str(removed_project)
            + ", системный temp: " + str(removed_system_temp)
            + ", папки: " + str(removed_temp_dirs)
            + "); ошибок: " + str(errors)
        )
    return {
        "removed_project": removed_project,
        "removed_system_temp": removed_system_temp,
        "removed_temp_dirs": removed_temp_dirs,
        "errors": errors,
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
    global vlm_engine, WHISPER_CACHE
    if not VCE_VERIFY_INSTALL:
        _vce_cleanup_stale_temp_artifacts(project_root=Path.cwd() if VCE_EMBEDDED_LOCAL else None)
    vlm_engine = get_vlm_engine()

    if not VCE_VERIFY_INSTALL and str(setting("ram_mode", "ram-")).lower() == "ram+":
        startup_runtime_profile = _vce_normalize_runtime_profile()
        print(f"🚀 RAM+ mode: preloading models; profile={startup_runtime_profile}...")
        if startup_runtime_profile == VCE_RUNTIME_PROFILE_MLX_PARALLEL:
            try:
                vlm_engine.load_model(_vce_selected_vlm_model())
            except Exception as e:
                print(f"⚠️ Could not preload the default VLM: {e}")
        else:
            print("[VCE execution] baseline_mps_sequential: пропускаем preload VLM, чтобы не держать MLX/Metal модель в памяти до завершения Whisper/MPS.")
        try:
            t0 = time.time()
            startup_whisper_model = str(setting("whisper_model", DEFAULT_WHISPER_MODEL))
            startup_whisper_acceleration = bool(setting("whisper_acceleration", True))
            startup_cache_key = _vce_whisper_cache_key(
                startup_whisper_model,
                startup_runtime_profile,
                startup_whisper_acceleration,
            )
            WHISPER_CACHE[startup_cache_key] = load_whisper_model(
                startup_whisper_model,
                acceleration_enabled=startup_whisper_acceleration,
                runtime_profile=startup_runtime_profile,
            )
            print(f"✅ Whisper '{DEFAULT_WHISPER_MODEL}' preloaded ({time.time() - t0:.2f}s)")
        except Exception as e:
            print(f"⚠️ Could not preload Whisper '{DEFAULT_WHISPER_MODEL}': {e}")

    yield

    if vlm_engine:
        vlm_engine.unload_model()
        release_accelerator_memory('after VLM unload')
    for k, m in list(WHISPER_CACHE.items()):
        del WHISPER_CACHE[k]
    WHISPER_CACHE.clear()
    gc.collect()


app = FastAPI(
    title="VideoContext Engine",
    description="Локальный анализ видео на Apple Silicon: сцены, речь, OCR и текстовый отчёт.",
    version="3.19",
    lifespan=lifespan,
    # Swagger/ReDoc are developer tools; /openapi.json remains available to the bench.
    docs_url="/docs" if _vce_dev_docs_enabled() else None,
    redoc_url="/redoc" if _vce_dev_docs_enabled() else None,
)

def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema

    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )

    try:
        paths = openapi_schema["paths"]
        for path, methods in paths.items():
            for method, operation in methods.items():
                request_body = operation.get("requestBody", {})
                content = request_body.get("content", {})
                form_schema = content.get(
                    "application/x-www-form-urlencoded", {}
                ).get("schema", {})
                props = form_schema.get("properties", {})

                for field_name in ["visual_user_prompt", "summary_user_prompt"]:
                    if field_name in props:
                        props[field_name]["format"] = "textarea"
    except Exception as e:
        print("⚠️ Error patching OpenAPI for textareas:", e)

    app.openapi_schema = openapi_schema
    return app.openapi_schema

app.openapi = custom_openapi


@app.post("/api/v1/select-local-videos", include_in_schema=False)
async def select_local_videos(request: Request):
    """Use macOS's native chooser so the engine knows the real source path."""
    if platform.system() != "Darwin":
        raise HTTPException(501, "Нативный выбор локальных файлов поддерживается в этой сборке для macOS.")
    if request.client and request.client.host not in {"127.0.0.1", "::1", "localhost"}:
        raise HTTPException(403, "Выбор локальных файлов разрешён только с этого Mac.")
    apple_script = (
        'set selectedFiles to choose file with prompt \"Выберите одно или несколько видео для VideoContext Engine\" with multiple selections allowed\n'
        'set oldDelimiters to AppleScript\'s text item delimiters\n'
        'set AppleScript\'s text item delimiters to linefeed\n'
        'set pathList to {}\n'
        'repeat with selectedFile in selectedFiles\n'
        '    set end of pathList to POSIX path of selectedFile\n'
        'end repeat\n'
        'set resultText to pathList as text\n'
        'set AppleScript\'s text item delimiters to oldDelimiters\n'
        'return resultText'
    )
    try:
        result = await asyncio.to_thread(
            subprocess.run, ["osascript", "-e", apple_script],
            capture_output=True, text=True, check=False
        )
    except Exception as exc:
        raise HTTPException(500, f"Не удалось открыть системный выбор файлов: {exc}") from exc
    if result.returncode != 0:
        # Choosing Cancel is a normal UI action, not an error.
        if "User canceled" in (result.stderr or "") or "(-128)" in (result.stderr or ""):
            return {"files": [], "cancelled": True}
        raise HTTPException(500, f"macOS не смог открыть окно выбора файлов: {(result.stderr or '').strip()}")

    chosen_paths = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    files = []
    rejected = []
    for raw_path in chosen_paths:
        path = Path(raw_path).expanduser().resolve()
        if not path.is_file():
            rejected.append(f"{path.name}: файл недоступен")
            continue
        if path.suffix.lower() not in ALLOWED_EXTENSIONS:
            rejected.append(f"{path.name}: неподдерживаемый формат")
            continue
        token = secrets.token_urlsafe(24)
        LOCAL_VIDEO_SELECTIONS[token] = str(path)
        files.append({
            "token": token,
            "name": path.name,
            "size": path.stat().st_size,
            "type": "video/" + path.suffix.lower().lstrip("."),
        })
    if len(LOCAL_VIDEO_SELECTIONS) > 256:
        for old_key in list(LOCAL_VIDEO_SELECTIONS)[:len(LOCAL_VIDEO_SELECTIONS) - 192]:
            LOCAL_VIDEO_SELECTIONS.pop(old_key, None)
    return {"files": files, "rejected": rejected, "cancelled": not bool(files)}


@app.get("/", include_in_schema=False)
async def vce_root():
    return RedirectResponse("/ui")


@app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
async def video_context_web_ui():
    """Friendly local UI for selecting and processing multiple videos sequentially."""
    ui_path = Path(__file__).with_name("videocontext_web_ui.html")
    if not ui_path.is_file():
        return HTMLResponse(
            "UI file not found. Restore videocontext_web_ui.html from the application package.",
            status_code=500,
        )
    return HTMLResponse(ui_path.read_text(encoding="utf-8"))


@app.get("/api/v1/output-file/{output_id}", include_in_schema=False)
async def download_registered_output(output_id: str):
    """Download a report from the source video's folder using an opaque in-memory ID."""
    record = OUTPUT_FILE_REGISTRY.get(output_id)
    if not record:
        raise HTTPException(404, "Файл отчёта не найден; возможно, сервер был перезапущен.")
    output_path, download_name = record
    if not output_path.is_file():
        raise HTTPException(404, "Файл отчёта больше не существует на диске.")
    return FileResponse(str(output_path), filename=download_name)


if VCE_EMBEDDED_LOCAL:
    _VCE_ENGINE_FILE = Path(__file__).resolve()
    _VCE_ENGINE_SHA256 = hashlib.sha256(_VCE_ENGINE_FILE.read_bytes()).hexdigest()

    @app.get("/api/v1/local-instance-identity", include_in_schema=False)
    async def local_instance_identity(request: Request):
        if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
            raise HTTPException(status_code=404)
        return {"pid": os.getpid(), "engine": str(_VCE_ENGINE_FILE), "sha256": _VCE_ENGINE_SHA256}


@app.get("/api/v1/ui-settings", include_in_schema=False)
async def get_ui_settings():
    """Return the persisted settings shown by the local Web UI."""
    config_path = SETTINGS_FILE
    try:
        persisted = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(persisted, dict):
            raise ValueError("settings root must be an object")
    except Exception as exc:
        raise HTTPException(500, f"Не удалось прочитать настройки: {exc}")
    defaults = {
        "analysis_mode": "full", "recognition_languages": _vce_legacy_apple_languages(persisted.get("apple_ocr_languages", ["ru-RU", "en-US"])),
        "ram_mode": "ram-",
        "enable_stage_timing": False,
        "enable_adaptive_keyframes": False,
        "enable_ocr_cache": False,
        "runtime_profile": VCE_RUNTIME_PROFILE_BASELINE,
        "inference_backend": VCE_INFERENCE_BACKEND_MLX,
        "llama_cpp_vlm_model": DEFAULT_VLM_MODEL_GGUF,
        "llama_cpp_vlm_mmproj": DEFAULT_MMPROJ_GGUF,
        "llama_cpp_vlm_context": 8192,
        "media_conversion_timeout": 3600,
        "ffprobe_timeout": 45,
        "binary_probe_timeout": 15,
        "audio_probe_timeout": 20,
        "media_recovery_timeout": 240,
        "llama_cpp_text_llm_model": DEFAULT_TEXT_LLM_MODEL_GGUF,
        "llama_cpp_text_context": 32768,
        "enable_mlx_whisper": False,  # legacy API compatibility; runtime_profile is authoritative
        "enable_fast_scene_detection": False,
        "vlm_model": "mlx-community/Qwen3-VL-8B-Instruct-4bit",
        "whisper_model": "large", "vlm_resolution": 1280,
        "scene_threshold": 0.15, "min_scene_duration": 1.5,
        "max_scene_duration": 20, "keyframes_per_scene": 1,
        "vlm_max_tokens_scene": 1024, "vlm_max_tokens_summary": 2048,
        "enable_apple_ocr": True, "whisper_acceleration": True,
        "enable_audio_features": True, "generate_summary": True,
        "generate_txt": True, "generate_json": True, "word_timestamps": True,
    }
    defaults.setdefault("text_llm_enabled", True)
    defaults.setdefault("text_llm_model", TEXT_LLM_DEFAULT_MODEL)
    defaults.setdefault("text_llm_max_tokens", TEXT_LLM_DEFAULT_MAX_TOKENS)
    defaults.setdefault("text_llm_context_max_chars", 47000)
    defaults.setdefault("text_llm_context_max_scenes", 80)
    defaults.setdefault("text_llm_summary_min_words", 50)
    defaults.setdefault("text_llm_summary_max_words", 90)
    defaults.setdefault("text_llm_max_key_points", 18)
    defaults.setdefault("text_llm_max_topics", 15)
    defaults.setdefault("text_llm_name_reconciliation_prompt", TEXT_LLM_NAME_RECONCILIATION_PROMPT_DEFAULT)
    result = {key: persisted.get(key, defaults[key]) for key in defaults}
    result["recognition_language_options"] = _vce_recognition_language_status()
    if persisted.get("enable_ffmpeg_ocr") is True:
        result["retired_ocr_notice"] = "Дополнительный OCR удалён. Сохранённые настройки не изменены; при необходимости выберите Apple Vision."
    result["qwen35_text_stage_note"] = "Режим анализа не отключает Qwen3.5 текстовую постобработку."
    return result


@app.post("/api/v1/ui-settings", include_in_schema=False)
async def save_ui_settings(payload: Dict[str, Any]):
    """Persist allow-listed settings without touching prompts or unrelated preferences."""
    config_path = SETTINGS_FILE
    try:
        current = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(current, dict):
            raise ValueError("settings root must be an object")
    except Exception as exc:
        raise HTTPException(500, f"Не удалось прочитать настройки: {exc}")

    int_ranges = {
        "llama_cpp_vlm_context": (4096, 65536),
        "media_conversion_timeout": (60, 7200),
        "ffprobe_timeout": (5, 300),
        "binary_probe_timeout": (5, 120),
        "audio_probe_timeout": (5, 300),
        "media_recovery_timeout": (30, 7200),
        "llama_cpp_text_context": (4096, 65536),
        "vlm_resolution": (128, 2048), "keyframes_per_scene": (1, 5),
        "vlm_max_tokens_scene": (16, 1024), "vlm_max_tokens_summary": (16, 2048),
        "text_llm_max_tokens": (1024, 8192),
        "text_llm_context_max_chars": (0, 1000000),
        "text_llm_context_max_scenes": (0, 10000),
        "text_llm_summary_min_words": (0, 1000),
        "text_llm_summary_max_words": (1, 2000),
        "text_llm_max_key_points": (1, 500),
        "text_llm_max_topics": (1, 200),
    }
    float_ranges = {
        "scene_threshold": (0.01, 1.0), "min_scene_duration": (0.5, 60.0),
        "max_scene_duration": (5.0, 300.0),
    }
    bool_keys = {
        "enable_apple_ocr", "whisper_acceleration", "enable_audio_features",
        "enable_stage_timing", "enable_adaptive_keyframes", "enable_ocr_cache",
        "enable_mlx_whisper", "enable_fast_scene_detection",
        "generate_summary", "generate_txt", "generate_json", "word_timestamps",
        "text_llm_enabled",
    }
    # vlm_model is always an MLX model selector; GGUF identifiers belong only in llama_cpp_* keys.
    allowed_vlm = {"mlx-community/Qwen3-VL-8B-Instruct-4bit", "mlx-community/Qwen3-VL-4B-Instruct-4bit"}
    allowed_whisper = {"tiny", "base", "small", "medium", "large"}
    merged = dict(current)
    applied_keys = []
    for key, value in payload.items():
        if key == "enable_ffmpeg_ocr":
            if type(value) is not bool:
                raise HTTPException(422, f"Настройка {key} должна быть логической")
            if value:
                raise HTTPException(422, "Дополнительный OCR удалён. Для новых анализов выберите Apple Vision.")
            continue  # Old false request is inert; historical settings are not rewritten.
        if key in {"ffmpeg_ocr_interval", "ffmpeg_ocr_workers", "ffmpeg_ocr_timeout", "tesseract_timeout"}:
            continue  # Retired settings have no runtime effect.
        if key == "recognition_languages":
            try:
                value = _vce_normalize_recognition_languages(value)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        elif key == "analysis_mode":
            if not isinstance(value, str) or value not in {"full", "whisper_ocr", "ocr_only"}: raise HTTPException(422, "Недопустимый сценарий анализа")
        elif key == "runtime_profile":
            if not isinstance(value, str):
                raise HTTPException(422, "Недопустимый профиль выполнения")
            if value not in VCE_RUNTIME_PROFILES:
                raise HTTPException(422, "Недопустимый профиль выполнения")
        elif key == "ram_mode":
            if not isinstance(value, str) or value not in {"ram-", "ram+"}:
                raise HTTPException(422, "Недопустимый профиль памяти")
        elif key == "inference_backend":
            if not isinstance(value, str) or value not in {VCE_INFERENCE_BACKEND_MLX, VCE_INFERENCE_BACKEND_LLAMA_CPP}:
                raise HTTPException(422, "Недопустимый inference backend")
        elif key in {"llama_cpp_vlm_model", "llama_cpp_vlm_mmproj", "llama_cpp_text_llm_model"}:
            allowed_gguf = {
                "llama_cpp_vlm_model": {DEFAULT_VLM_MODEL_GGUF},
                "llama_cpp_vlm_mmproj": {DEFAULT_MMPROJ_GGUF},
                "llama_cpp_text_llm_model": {DEFAULT_TEXT_LLM_MODEL_GGUF},
            }
            if not isinstance(value, str) or value not in allowed_gguf[key]:
                raise HTTPException(422, f"Недопустимая GGUF-модель: {key}")
        elif key == "vlm_model":
            if not isinstance(value, str) or value not in allowed_vlm: raise HTTPException(422, "Недопустимая VLM-модель")
        elif key == "whisper_model":
            if not isinstance(value, str) or value not in allowed_whisper: raise HTTPException(422, "Недопустимая Whisper-модель")
        elif key == "text_llm_name_reconciliation_prompt":
            if not isinstance(value, str):
                raise HTTPException(422, "Промпт согласования названий должен быть строкой")
            if len(value) > 8000:
                raise HTTPException(422, "Промпт согласования названий не должен превышать 8000 символов")
        elif key == "text_llm_model":
            if value != TEXT_LLM_DEFAULT_MODEL:
                raise HTTPException(422, "Недопустимая модель текстовой LLM")
        elif key in int_ranges:
            if type(value) is not int or not int_ranges[key][0] <= value <= int_ranges[key][1]:
                raise HTTPException(422, f"Недопустимое значение настройки {key}")
        elif key in float_ranges:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not float_ranges[key][0] <= float(value) <= float_ranges[key][1]:
                raise HTTPException(422, f"Недопустимое значение настройки {key}")
            value = float(value)
        elif key in bool_keys:
            if type(value) is not bool: raise HTTPException(422, f"Настройка {key} должна быть логической")
        else:
            raise HTTPException(422, f"Неизвестная настройка: {key}")
        merged[key] = value
        applied_keys.append(key)

    if not applied_keys:
        return {"ok": True, "message": "Неактивные устаревшие настройки не применяются", "settings": {}}

    # A legacy GGUF value may already exist in the settings file. When selecting llama.cpp,
    # normalize the legacy selectors to MLX identifiers; GGUF stays exclusively in llama_cpp_*.
    if merged.get("inference_backend") == VCE_INFERENCE_BACKEND_LLAMA_CPP:
        if merged.get("vlm_model") not in allowed_vlm:
            merged["vlm_model"] = DEFAULT_VLM_MODEL_MLX
        if merged.get("text_llm_model") != TEXT_LLM_DEFAULT_MODEL:
            merged["text_llm_model"] = TEXT_LLM_DEFAULT_MODEL

    if "runtime_profile" in payload:
        # Keep the old boolean key in sync for older local clients; the profile is canonical.
        merged["enable_mlx_whisper"] = payload["runtime_profile"] == VCE_RUNTIME_PROFILE_MLX_PARALLEL

    if int(merged.get("text_llm_summary_min_words", 50)) > int(merged.get("text_llm_summary_max_words", 90)):
        raise HTTPException(422, "text_llm_summary_min_words не может превышать text_llm_summary_max_words")

    temp_path = config_path.with_name(config_path.name + ".tmp")
    try:
        temp_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp_path.replace(config_path)
        # Keep the module settings dict in sync where it is a mutable dict.
        if isinstance(globals().get("USER_SETTINGS"), dict):
            USER_SETTINGS.clear()
            USER_SETTINGS.update(merged)
    except Exception as exc:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            # Preserve the settings-write error; a stale temporary file is harmless.
            pass
        raise HTTPException(500, f"Не удалось сохранить настройки: {exc}")
    return {"ok": True, "message": "Настройки сохранены", "settings": {key: merged[key] for key in applied_keys}}


@app.post("/api/v1/cancel/{job_id}", include_in_schema=False)
async def cancel_video_analysis(job_id: str):
    """Request cooperative cancellation of a running local analysis job."""
    event = CANCEL_EVENTS.setdefault(job_id, threading.Event())
    event.set()
    # Bound stale events created if a user stops during a multipart upload.
    if len(CANCEL_EVENTS) > 128:
        for old_id, old_event in list(CANCEL_EVENTS.items()):
            if old_id != job_id and old_event.is_set():
                CANCEL_EVENTS.pop(old_id, None)
                if len(CANCEL_EVENTS) <= 96:
                    break
    return {"ok": True, "message": "Остановка запрошена; движок завершит текущую вычислительную операцию и остановится на ближайшей безопасной точке."}


@app.get("/api/v1/progress/{job_id}", include_in_schema=False)
async def get_video_job_progress(job_id: str):
    """Return weighted, approximate stage progress. It is an estimate, never a fake exact ETA."""
    item = JOB_PROGRESS.get(job_id)
    if item is None:
        return {
            "job_id": job_id,
            "phase": "waiting",
            "status": "waiting",
            "percent": 0.0,
            "indeterminate": False,
            "message": "Ожидание начала обработки файла…",
            "elapsed_seconds": 0.0,
        }
    now = time.time()
    response = dict(item)
    response["elapsed_seconds"] = round(max(0.0, now - float(item.get("started_at", now))), 1)
    phase_elapsed = max(0.0, now - float(item.get("phase_started_at", now)))
    pct = float(item.get("percent", 0.0) or 0.0)
    # Real stage counters resolve an explicitly unknown progress state.
    unknown = bool(item.get("indeterminate") and item.get("status") == "running"
                   and response.get("stage_percent") is None)
    if item.get("status") == "running" and item.get("progress_dynamic") and not unknown:
        lo = float(item.get("progress_start_percent", pct))
        hi = float(item.get("progress_end_percent", lo))
        expected = max(1.0, float(item.get("progress_expected_seconds", 20.0)))
        raw_fraction = phase_elapsed / expected
        if raw_fraction <= 0.92:
            fraction = raw_fraction
        else:
            # If a phase runs longer than estimated, keep advancing slowly without
            # pretending the task is complete or snapping to 100%.
            fraction = min(0.97, 0.92 + (raw_fraction - 0.92) * 0.15)
        if item.get("phase") == "text_llm_generating":
            try:
                generated = max(0, int(item.get("generated_tokens", 0) or 0))
                token_limit = max(1024, int(item.get("token_limit", TEXT_LLM_DEFAULT_MAX_TOKENS) or TEXT_LLM_DEFAULT_MAX_TOKENS))
            except (TypeError, ValueError):
                generated, token_limit = 0, TEXT_LLM_DEFAULT_MAX_TOKENS
            token_fraction = min(0.94, generated / max(1200.0, token_limit * 0.72))
            # A slow decoder still advances gently; emitted tokens dominate when available.
            fraction = min(0.94, max(token_fraction, fraction * 0.62))
        elif item.get("phase") == "text_llm_repair":
            fraction = min(0.9, phase_elapsed / expected)
        pct = lo + max(0.0, hi - lo) * fraction
        pct = min(hi - 0.08, pct) if hi > lo else hi
        pct = max(float(item.get("last_reported_percent", 0.0) or 0.0), pct)
        JOB_PROGRESS[job_id]["last_reported_percent"] = round(max(0.0, min(pct, 99.8)), 1)
    response["percent"] = round(max(0.0, min(pct, 100.0)), 1)
    response["indeterminate"] = unknown
    response["progress_kind"] = "indeterminate" if unknown else "weighted_estimate"
    return response

@app.get("/favicon.ico", include_in_schema=False)
async def vce_favicon():
    """Serve the app's bundled favicon over HTTP (more reliable than data: URLs in Safari)."""
    from fastapi.responses import Response

    image_bytes = base64.b64decode(
        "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"
    )
    return Response(content=image_bytes, media_type="image/png", headers={"Cache-Control": "no-cache, max-age=0"})

def _vce_which_binary(name: str) -> str | None:
    """Find tools even when the GUI launcher receives a minimal macOS PATH."""
    found = shutil.which(name)
    if found:
        return found
    candidates = (
        Path("/opt/homebrew/bin") / name,
        Path("/usr/local/bin") / name,
        Path("/opt/local/bin") / name,
        Path.home() / ".local/bin" / name,
        Path("/usr/bin") / name,
        Path("/bin") / name,
    )
    for candidate in candidates:
        try:
            if candidate.is_file() and os.access(str(candidate), os.X_OK):
                return str(candidate)
        except OSError:
            continue
    return None


def _vce_probe_audio_stream(media_path: str) -> tuple[bool | None, str]:
    """Return (has_audio, diagnostic); None means probing was inconclusive."""
    ffprobe = _vce_which_binary("ffprobe")
    last_error = ""
    if ffprobe:
        try:
            proc = subprocess.run(
                [ffprobe, "-v", "error", "-select_streams", "a:0",
                 "-show_entries", "stream=index,codec_name,codec_type",
                 "-of", "json", str(media_path)],
                capture_output=True, text=True,
                timeout=_vce_bounded_timeout_seconds("audio_probe_timeout", 20, 5, 300), check=False,
            )
            if proc.returncode == 0:
                payload = json.loads(proc.stdout or "{}")
                streams = payload.get("streams") if isinstance(payload, dict) else None
                if streams == []:
                    return False, "Аудиопоток не обнаружен: ffprobe вернул пустой список audio streams."
                if (isinstance(streams, list) and streams
                        and all(isinstance(item, dict) and item.get("codec_type") == "audio" for item in streams)):
                    codec = str(streams[0].get("codec_name") or "unknown")
                    return True, f"Аудиопоток обнаружен (кодек: {codec})."
                last_error = "ffprobe не вернул корректный список audio streams."
            else:
                last_error = (proc.stderr or "").strip()[-500:]
        except Exception as exc:
            last_error = str(exc)[:500]

    # Fallback for installations where ffprobe is missing or cannot parse the file.
    ffmpeg = _vce_which_binary("ffmpeg")
    if ffmpeg:
        try:
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-i", str(media_path)],
                capture_output=True, text=True,
                timeout=_vce_bounded_timeout_seconds("audio_probe_timeout", 20, 5, 300), check=False,
            )
            diagnostic = ((proc.stderr or "") + "\n" + (proc.stdout or ""))
            if re.search(r"(?im)^\s*Stream #\d+:\d+.*?\bAudio:", diagnostic):
                match = re.search(r"(?im)^\s*Stream #\d+:\d+.*?\bAudio:\s*([^,\r\n]+)", diagnostic)
                codec = match.group(1).strip() if match else "unknown"
                return True, f"Аудиопоток обнаружен через FFmpeg (кодек: {codec})."
            if re.search(r"(?im)^\s*Stream #\d+:\d+.*?\bVideo:", diagnostic):
                return False, "Видеопоток найден, аудиопоток отсутствует (проверка FFmpeg)."
            last_error = (diagnostic.strip()[-500:] or last_error)
        except Exception as exc:
            last_error = str(exc)[:500]

    detail = f" Детали проверки: {last_error}" if last_error else ""
    return None, "Не удалось надёжно определить наличие аудио; VCE попробует Whisper и применит резервный режим при ошибке." + detail


def _vce_is_audio_decode_failure(exc: BaseException) -> bool:
    """Recognize common Whisper/FFmpeg audio-load failures without hiding unrelated bugs."""
    message = str(exc).casefold()
    markers = (
        "failed to load audio",
        "output file does not contain any stream",
        "does not contain any stream",
        "no audio stream",
        "could not find codec parameters",
        "error opening input file",
        "invalid data found when processing input",
        "matches no streams",
    )
    return any(marker in message for marker in markers)


def _vce_transcribe_audio_safe(
    model, media_path: str, *args, model_name=None, use_mlx=False, **kwargs
) -> tuple[dict, str]:
    """Transcribe on a worker thread; preserve the selected Whisper backend."""
    try:
        result = _vce_transcribe_audio(
            str(media_path), model_name, model, use_mlx, *args, **kwargs
        )
        if not isinstance(result, dict):
            raise TypeError("Whisper returned a non-dictionary transcription result.")
        return result, ""
    except Exception as exc:
        if not _vce_is_audio_decode_failure(exc):
            raise
        detail = re.sub(r"\s+", " ", str(exc)).strip()[-700:]
        return {"segments": []}, (
            "Whisper автоматически пропущен: FFmpeg не смог прочитать аудиодорожку. "
            "Видеоанализ продолжается без транскрипции. " + detail
        )


_VCE_MLX_WHISPER_REPOS = {
    "large": "mlx-community/whisper-large-v3-mlx",
    "large-v3": "mlx-community/whisper-large-v3-mlx",
    "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
}
_VCE_OCR_CACHE = {}
_VCE_OCR_CACHE_MAX = 256


def _vce_validate_mlx_whisper_model(model_name):
    """Validate opt-in MLX Whisper availability and resolve its model repository."""
    try:
        import mlx_whisper  # noqa: F401
    except ImportError as exc:
        raise HTTPException(
            422,
            "MLX Whisper выбран в настройках, но пакет не установлен в окружении VCE. "
            "В активном venv установите его командой: python -m pip install mlx-whisper",
        ) from exc
    normalized = str(model_name or "").strip().lower()
    repo = _VCE_MLX_WHISPER_REPOS.get(normalized)
    if not repo:
        # This escape hatch is used only for model names outside the built-in preset allowlist.
        override = os.environ.get("VCE_MLX_WHISPER_REPO", "").strip()
        if not override:
            raise HTTPException(
                422,
                "Для MLX Whisper поддерживаются модели large, large-v3 и large-v3-turbo. "
                "Для другой совместимой MLX-модели задайте VCE_MLX_WHISPER_REPO.",
            )
        repo = override
    return repo


def _vce_transcribe_audio(audio_path, model_name, model, use_mlx, *args, **kwargs):
    """Use the selected ASR backend while keeping Whisper-compatible output fields."""
    if not use_mlx:
        return model.transcribe(audio_path, *args, **kwargs)
    import mlx_whisper
    repo = _vce_validate_mlx_whisper_model(model_name)
    return mlx_whisper.transcribe(
        str(audio_path),
        path_or_hf_repo=repo,
        **kwargs,
    )


def _vce_adaptive_keyframe_limit(scene, configured_max):
    """Treat keyframes_per_scene as a ceiling and lower it for short scenes."""
    try:
        duration = max(0.0, float(scene.get("end", 0.0)) - float(scene.get("start", 0.0)))
        limit = max(1, min(5, int(configured_max)))
    except (TypeError, ValueError, AttributeError):
        return max(1, min(5, int(configured_max or 1)))
    recommended = 1 if duration <= 6.0 else (2 if duration <= 14.0 else limit)
    return max(1, min(limit, recommended))


def _vce_cached_apple_vision_ocr(image, recognition_languages=None):
    """Cache OCR text for byte-identical images, with a bounded per-process cache."""
    digest = hashlib.sha256()
    digest.update(str(getattr(image, "mode", "")).encode("utf-8"))
    digest.update(str(getattr(image, "size", "")).encode("utf-8"))
    digest.update(image.tobytes())
    selected = _vce_normalize_recognition_languages(setting("recognition_languages", _VCE_DEFAULT_RECOGNITION_LANGUAGES) if recognition_languages is None else recognition_languages)
    digest.update("|".join(selected).encode("utf-8"))
    key = digest.hexdigest()
    if key in _VCE_OCR_CACHE:
        return _VCE_OCR_CACHE[key]
    result = apple_vision_ocr(image, selected)
    if len(_VCE_OCR_CACHE) >= _VCE_OCR_CACHE_MAX:
        _VCE_OCR_CACHE.pop(next(iter(_VCE_OCR_CACHE)))
    _VCE_OCR_CACHE[key] = result
    return result


def _vce_detect_scenes_fast(video_path, threshold, min_duration, max_duration, **timeline):
    """Same verified presentation decoder, smaller visual histogram only."""
    return detect_scenes(video_path, threshold, min_duration, max_duration,
                         histogram_max_side=480, **timeline)

@app.post("/api/v1/server/shutdown", include_in_schema=False)
async def _vce_shutdown_server(request: Request):
    # This control is intended only for the local desktop UI, not remote callers.
    client_host = request.client.host if request.client else ""
    import ipaddress
    try:
        is_loopback = ipaddress.ip_address(client_host).is_loopback
    except ValueError:
        is_loopback = client_host == "testclient"
    if not is_loopback:
        raise HTTPException(status_code=403, detail="Остановка разрешена только с локального компьютера")

    origin = request.headers.get("origin", "")
    if origin and origin not in {
        "http://127.0.0.1:7555",
        "http://localhost:7555",
        "http://[::1]:7555",
    }:
        raise HTTPException(status_code=403, detail="Недопустимый Origin для остановки локального сервера")

    async def _stop_after_response():
        await asyncio.sleep(0.75)
        import signal
        os.kill(os.getpid(), signal.SIGTERM)

    asyncio.create_task(_stop_after_response())
    return {
        "status": "stopping",
        "message": "Команда остановки принята. Для следующего запуска откройте VideoContext Engine.app заново.",
    }
class _VCEVlmMemoryFallback(Exception):
    """Internal marker for an exhausted VLM retry policy (normally not raised)."""


def _vce_exception_chain_text(exc):
    """Collect the wrapped MLX/Metal exception chain without losing the native cause."""
    messages = []
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        try:
            messages.append(str(current))
        except Exception:
            # Some third-party exception objects have a broken __str__; follow their cause chain.
            pass
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    return " | ".join(messages)


def _vce_is_metal_command_timeout(exc):
    """True when Metal timed out or stopped accepting command-buffer submissions."""
    text = _vce_exception_chain_text(exc).casefold()
    markers = (
        "kiogpucommandbuffercallbackerrortimeout",
        "gpu timeout",
        "gpu timed out",
        "command buffer execution failed",
        "kiogpucommandbuffercallbackerrorsubmissionsignored",
        "submissionsignored",
        "submissions ignored",
    )
    return any(marker in text for marker in markers) and (
        "metal" in text or "kiogpu" in text or "mlx" in text or "gpu" in text
    )


def _vce_is_metal_memory_error(exc):
    text = _vce_exception_chain_text(exc).casefold()
    if _vce_is_metal_command_timeout(exc):
        return True
    oom_markers = (
        "out of memory", "oom", "memoryerror", "failed to allocate",
        "allocation failed", "insufficient memory", "not enough memory",
        "недостаточно памяти", "не хватает памяти", "не удалось выделить память",
        "mémoire insuffisante", "failed to allocate buffer", "bad_alloc",
    )
    if not any(marker in text for marker in oom_markers):
        return False
    return any(marker in text for marker in (
        "metal", "mlx", "mps", "memory", "mémoire", "памят", "allocate", "allocation", "oom", "bad_alloc"
    ))


def _vce_clear_metal_memory_caches():
    """Best-effort cleanup of unused MLX/PyTorch allocator cache after an OOM."""
    try:
        gc.collect()
    except Exception:
        # Memory cleanup is best-effort after model allocation failures.
        pass
    try:
        mx = _vce_loaded_backend_module("mlx.core")
        if mx is not None:
            # Wait for outstanding work before releasing unused cached buffers.
            mx.synchronize()
            mx.clear_cache()
    except Exception:
        # MLX may be unavailable or already shutting down; continue other cleanup paths.
        pass
    try:
        torch = _vce_loaded_backend_module("torch")
        mps = getattr(torch, "mps", None)
        if mps is not None and getattr(torch.backends, "mps", None) is not None:
            if torch.backends.mps.is_available():
                mps.empty_cache()
    except Exception:
        # MPS cache release can fail after a device reset; do not hide the primary inference error.
        pass
    try:
        gc.collect()
    except Exception:
        # A final garbage collection is opportunistic and cannot affect the analysis result.
        pass


def _vce_resize_image_max_edge(image, max_edge):
    """Return a resized PIL image preserving aspect ratio; leave unknown types untouched."""
    try:
        width, height = image.size
        width, height = int(width), int(height)
        longest = max(width, height)
        if longest <= max_edge or longest <= 0:
            return image
        scale = float(max_edge) / float(longest)
        new_size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
        try:
            from PIL import Image as _PILImage
            resampling = _PILImage.Resampling.LANCZOS
        except Exception:
            resampling = 1
        return image.resize(new_size, resampling)
    except Exception:
        return image


def _vce_describe_scene_with_memory_fallback(vlm_engine, images, prompt, max_tokens, *, retry_metadata=None):
    """Attempt normal inference first; shrink inputs only after a real Metal OOM.

    After all bounded retries fail, return a valid JSON sentinel. The scene loop
    recognizes it, disables VLM for the remainder of this job, and still saves
    transcript/OCR instead of failing the entire analysis.
    """
    original_images = list(images or [])
    requested_tokens = max(64, int(max_tokens or 512))
    call_options = ({"retry_metadata": retry_metadata} if retry_metadata is not None
                    and getattr(vlm_engine, "_supports_vlm_retry_metadata", False) else {})
    try:
        return vlm_engine.describe_scene(original_images, prompt, max_tokens=requested_tokens, **call_options)
    except Exception as exc:
        if not _vce_is_metal_memory_error(exc):
            raise
        last_error_message = _vce_exception_chain_text(exc)[:500]
        if _vce_is_metal_command_timeout(exc):
            # A timed-out Metal command buffer can leave the queue rejecting all
            # later submissions. Do not issue another series of VLM kernels into
            # a failed queue: release the model and preserve ASR/OCR/report output.
            print("⚠️ [VLM memory guard] Metal command-buffer timeout/submissions ignored; disabling VLM for the rest of this video.")
            try:
                vlm_engine.unload_model()
            except Exception:
                # The backend may already have released its model after the Metal failure.
                pass
            _vce_clear_metal_memory_caches()
            message = (
                "Визуальный анализ отключён до конца этого видео: Metal прервал GPU-команду "
                "по таймауту или перестал принимать команды. Whisper, OCR и сохранение отчёта продолжаются. "
                "Последняя ошибка: " + last_error_message
            )
            return json.dumps({
                "description": message,
                "tags": {},
                "_vce_memory_fallback": True,
            }, ensure_ascii=False)
        print("⚠️ [VLM memory guard] Metal OOM; clearing unused caches and retrying at lower image resolution.")

    _vce_clear_metal_memory_caches()
    if not original_images:
        return json.dumps({
            "description": "Визуальный анализ пропущен: кадры для VLM недоступны.",
            "tags": {}, "_vce_memory_fallback": True,
        }, ensure_ascii=False)

    attempts = [
        (384, original_images, requested_tokens, "384px, all keyframes"),
        (320, [original_images[len(original_images) // 2]], min(requested_tokens, 384), "320px, one representative keyframe"),
        (256, [original_images[len(original_images) // 2]], min(requested_tokens, 256), "256px, one representative keyframe"),
    ]
    seen = set()
    for max_edge, candidate_images, token_limit, label in attempts:
        resized = [_vce_resize_image_max_edge(image, max_edge) for image in candidate_images]
        try:
            signature = (tuple(tuple(getattr(image, "size", ())) for image in resized), len(resized), int(token_limit))
        except Exception:
            signature = (max_edge, len(resized), int(token_limit))
        if signature in seen:
            continue
        seen.add(signature)
        _vce_clear_metal_memory_caches()
        try:
            result = vlm_engine.describe_scene(resized, prompt, max_tokens=int(token_limit), **call_options)
            if retry_metadata is not None:
                effective = retry_metadata.get("effective_image_sizes") or [getattr(image, "size", ()) for image in resized]
                _vce_report_vlm_retry(retry_metadata, [getattr(image, "size", ()) for image in original_images], effective)
            print(f"✅ [VLM memory guard] Recovery succeeded at {label}.")
            return result
        except Exception as retry_exc:
            if not _vce_is_metal_memory_error(retry_exc):
                raise
            last_error_message = str(retry_exc)[:350]
            print(f"⚠️ [VLM memory guard] Still out of Metal memory at {label}.")

    # Free the model itself as well, so later report-generation stages have a
    # better chance to use unified memory. Never let cleanup mask the real failure.
    try:
        vlm_engine.unload_model()
    except Exception:
        # Preserve the original allocation exception if unloading also fails.
        pass
    _vce_clear_metal_memory_caches()
    message = (
        "Визуальное описание пропущено: Metal-памяти не хватило даже при повторе на 384/320/256 px. "
        "Для оставшихся сцен VLM отключена; транскрипция и OCR сохраняются. "
        "Последняя ошибка: " + last_error_message
    )
    print("🛟 [VLM memory guard] " + message)
    return json.dumps({
        "description": message,
        "tags": {},
        "_vce_memory_fallback": True,
    }, ensure_ascii=False)


def _vce_is_recoverable_container_error(exc):
    detail = getattr(exc, "detail", None)
    text = str(detail if detail is not None else exc).casefold()
    markers = (
        "trun track id unknown", "no tfhd was found", "invalid data found when processing input",
        "moov atom not found", "error reading header", "ffprobe:",
        "не содержит читаемого видеопотока", "не содержит читаемого видео", "поврежд",
        "fichier vidéo invalide", "invalid video file", "файл видео невалиден",
        "невозможно прочитать видео", "no video stream", "no readable video stream",
        "unsupported codec", "unsupported video codec", "codec not supported",
        "decoder not found", "could not find decoder", "could not open codec",
        "failed to open codec", "could not find codec parameters", "invalid codec parameters",
        "unsupported pixel format", "could not open video", "cannot open video",
        "failed to read video", "videocapture not opened", "video capture not opened",
    )
    return any(marker in text for marker in markers) and not any(marker in text for marker in (
        "vidéo trop longue", "видео слишком длин", "video too long", "слишком длинное видео"
    ))



def _vce_validate_video_with_remux(video_path, force_remux=False, prior_error=None):
    """Validate video; on container/codec failure make a temporary remux or H.264 copy."""
    import os
    import shutil as _shutil
    import subprocess
    import tempfile
    detail = str(prior_error or "")
    if not force_remux:
        try:
            return validate_video_file(video_path), None, None
        except Exception as exc:
            if not _vce_is_recoverable_container_error(exc):
                raise
            detail = str(getattr(exc, "detail", None) or exc)
    ffmpeg = _shutil.which("ffmpeg")
    if not ffmpeg:
        raise HTTPException(status_code=400, detail=(
            "Ошибка контейнера/кодека, но FFmpeg недоступен. Исходник не изменён. " + detail[:700]
        ))
    transcode_strategy = ("transcode-h264-aac", [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
        "-max_muxing_queue_size", "2048", "-movflags", "+faststart",
    ])
    remux_strategy = ("stream-copy-remux", ["-c", "copy", "-movflags", "+faststart"])
    detail_folded = detail.casefold()
    fragmented_container_markers = (
        "trun track id unknown", "no tfhd was found", "moov atom not found",
        "error reading header", "invalid data found when processing input",
        "invalid data", "could not find codec parameters",
    )
    fragmented_container_error = any(marker in detail_folded for marker in fragmented_container_markers)
    if force_remux and fragmented_container_error:
        # Container/fragment metadata is the problem: try the cheap packet remux first.
        # If that fails, decode what FFmpeg can salvage and transcode to H.264/AAC.
        strategies = [remux_strategy, transcode_strategy]
        print("⚙️ [MP4 recovery] Обнаружена ошибка контейнера/фрагментов; сначала пробуем remux, затем H.264/AAC.")
    elif force_remux:
        # Unsupported decoders/codecs are more likely to need an actual transcode.
        strategies = [transcode_strategy, remux_strategy]
    else:
        strategies = [remux_strategy, transcode_strategy]
    failures = []
    for label, codec_args in strategies:
        fd, candidate = tempfile.mkstemp(prefix="vce_mp4_recovery_", suffix=".mp4")
        os.close(fd)
        valid = False
        try:
            command = [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err",
                "-analyzeduration", "100M", "-probesize", "100M",
                "-i", str(video_path), "-map", "0:v:0", "-map", "0:a?",
                *codec_args, candidate,
            ]
            recovery_timeout = _vce_bounded_timeout_seconds("media_recovery_timeout", 240, 30, 7200)
            proc = subprocess.run(command, capture_output=True, text=True, timeout=recovery_timeout, check=False)
            if proc.returncode == 0 and os.path.isfile(candidate) and os.path.getsize(candidate) > 1024:
                try:
                    duration = validate_video_file(candidate)
                    note = f"FFmpeg восстановил видео во временной копии методом {label}; исходник не изменён."
                    valid = True
                    print("✅ [MP4 recovery] " + note)
                    return duration, candidate, note
                except Exception as verify_exc:
                    err = str(getattr(verify_exc, "detail", None) or verify_exc)
            else:
                err = (proc.stderr or proc.stdout or f"FFmpeg exit code {proc.returncode}").strip()[-1200:]
            failures.append(f"{label}: {err}")
        except subprocess.TimeoutExpired:
            failures.append(f"{label}: exceeded timeout of {recovery_timeout} seconds")
        except Exception as recovery_exc:
            failures.append(f"{label}: {type(recovery_exc).__name__}: {recovery_exc}")
        finally:
            if not valid and os.path.exists(candidate):
                try: os.remove(candidate)
                except OSError:
                    # Keep the primary remux/transcode failure; this temporary file is cleaned at startup.
                    pass
    raise HTTPException(status_code=400, detail=(
        "FFmpeg не смог восстановить читаемый видеопоток через transcode/remux. Исходник не изменён. "
        "Ошибка источника: " + detail[:450] + ". Попытки: " + " | ".join(failures)[-1500:] +
        ". Если MP4 fragmented и обязательные фрагменты отсутствуют, перекачайте или экспортируйте файл заново."
    ))



def _vce_build_audio_only_video(video_path, prior_error=""):
    """Extract readable audio and wrap it in a temporary black video so ASR can still run."""
    import os
    import shutil as _shutil
    import subprocess
    import tempfile
    ffmpeg = _shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg недоступен для извлечения аудио.")
    afd, audio_path = tempfile.mkstemp(prefix="vce_audio_fallback_", suffix=".m4a")
    os.close(afd)
    vfd, synthetic_path = tempfile.mkstemp(prefix="vce_audio_only_", suffix=".mp4")
    os.close(vfd)
    success = False
    try:
        extract = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err",
            "-analyzeduration", "100M", "-probesize", "100M", "-i", str(video_path),
            "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
            "-c:a", "aac", "-b:a", "96k", audio_path,
        ]
        recovery_timeout = _vce_bounded_timeout_seconds("media_recovery_timeout", 240, 30, 7200)
        proc = subprocess.run(extract, capture_output=True, text=True, timeout=recovery_timeout, check=False)
        if proc.returncode or not os.path.isfile(audio_path) or os.path.getsize(audio_path) <= 1024:
            raise RuntimeError("Не удалось извлечь аудиодорожку: " + (proc.stderr or proc.stdout or str(proc.returncode))[-800:])
        synthesize = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=640x360:r=1",
            "-i", audio_path, "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
            "-pix_fmt", "yuv420p", "-r", "1", "-c:a", "copy",
            "-shortest", "-movflags", "+faststart", synthetic_path,
        ]
        proc = subprocess.run(synthesize, capture_output=True, text=True, timeout=recovery_timeout, check=False)
        if proc.returncode or not os.path.isfile(synthetic_path) or os.path.getsize(synthetic_path) <= 1024:
            raise RuntimeError("Не удалось создать служебное audio-only видео: " + (proc.stderr or proc.stdout or str(proc.returncode))[-800:])
        validate_video_file(synthetic_path)
        cap = cv2.VideoCapture(synthetic_path)
        try:
            if not cap.isOpened():
                raise RuntimeError("OpenCV не смог открыть служебное видео.")
            ok, _frame = cap.read()
            if not ok:
                raise RuntimeError("OpenCV не смог прочитать первый кадр служебного видео.")
        finally:
            cap.release()
        note = (
            "Видеопоток не удалось восстановить; продолжение в audio-only режиме. "
            "Whisper и сводка работают по аудио; VLM, OCR и анализ визуальных сцен отключены. "
            "Чёрная дорожка — техническая временная копия для синхронизации. "
            "Исходник не изменён. " + str(prior_error)[:250]
        )
        success = True
        print("⚠️ [Audio-only fallback] " + note)
        return synthetic_path, note
    finally:
        try:
            os.remove(audio_path)
        except OSError:
            # The temporary extracted audio is removed again by the next cleanup pass.
            pass
        if not success:
            try:
                os.remove(synthetic_path)
            except OSError:
                # Keep the original audio-extraction error if temp-file cleanup also fails.
                pass
def _vce_ensure_opencv_compatible_with_recovery(video_path, *, allow_audio_only_fallback=True):
    """Return (usable_path, audio_only_fallback, note), degrading gracefully if possible."""
    import os
    from pathlib import Path
    prepared = None
    initial_error = ""
    try:
        prepared = ensure_opencv_compatible_video(video_path)
        validate_video_file(prepared)
        return prepared, False, None
    except Exception as exc:
        if not _vce_is_recoverable_container_error(exc):
            if prepared and str(Path(prepared).resolve()) != str(Path(video_path).resolve()):
                try:
                    os.remove(prepared)
                except OSError:
                    # Keep the original validation failure if the recovery copy is locked.
                    pass
            raise
        initial_error = str(getattr(exc, "detail", None) or exc)
    if prepared and str(Path(prepared).resolve()) != str(Path(video_path).resolve()):
        try:
            os.remove(prepared)
        except OSError:
            # The source video remains untouched; continue with independent recovery.
            pass

    recovery_error = ""
    recovered = None
    compatible = None
    try:
        _duration, recovered, note = _vce_validate_video_with_remux(
            video_path, force_remux=True, prior_error=initial_error
        )
        if recovered:
            compatible = ensure_opencv_compatible_video(recovered)
            validate_video_file(compatible)
            if str(Path(compatible).resolve()) != str(Path(recovered).resolve()):
                try:
                    os.remove(recovered)
                except OSError:
                    # The verified compatible copy is already ready for analysis.
                    pass
            return compatible, False, note
    except Exception as exc:
        recovery_error = str(getattr(exc, "detail", None) or exc)
        for candidate in (compatible, recovered):
            if not candidate or not os.path.isfile(candidate):
                continue
            try:
                if Path(candidate).resolve() != Path(video_path).resolve() and not os.path.samefile(candidate, video_path):
                    os.remove(candidate)
            except OSError:
                # Preserve recovery diagnostics; stale temp files are removed at startup.
                pass

    if not allow_audio_only_fallback:
        raise HTTPException(status_code=400, detail=(
            "Не удалось восстановить видеопоток. Распознавание звука отключено, "
            "поэтому продолжение только по аудио не выполнялось. Исходный файл не изменён."
        ))

    synthetic = None
    compatible = None
    try:
        synthetic, audio_note = _vce_build_audio_only_video(
            video_path, prior_error=(initial_error + " " + recovery_error)
        )
        compatible = ensure_opencv_compatible_video(synthetic)
        validate_video_file(compatible)
        if str(Path(compatible).resolve()) != str(Path(synthetic).resolve()):
            try:
                os.remove(synthetic)
            except OSError:
                # The compatible copy is usable; cleanup failure must not discard it.
                pass
        return compatible, True, audio_note
    except Exception as exc:
        for candidate in (compatible, synthetic):
            if candidate and os.path.exists(candidate) and str(Path(candidate).resolve()) != str(Path(video_path).resolve()):
                try:
                    os.remove(candidate)
                except OSError:
                    # Preserve the audio-only fallback error; startup cleanup handles leftovers.
                    pass
        audio_error = str(getattr(exc, "detail", None) or exc)
        raise HTTPException(status_code=400, detail=(
            "Не удалось прочитать видеопоток. VCE попробовал remux/перекодирование, затем audio-only fallback, "
            "но FFmpeg не смог продолжить. Исходный файл не изменён. Ошибка preflight: " +
            initial_error[:400] + ". Ошибка recovery: " + recovery_error[:600] +
            ". Ошибка извлечения аудио: " + audio_error[:600] +
            ". Если скачивание/экспорт оборваны, скачайте или экспортируйте видео заново."
        ))

@app.post("/api/v1/analyze")
async def analyze_video(
    video_file: Union[UploadFile, str, None] = File(
        None, description="Optional local video file"
    ),
    local_video_token: str = Form("", description="Внутренний токен видео, выбранного в системном диалоге macOS"),
    video_url: str = Form(
        "", description="YouTube or direct URL (leave empty when uploading a file)"
    ),

    visual_user_prompt: str = Form(
        str(setting("visual_user_prompt", "Describe only what is visibly supported by the video frames.")),
        max_length=1000,
        description=(
            "Optional visual-analysis instructions, such as style or details to emphasize. "
            "Leave empty to use the default behavior."
        ),
    ),

    summary_user_prompt: str = Form(
        str(setting("summary_user_prompt", "Write a clear summary of the video.")),
        max_length=2000,
        description=(
            "Optional global-summary instructions, such as tone or level of detail. "
            "Leave empty to use the default behavior."
        ),
    ),

    vlm_model: str = Form(
        str(setting("vlm_model", ACTIVE_DEFAULT_VLM)),
        description="VLM model",
    ),
    whisper_model: str = Form(
        str(setting("whisper_model", DEFAULT_WHISPER_MODEL)),
        description="Whisper model",
    ),

    llama_cpp_vlm_context: int = Form(
        int(setting("llama_cpp_vlm_context", 8192)),
        ge=4096,
        le=65536,
        description="Контекст llama.cpp для VLM в токенах",
    ),
    ram_mode: str = Form(str(setting("ram_mode", "ram-")), description="ram- освобождает модели после этапа; ram+ сохраняет кэш"),

    whisper_acceleration: bool = Form(
        bool(setting("whisper_acceleration", True)),
        description="Ускорение Whisper: MPS на Apple Silicon / CUDA при наличии; выключите для CPU",
    ),

    response_format: Literal["json", "text"] = Form(
        str(setting("response_format", "json")), description="Response format"
    ),

    vlm_resolution: int = Form(
        int(setting("vlm_resolution", 1280)), ge=128, le=2048, description="VLM image resolution"
    ),
    scene_threshold: float = Form(
        float(setting("scene_threshold", 0.15)), ge=0.01, le=1.0, description="Scene-change threshold"
    ),
    min_scene_duration: float = Form(
        float(setting("min_scene_duration", 1.5)), ge=0.5, le=60.0, description="Minimum scene duration (seconds)"
    ),
    max_scene_duration: float = Form(
        float(setting("max_scene_duration", 20)), ge=5.0, le=300.0, description="Maximum scene duration (seconds)"
    ),

    keyframes_per_scene: int = Form(
        int(setting("keyframes_per_scene", 2)),
        ge=1,
        le=5,
        description="Keyframes per scene (1–5); 1 is faster.",
    ),

    vlm_max_tokens_scene: int = Form(
        int(setting("vlm_max_tokens_scene", 1024)),
        ge=16,
        le=1024,
        description="Maximum VLM tokens generated per scene (default: 1024).",
    ),
    vlm_max_tokens_summary: int = Form(
        int(setting("vlm_max_tokens_summary", 2048)),
        ge=16,
        le=2048,
        description="Maximum VLM tokens generated for the global summary (default: 2048).",
    ),

    skip_audio: bool = Form(bool(setting("skip_audio", False))),
    skip_visual: bool = Form(bool(setting("skip_visual", False))),
    generate_txt: bool = Form(bool(setting("generate_txt", True))),
    generate_json: bool = Form(bool(setting("generate_json", True))),
    job_id: str = Form("", description="Внутренний ID задания для кнопки остановки"),
    word_timestamps: bool = Form(
        bool(setting("word_timestamps", True)),
        description="Временные метки отдельных слов Whisper для привязки речи к сценам",
    ),
    recognition_languages_json: str = Form("", description="JSON-массив разрешённых языков распознавания"),

    enable_audio_features: bool = Form(
        bool(setting("enable_audio_features", True)), description="Calculate audio features for each scene (default: enabled)"
    ),
    enable_apple_ocr: bool = Form(
        bool(setting("enable_apple_ocr", True)), description="Extract keyframe text with Apple Vision OCR and provide it to the VLM"
    ),
    generate_summary: bool = Form(
        bool(setting("generate_summary", True)), description="Generate a global video summary (default: enabled)"
    ),
    text_llm_enabled: bool = Form(bool(setting("text_llm_enabled", True))),
    text_llm_model: str = Form(str(setting("text_llm_model", TEXT_LLM_DEFAULT_MODEL))),
    text_llm_max_tokens: int = Form(int(setting("text_llm_max_tokens", TEXT_LLM_DEFAULT_MAX_TOKENS)), ge=1024, le=8192),
    analysis_mode: str = Form(str(setting("analysis_mode", "full")), description="full | whisper_ocr | ocr_only"),
    enable_stage_timing: bool = Form(bool(setting("enable_stage_timing", False)), description="Добавлять подробные тайминги этапов в JSON-ответ"),
    enable_adaptive_keyframes: bool = Form(
        bool(setting("enable_adaptive_keyframes", False)), description="Адаптивно уменьшать число кадров на коротких сценах"
    ),
    enable_ocr_cache: bool = Form(bool(setting("enable_ocr_cache", False)), description="Кэшировать OCR для повторяющихся кадров"),
    runtime_profile: str = Form(str(setting("runtime_profile", "")), description="baseline_mps_sequential | mlx_parallel"),
    enable_mlx_whisper: Optional[bool] = Form(None, description="Устаревший API-флаг; если передан, должен совпадать с runtime_profile"),
    enable_fast_scene_detection: bool = Form(
        bool(setting("enable_fast_scene_detection", False)), description="Ускоренная детекция сцен с выборкой 1 кадр/сек; может пропустить короткие переходы"
    ),
    enable_ffmpeg_ocr: Optional[bool] = Form(None, deprecated=True, description="Устаревший флаг: дополнительный OCR удалён; true не поддерживается."),
):
    if enable_ffmpeg_ocr is True:
        raise HTTPException(422, "Дополнительный OCR удалён. Для новых анализов выберите Apple Vision.")
    requested_runtime_profile = str(runtime_profile or "").strip().lower()
    if requested_runtime_profile:
        runtime_profile = requested_runtime_profile
    else:
        runtime_profile = _vce_normalize_runtime_profile()
    try:
        runtime_profile = _vce_normalize_runtime_profile(runtime_profile)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    # Accept the legacy flag only when it agrees with the canonical runtime profile.
    _vce_validate_legacy_mlx_whisper_flag(enable_mlx_whisper, runtime_profile)
    if runtime_profile == VCE_RUNTIME_PROFILE_BASELINE:
        print("[VCE execution] baseline_mps_sequential: PyTorch Whisper/MPS (CPU fallback) -> MLX/Metal VLM -> MLX/Metal Text LLM", flush=True)
    else:
        print("[VCE execution] mlx_parallel: MLX Whisper/CPU overlaps MLX/Metal VLM; Text LLM remains MLX/Metal", flush=True)

    try:
        recognition_languages = _vce_normalize_recognition_languages(
            recognition_languages_json if recognition_languages_json.strip() else setting("recognition_languages", _VCE_DEFAULT_RECOGNITION_LANGUAGES)
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    analysis_mode = (analysis_mode or "full").strip().lower()
    ram_mode = str(ram_mode or "ram-").strip().lower()
    if ram_mode not in {"ram-", "ram+"}:
        raise HTTPException(422, "Недопустимый профиль памяти")
    if analysis_mode not in {"full", "whisper_ocr", "ocr_only"}:
        raise HTTPException(422, "Недопустимый сценарий анализа")
    if analysis_mode in {"whisper_ocr", "ocr_only"}:
        skip_visual = True
    if analysis_mode == "ocr_only":
        skip_audio = True
    # Important: only this flag controls Qwen3-VL. The separate Qwen3.5 text post-processing
    # stage is intentionally untouched and can still build a coherent report from ASR + OCR.
    run_vlm = (analysis_mode == "full") and (not skip_visual)

    if isinstance(video_file, str):
        video_file = None

    if not video_file and not video_url.strip() and not local_video_token.strip():
        raise HTTPException(
            400, "Provide a video file, a selected local video, or a URL."
        )

    job_id = (job_id or "").strip() or f"api_{time.time_ns()}"
    cancel_event = CANCEL_EVENTS.setdefault(job_id, threading.Event())
    request_start_time = time.time()
    inference_backend = _vce_normalize_inference_backend()
    if inference_backend == VCE_INFERENCE_BACKEND_LLAMA_CPP:
        text_llm_model = str(setting("llama_cpp_text_llm_model", DEFAULT_TEXT_LLM_MODEL_GGUF))
    _vce_text_llm_model_cached = True
    if text_llm_enabled:
        if inference_backend == VCE_INFERENCE_BACKEND_LLAMA_CPP:
            _vce_text_llm_model_cached = Path(text_llm_model).expanduser().is_file()
        else:
            try:
                from huggingface_hub import snapshot_download
                snapshot_download(repo_id=text_llm_model, local_files_only=True)
                _vce_text_llm_model_cached = True
            except Exception:
                _vce_text_llm_model_cached = False
    set_job_progress(job_id, "starting", 1, "Задание принято; готовим видео", stage_index=1, stage_count=6, model_cached=_vce_text_llm_model_cached)

    whisper_infer_time = 0.0
    vlm_infer_time = 0.0
    ocr_infer_time = 0.0
    whisper_load_time = 0.0
    _vce_whisper_started_at = None
    _vce_whisper_finished_at = None
    _vce_vlm_scene_started_at = None
    _vce_vlm_scene_finished_at = None

    global vlm_engine
    target_whisper = whisper_model
    whisper_device = resolve_whisper_device(whisper_acceleration, runtime_profile)
    whisper_backend = (
        "mlx-whisper" if runtime_profile == VCE_RUNTIME_PROFILE_MLX_PARALLEL else "openai-whisper"
    )
    target_vlm = (
        str(setting("llama_cpp_vlm_model", DEFAULT_VLM_MODEL_GGUF))
        if inference_backend == VCE_INFERENCE_BACKEND_LLAMA_CPP
        else vlm_model
    )
    temp_path = None
    cap = None
    owns_temp_path = False
    output_directory = Path.home() / "Downloads" if VCE_EMBEDDED_LOCAL else Path.cwd()
    if VCE_EMBEDDED_LOCAL:
        output_directory.mkdir(parents=True, exist_ok=True)
    source_name = "Unknown"
    _vce_diagnostic_tokens = (
        (VCE_BACKEND_DIAGNOSTICS, VCE_BACKEND_DIAGNOSTICS.set({})),
        (VCE_MLX_RUNTIME_DIAGNOSTICS, VCE_MLX_RUNTIME_DIAGNOSTICS.set({})),
        (VCE_TEXT_LLM_GENERATION_DIAGNOSTICS, VCE_TEXT_LLM_GENERATION_DIAGNOSTICS.set({})),
    )

    try:
        if cancel_event.is_set():
            raise HTTPException(status_code=409, detail="Распознавание остановлено пользователем")
        if local_video_token.strip():
            selected_path = LOCAL_VIDEO_SELECTIONS.pop(local_video_token.strip(), None)
            if not selected_path:
                raise HTTPException(400, "Токен локального видео недействителен или уже использован. Выберите видео повторно.")
            original_path = Path(selected_path).expanduser().resolve()
            if not original_path.is_file():
                raise HTTPException(404, f"Исходный видеофайл не найден: {original_path.name}")
            if original_path.suffix.lower() not in ALLOWED_EXTENSIONS:
                raise HTTPException(400, f"Неподдерживаемое расширение: {original_path.suffix}")
            source_name = original_path.name
            temp_path = str(original_path)
            output_directory = original_path.parent
        elif video_url.strip():
            output_directory = Path.home() / "Downloads"
            output_directory.mkdir(parents=True, exist_ok=True)
            owns_temp_path = True
            source_name = video_url
            clean_title = sanitize_filename(video_url)
            try:
                download_max_dimension = _vce_auto_download_dimension(
                    vlm_resolution=vlm_resolution,
                    analysis_mode=analysis_mode,
                    skip_visual=skip_visual,
                    enable_apple_ocr=enable_apple_ocr,
                )
                print("[VCE URL] yt-dlp source raster cap: " + str(download_max_dimension) + "px; "
                      + "mode=" + str(analysis_mode) + ", VLM=" + str(vlm_resolution)
                      + ", Apple OCR=" + str(enable_apple_ocr))
                def _vce_url_download_progress(download_status):
                    if cancel_event.is_set():
                        # Internal sentinel consumed below; not a public environment setting.
                        raise yt_dlp.utils.DownloadError("VCE_CANCELLED_BY_USER")
                    if not isinstance(download_status, dict):
                        return
                    if download_status.get("status") == "downloading":
                        downloaded = max(0, int(download_status.get("downloaded_bytes") or 0))
                        total = download_status.get("total_bytes") or download_status.get("total_bytes_estimate")
                        if total:
                            fraction = max(0.0, min(1.0, downloaded / max(1, int(total))))
                            set_job_progress(job_id, "download_video", 1.5 + fraction * 0.5,
                                f"yt-dlp: скачивание видео · {fraction * 100:.0f}%",
                                downloaded_bytes=downloaded, total_bytes=int(total))
                        else:
                            set_job_progress(job_id, "download_video", None, "yt-dlp: скачивание видео…", indeterminate=True)
                try:
                    temp_path = await asyncio.to_thread(
                        download_video_from_url,
                        video_url,
                        f"temp_{int(time.time())}_{clean_title}.%(ext)s",
                        download_max_dimension,
                        _vce_url_download_progress,
                    )
                except yt_dlp.utils.DownloadError as download_error:
                    if cancel_event.is_set() or 'VCE_CANCELLED_BY_USER' in str(download_error):
                        raise HTTPException(409, detail="Распознавание остановлено пользователем")
                    raise HTTPException(400, detail="Не удалось скачать видео: " + str(download_error)[:700])
            except ValueError as ve:
                raise HTTPException(400, str(ve))
        elif video_file:
            owns_temp_path = True
            ext = Path(video_file.filename).suffix.lower()
            if ext not in ALLOWED_EXTENSIONS:
                raise HTTPException(400, f"Extension interdite: {ext}")
            source_name = video_file.filename
            clean_name = sanitize_filename(video_file.filename)
            temp_path = os.path.abspath(f"temp_{int(time.time())}_{clean_name}")
            with open(temp_path, "wb") as buffer:
                shutil.copyfileobj(video_file.file, buffer)

        audio_track_available, audio_probe_message = _vce_probe_audio_stream(temp_path)
        audio_auto_skipped = False
        if audio_track_available is False and not skip_audio:
            skip_audio = True
            audio_auto_skipped = True
            print("⚠️ [Audio] Аудиопоток отсутствует; продолжим анализ видео без Whisper.")
        elif audio_track_available is None:
            print("ℹ️ [Audio] " + audio_probe_message)

        original_input_path = str(Path(temp_path).expanduser().resolve())
        temp_path = original_input_path
        original_owned = owns_temp_path
        original_stat = source_snapshot(original_input_path)
        prepared_path, _vce_audio_only_fallback, _vce_media_recovery_note = await asyncio.to_thread(
            _vce_ensure_opencv_compatible_with_recovery,
            original_input_path,
            allow_audio_only_fallback=not skip_audio,
        )
        if Path(prepared_path).expanduser().resolve() != Path(original_input_path).resolve():
            # Original stays available for paired source presentation readers.
            temp_path = prepared_path
            owns_temp_path = True
        else:
            temp_path = prepared_path
        if _vce_audio_only_fallback:
            _vce_media_recovery_note = _vce_media_recovery_note or "Продолжение в audio-only режиме."
            skip_visual = True
            run_vlm = False
            enable_apple_ocr = False
            analysis_mode = "audio_only_fallback"
            print("⚠️ [Media fallback] " + _vce_media_recovery_note)
        if runtime_profile == VCE_RUNTIME_PROFILE_MLX_PARALLEL and not skip_audio:
            _vce_validate_mlx_whisper_model(target_whisper)
        video_duration, _vce_recovered_video_path, _vce_recovery_note = _vce_validate_video_with_remux(temp_path)
        if _vce_recovered_video_path:
            _vce_original_temp_path = temp_path
            if (_vce_original_temp_path != original_input_path
                    and locals().get("owns_temp_path", False) and os.path.exists(_vce_original_temp_path)):
                try:
                    os.remove(_vce_original_temp_path)
                except OSError:
                    # Recovery can continue from the new copy even if the old temp file is locked.
                    pass
            temp_path = _vce_recovered_video_path
            owns_temp_path = True
            print("⚠️ [MP4 recovery] " + str(_vce_recovery_note or "Используется восстановленная временная копия."))
        set_job_progress(job_id, "validated", 3, "Файл проверен; определяем сцены", stage_index=1, stage_count=6)
        original_timeline = await asyncio.to_thread(
            _vce_video_timeline, original_input_path, audio_only=_vce_audio_only_fallback)
        if original_timeline.get("source_snapshot") != original_stat:
            raise VideoTimelineError("packet_source_changed", "Original media changed during preparation")
        presentation = original_timeline["presentation_source"]
        source_presentation = (original_input_path, original_timeline)
        audio_holder = None
        audio_prepare_task = None
        audio_context = None
        audio_wav = None
        observed_audio = None
        audio_samples = 0
        audio_packet_end = None
        audio_timeline = {}
        def _vce_timeline_cancel():
            if cancel_event.is_set():
                raise HTTPException(status_code=409, detail="Распознавание остановлено пользователем")
        # Existing ordinal zero default; optional selected track is not yet
        # exposed by standalone UI. One ordinary model call on owned WAV.
        if not presentation.audio_ticks and not skip_audio:
            # Same established no-audio behavior, now positively observed.
            skip_audio = True
            audio_track_available = False
            audio_auto_skipped = True
        if not skip_audio:
            audio_context = clocked_audio(_vce_which_binary("ffmpeg"), original_input_path,
                                          presentation, ordinal=0, check_cancelled=_vce_timeline_cancel,
                                          expected_snapshot=original_stat,ffprobe=_vce_which_binary("ffprobe"),
                                          metadata_timeout=_vce_bounded_timeout_seconds("ffprobe_timeout",45,5,300))
            audio_prepare_task = asyncio.create_task(asyncio.to_thread(audio_context.__enter__))
            audio_wav, observed_audio, audio_samples, audio_packet_end = await asyncio.shield(audio_prepare_task)
            audio_holder = audio_context

        start_process = time.time()
        final_segments: List[Dict[str, Any]] = []
        global_summary_text = ""

        set_job_progress(job_id, "detect_scenes", None, "Определяем границы сцен", indeterminate=True, stage_index=1, stage_count=6)
        print("1️⃣ Detecting scenes...")
        scene_detection_started = time.perf_counter()
        apple_ocr_seconds = 0.0
        anchors, witnesses, indices = [], [], []
        decoder_anchor = presentation_witness = exact_index = None
        audio_end = float(audio_packet_end if audio_packet_end is not None else Fraction(audio_samples,16000)) if observed_audio is not None else 0.0
        if _vce_audio_only_fallback or original_timeline.get("video_unavailable"):
            # Never label synthetic fallback pixels as an original scene.
            scenes_raw = []
        else:
            scenes_raw = await asyncio.to_thread(
                _vce_detect_scenes_fast if enable_fast_scene_detection else detect_scenes,
                temp_path, threshold=scene_threshold, min_duration=min_scene_duration,
                max_duration=max_scene_duration, source_presentation=source_presentation,
                decoder_anchor_out=anchors, presentation_witness_out=witnesses,
                source_index_out=indices, on_frame=_vce_timeline_cancel,
            )
            decoder_anchor = anchors[0] if anchors else None
            presentation_witness = witnesses[0] if witnesses else None
            exact_index = indices[0] if indices else None
        visual_end = scenes_raw[-1]["end"] if scenes_raw else 0.0
        if visual_end < audio_end:
            if not np.isfinite(max_scene_duration) or max_scene_duration<=0:
                raise ValueError("Invalid existing scene grouping duration")
            start = visual_end
            while start < audio_end:
                stop = min(audio_end, start + max_scene_duration)
                scenes_raw.append({"start":start,"end":stop,"audio_only":True})
                start = stop
        video_duration = max(visual_end,audio_end)
        scene_detection_seconds = time.perf_counter() - scene_detection_started
        set_job_progress(job_id, "scenes_detected", 9, f"Найдено сцен: {len(scenes_raw)}", stage_index=1, stage_count=6, scene_total=len(scenes_raw))
        if cancel_event.is_set():
            raise HTTPException(status_code=409, detail="Распознавание остановлено пользователем")

        whisper_segments: List[Dict[str, Any]] = []
        if skip_audio and skip_visual and not enable_apple_ocr:

            for idx, scene in enumerate(scenes_raw):
                if cancel_event.is_set():
                    raise HTTPException(status_code=409, detail="Распознавание остановлено пользователем")
                final_segments.append(
                    {
                        "scene_id": idx + 1,
                        "start": scene["start"],
                        "end": scene["end"],
                        "audio_transcript": "",
                        "audio_features": {},
                        "visual_description": "",
                        "ocr_text": "",
                        "visual_tags": {},
                        "emotion": {},
                    }
                )
        else:
            async with gpu_lock:
                print("🔒 GPU Lock acquis.")

                _vce_whisper_task = None
                whisper_audio_error = None
                _vce_whisper_model = None

                async def _vce_run_whisper_cpu_stage() -> List[Dict[str, Any]]:
                    nonlocal whisper_load_time, whisper_infer_time, audio_timeline
                    nonlocal _vce_whisper_started_at, _vce_whisper_finished_at
                    _vce_whisper_started_at = time.perf_counter()
                    cache_key = _vce_whisper_cache_key(
                        target_whisper, runtime_profile, whisper_acceleration
                    )
                    if runtime_profile == VCE_RUNTIME_PROFILE_MLX_PARALLEL:
                        stage_label = "MLX Whisper/CPU: распознаём речь параллельно с MLX/Metal VLM"
                    else:
                        stage_label = f"PyTorch Whisper/{whisper_device}: распознаём речь до VLM (последовательно)"
                    try:
                        set_job_progress(
                            job_id, "whisper", None, stage_label,
                            indeterminate=True, stage_index=2, stage_count=6,
                        )
                        print(
                            f"[VCE Whisper] backend={whisper_backend} device={whisper_device} "
                            f"profile={runtime_profile}; starting ASR."
                        )
                        if ram_mode == "ram+":
                            if cache_key in WHISPER_CACHE:
                                w_model = WHISPER_CACHE[cache_key]
                                whisper_load_time = 0.0
                                print(f"Whisper '{target_whisper}' reused from {runtime_profile} cache.")
                            else:
                                t0 = time.time()
                                w_model = await asyncio.to_thread(
                                    load_whisper_model,
                                    target_whisper,
                                    acceleration_enabled=whisper_acceleration,
                                    runtime_profile=runtime_profile,
                                )
                                WHISPER_CACHE[cache_key] = w_model
                                whisper_load_time = time.time() - t0
                        else:
                            t0 = time.time()
                            w_model = await asyncio.to_thread(
                                load_whisper_model,
                                target_whisper,
                                acceleration_enabled=whisper_acceleration,
                                runtime_profile=runtime_profile,
                            )
                            whisper_load_time = time.time() - t0

                        t_infer_start = time.perf_counter()
                        audio_res = await asyncio.to_thread(
                            w_model.transcribe,
                            str(audio_wav),
                            word_timestamps=word_timestamps,
                            condition_on_previous_text=False,
                            temperature=0.0,
                            compression_ratio_threshold=1.8,
                        )
                        whisper_infer_time = time.perf_counter() - t_infer_start
                        result, audio_timeline = accept_audio_segments(
                            audio_res.get("segments", []) or [], observed_audio, audio_samples, audio_packet_end)
                        set_job_progress(
                            job_id, "whisper_done", 25,
                            f"Whisper завершён: фрагментов речи {len(result)}",
                            stage_index=2, stage_count=6, transcript_segments=len(result),
                        )
                        print(
                            f"[VCE Whisper] backend={whisper_backend} device={whisper_device} "
                            f"inference={whisper_infer_time:.2f}s"
                        )
                        if ram_mode == "ram-":
                            if hasattr(w_model, "release"):
                                # MLX Whisper owns a private model cache; release it before dropping the adapter.
                                await asyncio.to_thread(w_model.release)
                            else:
                                # PyTorch Whisper/MPS has no .release(); synchronize before dropping references.
                                try:
                                    if str(getattr(w_model, "device", "")).startswith("mps"):
                                        await asyncio.to_thread(torch.mps.synchronize)
                                except Exception as exc:
                                    print(f"[VCE Whisper] MPS synchronize before release failed: {exc}", flush=True)
                            del w_model
                            await asyncio.to_thread(
                                release_accelerator_memory,
                                f"after Whisper unload ({whisper_backend}/{whisper_device})",
                            )
                        return result
                    finally:
                        _vce_whisper_finished_at = time.perf_counter()

                if not skip_audio:
                    if runtime_profile == VCE_RUNTIME_PROFILE_MLX_PARALLEL:
                        _vce_whisper_task = asyncio.create_task(_vce_run_whisper_cpu_stage())
                    else:
                        # Reproducible baseline: complete PyTorch Whisper/MPS before VLM touches Metal.
                        whisper_segments = await _vce_run_whisper_cpu_stage()

                if run_vlm:
                    release_accelerator_memory('before VLM load')
                    set_job_progress(job_id, "load_vlm", None, "Загружаем визуальную модель Qwen3-VL", indeterminate=True, stage_index=3, stage_count=6)
                    t0 = time.time()
                    if inference_backend == VCE_INFERENCE_BACKEND_LLAMA_CPP and not isinstance(vlm_engine, LlamaCppEngine):
                        if vlm_engine is not None:
                            vlm_engine.unload_model()
                        vlm_engine = LlamaCppEngine()
                    elif inference_backend == VCE_INFERENCE_BACKEND_MLX and platform.system() == "Darwin" and not isinstance(vlm_engine, MLXEngine):
                        if vlm_engine is not None:
                            vlm_engine.unload_model()
                        vlm_engine = MLXEngine()
                    if inference_backend == VCE_INFERENCE_BACKEND_LLAMA_CPP:
                        await _vce_backend_run(vlm_engine.load_model, target_vlm, llama_cpp_vlm_context)
                    else:
                        await _vce_mlx_run(vlm_engine.load_model, target_vlm)
                    t1 = time.time()
                    vlm_load_time = vlm_engine.last_load_time or (t1 - t0)
                else:
                    vlm_load_time = 0.0

                set_job_progress(job_id, "scene_analysis", None, "Начинаем OCR и визуальный анализ сцен", indeterminate=True, stage_index=4, stage_count=6)
                def _vce_open_presentation_reader():
                    return TimestampVideoReader(temp_path, exact_index,
                        source_presentation=source_presentation, decoder_anchor=decoder_anchor,
                        presentation_witness=presentation_witness)
                cap = _vce_open_presentation_reader() if (run_vlm or enable_apple_ocr) else None

                _vce_vlm_scene_started_at = time.perf_counter()
                first_frame_img = None
                if cap is not None:
                    first_display = scenes_raw[0].get("first_display_pts", original_timeline["offset"]) if scenes_raw else original_timeline["offset"]
                    first_item = cap.read_at(float(first_display))
                    if first_item is not None:
                        f_frame = resize_keep_aspect(first_item[1], vlm_resolution)
                        first_frame_img = Image.fromarray(cv2.cvtColor(f_frame, cv2.COLOR_BGR2RGB))

                _vce_frame_prefetch_queue = None
                _vce_frame_prefetch_stop = None
                _vce_frame_prefetch_thread = None
                _vce_frame_prefetch_stats = {"worker_seconds": 0.0, "wait_seconds": 0.0, "fallback_count": 0}
                _vce_ocr_s_selection = None
                _vce_ocr_s_report = {"mode": "not_requested"}
                if run_vlm and platform.system() == "Darwin":
                    from vce_core import ocr_s
                    if ocr_s.MODEL.is_file() and os.environ.get("VCE_DISABLE_OCR_S") != "1":
                        def _vce_ocr_s_input():
                            reader = _vce_open_presentation_reader()
                            try:
                                for scene_index, item in enumerate(scenes_raw):
                                    limit = _vce_adaptive_keyframe_limit(item, keyframes_per_scene) if enable_adaptive_keyframes else keyframes_per_scene
                                    yield scene_index, sample_keyframes_for_scene(reader, item, base_res=vlm_resolution, max_frames=limit)
                            finally:
                                reader.release()
                        set_job_progress(job_id, "scene_analysis", None, "OCR-S: отбор кадров для VLM", indeterminate=True, stage_index=4, stage_count=6)
                        try:
                            _vce_ocr_s_selection, _vce_ocr_s_report = await asyncio.to_thread(
                                ocr_s.select_video, _vce_ocr_s_input(), cancel_event)
                            first_frame_img = None  # Summary may reuse the first selected image, not bypass the gate.
                        except InterruptedError:
                            raise HTTPException(status_code=409, detail="Распознавание остановлено пользователем")
                        except Exception as exc:
                            _vce_ocr_s_report = {"mode": "baseline_fallback", "reason": type(exc).__name__}
                            print(f"[OCR-S] Сохранён обычный маршрут: {type(exc).__name__}", flush=True)
                if not skip_visual and run_vlm and _vce_prefetch_available():
                    (
                        _vce_frame_prefetch_queue,
                        _vce_frame_prefetch_stop,
                        _vce_frame_prefetch_thread,
                        _vce_frame_prefetch_stats,
                    ) = _vce_start_bounded_keyframe_prefetch(
                        temp_path,
                        scenes_raw,
                        base_res=vlm_resolution,
                        max_frames=keyframes_per_scene,
                        max_frames_by_scene=[
                            _vce_adaptive_keyframe_limit(s, keyframes_per_scene) if enable_adaptive_keyframes else keyframes_per_scene for s in scenes_raw
                        ],
                        queue_size=1, source_presentation=source_presentation,
                        decoder_anchor=decoder_anchor, presentation_witness=presentation_witness, exact_index=exact_index,
                    )

                for idx, scene in enumerate(scenes_raw):
                    if _vce_whisper_task is not None and _vce_whisper_task.done():
                        whisper_segments = _vce_whisper_task.result()
                    if cancel_event.is_set():
                        raise HTTPException(status_code=409, detail="Распознавание остановлено пользователем")
                    _ui_scene_total = max(1, len(scenes_raw))
                    set_job_progress(
                        job_id,
                        "scene_analysis",
                        None,
                        f"OCR + Qwen3-VL: анализ сцены {idx + 1}/{len(scenes_raw)}",
                        indeterminate=True,
                        stage_index=4,
                        stage_count=6,
                        scene_index=idx + 1,
                        scene_total=len(scenes_raw),
                    )
                    scene_id = idx + 1
                    start_s = scene["start"]
                    end_s = scene["end"]

                    audio_text = transcript_for_scene(scene, whisper_segments) if not skip_audio and whisper_segments else ""

                    audio_features = {}
                    if (
                        not skip_audio
                        and whisper_segments
                        and enable_audio_features
                    ):
                        audio_features = compute_audio_features_for_scene(
                            scene, whisper_segments
                        )

                    visual_description = ""
                    scene_ocr_text = ""
                    visual_tags: Dict[str, Any] = {}
                    emotion_info_scene: Dict[str, Any] = {}
                    visual_memory_recovery = {}

                    if run_vlm or enable_apple_ocr:
                        effective_keyframes = _vce_adaptive_keyframe_limit(scene, keyframes_per_scene) if enable_adaptive_keyframes else keyframes_per_scene
                        if _vce_frame_prefetch_queue is not None:
                            _vce_pf_wait_started = time.perf_counter()
                            _vce_pf_scene_index, _vce_pf_keyframes, _vce_pf_error = await _vce_wait_for_prefetch(
                                _vce_frame_prefetch_queue, cancel_event, _vce_frame_prefetch_stop,
                            )
                            _vce_frame_prefetch_stats["wait_seconds"] += time.perf_counter() - _vce_pf_wait_started
                            if _vce_pf_scene_index is None:
                                # Producer ended early; fall back synchronously for this and subsequent scenes.
                                _vce_frame_prefetch_stats["fallback_count"] += 1
                                _vce_frame_prefetch_queue = None
                                keyframes = sample_keyframes_for_scene(
                                    cap,
                                    scene,
                                    base_res=vlm_resolution,
                                    max_frames=effective_keyframes,
                                )
                            elif _vce_pf_scene_index != idx:
                                _vce_frame_prefetch_stats["fallback_count"] += 1
                                print("⚠️ [Frame prefetch] Порядок очереди не совпал; отключаем prefetch и читаем синхронно.")
                                _vce_frame_prefetch_queue = None
                                if _vce_frame_prefetch_stop is not None:
                                    _vce_frame_prefetch_stop.set()
                                keyframes = sample_keyframes_for_scene(
                                    cap,
                                    scene,
                                    base_res=vlm_resolution,
                                    max_frames=effective_keyframes,
                                )
                            elif _vce_pf_error is not None:
                                _vce_frame_prefetch_stats["fallback_count"] += 1
                                print("⚠️ [Frame prefetch] Синхронный fallback: " + str(_vce_pf_error)[:300])
                                keyframes = sample_keyframes_for_scene(
                                    cap,
                                    scene,
                                    base_res=vlm_resolution,
                                    max_frames=effective_keyframes,
                                )
                            else:
                                keyframes = _vce_pf_keyframes or []
                        else:
                                keyframes = sample_keyframes_for_scene(
                                    cap,
                                    scene,
                                    base_res=vlm_resolution,
                                    max_frames=effective_keyframes,
                                )

                        if keyframes:
                            selected_indices = None if _vce_ocr_s_selection is None else _vce_ocr_s_selection[idx]
                            images = [kf["image"] for i, kf in enumerate(keyframes)
                                      if selected_indices is None or i in selected_indices]
                            if selected_indices is not None and first_frame_img is None and images:
                                first_frame_img = images[0]

                            full_visual_prompt = BASE_VISUAL_PROMPT
                            if visual_user_prompt.strip():
                                full_visual_prompt += (
                                    "\n\nAdditional user instructions (follow them if possible):\n"
                                    + visual_user_prompt.strip()
                                )
                            full_visual_prompt += _vce_language_policy_prompt(recognition_languages)

                            if enable_apple_ocr:
                                t_ocr_start = time.time()
                                _vce_ocr_wall_start = time.perf_counter()
                                ocr_parts = []
                                for kf in keyframes:
                                    extracted = await asyncio.to_thread(
                                        (_vce_cached_apple_vision_ocr if enable_ocr_cache else apple_vision_ocr), kf.get("original_image", kf["image"]), recognition_languages
                                    )
                                    if cancel_event.is_set():
                                        raise HTTPException(status_code=409, detail="Распознавание остановлено пользователем")
                                    if extracted:
                                        ocr_parts.append(f"[Кадр {kf['time']:.2f} с]\n{extracted}")
                                scene_ocr_text = "\n\n".join(ocr_parts)
                                apple_ocr_seconds += time.perf_counter() - _vce_ocr_wall_start
                                ocr_infer_time += time.time() - t_ocr_start
                                if scene_ocr_text:
                                    full_visual_prompt += (
                                        "\n\nТЕКСТ, РАСПОЗНАННЫЙ APPLE VISION OCR (возможны ошибки):\n"
                                        + scene_ocr_text
                                        + "\n\nИспользуй OCR как подсказку для точного чтения подписей. "
                                        "Сверяй его с изображениями, не выдумывай отсутствующие надписи "
                                        "и отдельно описывай связи между блоками схемы."
                                    )

                            if audio_text.strip():
                                full_visual_prompt += (
                                    "\n\nСИНХРОНИЗИРОВАННАЯ РАСШИФРОВКА WHISPER (контекст речи, не визуальное доказательство):\n"
                                    + audio_text
                                    + "\n\nИспользуй речь для контекста темы, но описывай как визуальный факт только то, что подтверждается кадрами и OCR."
                                )
                            if run_vlm and images:
                                t_vlm_start = time.time()
                                if inference_backend == VCE_INFERENCE_BACKEND_LLAMA_CPP:
                                    raw = await _vce_backend_run(vlm_engine.describe_scene, images, full_visual_prompt, vlm_max_tokens_scene)
                                else:
                                    raw = await _vce_mlx_run(_vce_describe_scene_with_memory_fallback,
                                        vlm_engine,
                                        images,
                                        full_visual_prompt,
                                        vlm_max_tokens_scene,
                                        retry_metadata=visual_memory_recovery,
                                    )
                                t_vlm_end = time.time()
                                vlm_infer_time += t_vlm_end - t_vlm_start
                                if cancel_event.is_set():
                                    raise HTTPException(status_code=409, detail="Распознавание остановлено пользователем")

                                data = safe_json_parse(raw)
                                if isinstance(data, dict) and data.get("_vce_memory_fallback"):
                                    run_vlm = False
                                    print("🛟 [VLM memory guard] VLM отключена до конца текущего видео; аудио и OCR продолжаются.")

                                if data and isinstance(data, dict) and "description" in data:
                                    visual_description = (data.get("description") or "").strip()
                                    tags = data.get("tags") or {}
                                    if isinstance(tags, dict):
                                        visual_tags = tags
                                    else:
                                        visual_tags = {}
                                else:
                                    visual_description = clean_raw_visual_text(raw)
                                    visual_tags = {}

                    final_segments.append(
                        {
                            "scene_id": scene_id,
                            "start": start_s,
                            "end": end_s,
                            "audio_transcript": audio_text,
                            "audio_features": audio_features,
                            "visual_description": visual_description,
                            "ocr_text": scene_ocr_text,
                            "visual_tags": visual_tags,
                            **({"vlm_memory_recovery": visual_memory_recovery} if visual_memory_recovery else {}),
                            "emotion": emotion_info_scene,
                        }
                    )
                    _ui_scene_pct = 30 + 45 * ((idx + 1) / max(1, len(scenes_raw)))
                    set_job_progress(
                        job_id,
                        "scene_analysis",
                        _ui_scene_pct,
                        f"Завершена сцена {idx + 1}/{len(scenes_raw)}",
                        stage_index=4,
                        stage_count=6,
                        scene_index=idx + 1,
                        scene_total=len(scenes_raw),
                    )

                # The VLM scene pass is finished; exclude remaining ASR wait time from its timing.
                _vce_vlm_scene_finished_at = time.perf_counter()

                if _vce_whisper_task is not None:
                    # This task returns a list of transcript segments, not a legacy 3-item tuple.
                    whisper_segments = await _vce_whisper_task
                    whisper_segments = whisper_segments or []
                    set_job_progress(
                        job_id, "whisper_done", 75,
                        f"Whisper завершён: фрагментов речи {len(whisper_segments)}",
                        stage_index=4, stage_count=6,
                        transcript_segments=len(whisper_segments),
                    )

                    # Attach the completed ASR transcript to each scene.
                    for _vce_scene_index, _vce_segment in enumerate(final_segments):
                        if _vce_scene_index >= len(scenes_raw):
                            break
                        _vce_scene = scenes_raw[_vce_scene_index]
                        _vce_audio_text = (
                            transcript_for_scene(_vce_scene, whisper_segments)
                            if not skip_audio and whisper_segments else ""
                        )
                        _vce_segment["audio_transcript"] = _vce_audio_text
                        if not skip_audio and whisper_segments and enable_audio_features:
                            _vce_segment["audio_features"] = compute_audio_features_for_scene(
                                _vce_scene, whisper_segments
                            )

                    if ram_mode == "ram-":
                        if "_vce_whisper_model" in locals():
                            del _vce_whisper_model
                        release_accelerator_memory("after concurrent Whisper inference")
                # Sequential baseline guarantees no Whisper/VLM overlap by scheduling.
                # Do not infer it from timestamps: report an explicit contractual zero.
                _vce_overlap_seconds = 0.0
                if runtime_profile == VCE_RUNTIME_PROFILE_MLX_PARALLEL and all(v is not None for v in (
                    _vce_whisper_started_at, _vce_whisper_finished_at,
                    _vce_vlm_scene_started_at, _vce_vlm_scene_finished_at,
                )):
                    _vce_overlap_seconds = max(
                        0.0,
                        min(_vce_whisper_finished_at, _vce_vlm_scene_finished_at)
                        - max(_vce_whisper_started_at, _vce_vlm_scene_started_at),
                    )
                if runtime_profile == VCE_RUNTIME_PROFILE_MLX_PARALLEL:
                    print(f"[VCE parallelism] MLX Whisper/CPU and MLX VLM/Metal overlap: {_vce_overlap_seconds:.2f}s")
                else:
                    print("[VCE parallelism] Disabled for baseline_mps_sequential; Whisper completed before VLM.")
                set_job_progress(job_id, "summary", None, "Формируем сводку по всем сценам", indeterminate=True, stage_index=5, stage_count=6)
                if generate_summary:
                    print("🧠 Generating global summary...")
                    context_lines = []
                    for s in final_segments:
                        parts = []
                        if s.get("audio_transcript"):
                            parts.append(f"Audio: {s['audio_transcript']}")
                        vt = s.get("visual_tags") or {}
                        if vt:
                            parts.append(
                                "Visuel: "
                                f"people={vt.get('people_count', '?')}, "
                                f"place={vt.get('place_type', '?')}, "
                                f"action={vt.get('main_action', '?')}, "
                                f"tone={vt.get('emotional_tone', '?')}, "
                                f"movement={vt.get('movement_level', '?')}"
                            )
                        elif s.get("visual_description"):
                            parts.append(f"Visual: {s['visual_description']}")
                        if s.get("ocr_text"):
                            ocr_for_summary = s["ocr_text"].replace("\n", " | ")[:500]
                            parts.append(f"On-screen text (Apple OCR): {ocr_for_summary}")

                        if parts:
                            context_lines.append(
                                f"- Scene {s['scene_id']} "
                                f"({s['start']:.1f}-{s['end']:.1f}s): "
                                + " | ".join(parts)
                            )

                    context_log = "\n".join(context_lines)

                    full_summary_prompt = (
                        "Here are notes about the scenes in a video.\n"
                        "For each scene, you have an audio description (what is said) "
                        "and visual context (gestures, location, atmosphere, and tone).\n\n"
                        f"{context_log}\n\n"
                        f"{BASE_SUMMARY_PROMPT}"
                    )

                    if summary_user_prompt.strip():
                        full_summary_prompt += (
                            "\n\nUser instructions (apply if possible):\n"
                            + summary_user_prompt.strip()
                        )
                    full_summary_prompt += _vce_language_policy_prompt(recognition_languages)

                    if run_vlm and first_frame_img is not None:
                        t_vlm_start = time.time()
                        if inference_backend == VCE_INFERENCE_BACKEND_LLAMA_CPP:
                            raw_summary = await _vce_backend_run(vlm_engine.describe_scene, [first_frame_img], full_summary_prompt, vlm_max_tokens_summary)
                        else:
                            raw_summary = await _vce_mlx_run(_vce_describe_scene_with_memory_fallback,
                                vlm_engine,
                                [first_frame_img],
                                full_summary_prompt,
                                vlm_max_tokens_summary,
                            )
                        t_vlm_end = time.time()
                        vlm_infer_time += t_vlm_end - t_vlm_start
                        if cancel_event.is_set():
                            raise HTTPException(status_code=409, detail="Распознавание остановлено пользователем")

                        data_sum = safe_json_parse(raw_summary)
                        if data_sum and isinstance(data_sum, dict) and (
                            "summary" in data_sum or "description" in data_sum
                        ):
                            global_summary_text = (
                                data_sum.get("summary")
                                or data_sum.get("description")
                                or ""
                            ).strip()
                        else:
                            global_summary_text = clean_raw_summary_text(raw_summary)
                    else:
                        global_summary_text = _vce_fallback_summary_excerpt(context_log)

                set_job_progress(job_id, "release_models", 81, "Освобождаем память и готовим результат", stage_index=5, stage_count=6)
                if cap is not None:
                    cap.release()
                print("🔓 GPU lock released.")

                if ram_mode == "ram-":
                    print("🧹 RAM- mode: unloading the VLM after processing.")
                    vlm_engine.unload_model()
                    release_accelerator_memory('after VLM unload')
                    gc.collect()

# TEXT_LLM_POSTPROCESS_STAGE
        text_llm_result = None
        text_llm_infer_time = 0.0
        text_llm_error = ""
        text_llm_raw_excerpt = ""
        text_llm_repair_raw_excerpt = ""
        text_llm_primary_parse_error = ""
        text_llm_repair_parse_error = ""
        text_llm_generation_diagnostics = {}
        text_llm_status = "disabled"
        if text_llm_enabled:
            text_llm_status = "failed"
            original_summary_for_text_llm = global_summary_text
            if "cancel_event" in locals() and cancel_event.is_set():
                raise HTTPException(status_code=409, detail="Распознавание остановлено пользователем")
            llm_started_at = time.time()
            _vce_text_llm_cache_state = {"checked": True, "cached": bool(_vce_text_llm_model_cached)}
            _vce_text_llm_phase_times = {
                "load_started": None,
                "load_seconds": 0.0,
                "generation_started": None,
                "generation_seconds": 0.0,
                "repair_started": None,
                "repair_seconds": 0.0,
            }

            def _ui_text_llm_progress_callback(phase: str, token_count: int = 0, tokens_per_second: float = 0.0) -> None:
                now = time.time()
                if phase == "loading":
                    # Model cache was probed once at request start using local_files_only=True.
                    # Avoid a second filesystem walk while the user's progress bar is active.
                    _vce_text_llm_phase_times["load_started"] = now
                    if _vce_text_llm_cache_state["cached"]:
                        label = "Qwen3.5: модель уже в кэше, загружаем в память"
                    else:
                        label = "Qwen3.5: скачиваем и подготавливаем модель (первый запуск может занять дольше)"
                    set_job_progress(
                        job_id,
                        "text_llm_loading",
                        None,
                        label,
                        indeterminate=True,
                        stage_index=6,
                        stage_count=6,
                        model_cached=_vce_text_llm_cache_state["cached"],
                    )
                elif phase == "loaded":
                    load_started = _vce_text_llm_phase_times.get("load_started")
                    if load_started is not None:
                        _vce_text_llm_phase_times["load_seconds"] = max(0.0, now - load_started)
                    _vce_text_llm_phase_times["generation_started"] = now
                    set_job_progress(
                        job_id,
                        "text_llm_generating",
                        None,
                        "Qwen3.5 загружена; подготавливаем контекст к генерации",
                        indeterminate=True,
                        stage_index=6,
                        stage_count=6,
                        generated_tokens=0,
                        token_limit=max(1024, int(text_llm_max_tokens or TEXT_LLM_DEFAULT_MAX_TOKENS)),
                        model_cached=_vce_text_llm_cache_state["cached"],
                    )
                elif phase == "repairing":
                    started = _vce_text_llm_phase_times.get("generation_started")
                    if started:
                        _vce_text_llm_phase_times["generation_seconds"] += max(0.0, now - started)
                        _vce_text_llm_phase_times["generation_started"] = None
                    _vce_text_llm_phase_times["repair_started"] = now
                    set_job_progress(
                        job_id,
                        "text_llm_repair",
                        None,
                        "Исправляем формат JSON; проверяем структуру",
                        indeterminate=True,
                        stage_index=6,
                        stage_count=6,
                        model_cached=_vce_text_llm_cache_state["cached"],
                    )
                else:
                    if _vce_text_llm_phase_times.get("load_started") and not _vce_text_llm_phase_times.get("load_seconds"):
                        _vce_text_llm_phase_times["load_seconds"] = max(0.0, now - _vce_text_llm_phase_times["load_started"])
                        _vce_text_llm_phase_times["generation_started"] = now
                    elif _vce_text_llm_phase_times.get("repair_started"):
                        _vce_text_llm_phase_times["repair_seconds"] += max(0.0, now - _vce_text_llm_phase_times["repair_started"])
                        _vce_text_llm_phase_times["repair_started"] = None
                    elif not _vce_text_llm_phase_times.get("generation_started"):
                        _vce_text_llm_phase_times["generation_started"] = now
                    rate = f" · {tokens_per_second:.1f} ток/с" if tokens_per_second > 0 else ""
                    set_job_progress(
                        job_id,
                        "text_llm_generating",
                        None,
                        f"Qwen3.5: структурируем анализ · {token_count} токенов{rate}",
                        indeterminate=True,
                        stage_index=6,
                        stage_count=6,
                        generated_tokens=token_count,
                        token_limit=max(1024, int(text_llm_max_tokens or TEXT_LLM_DEFAULT_MAX_TOKENS)),
                        tokens_per_second=round(tokens_per_second, 2),
                        model_cached=_vce_text_llm_cache_state["cached"],
                    )

            try:
                print(f"🧠 [Text LLM] Улучшение структуры отчёта: {text_llm_model}")
                async with gpu_lock:
                    text_llm_result = await (_vce_backend_run if inference_backend == VCE_INFERENCE_BACKEND_LLAMA_CPP else _vce_mlx_run)(
                        run_text_llm_postprocess,
                        text_llm_model,
                        source_name,
                        video_duration,
                        global_summary_text,
                        final_segments,
                        text_llm_max_tokens,
                        _ui_text_llm_progress_callback,
                        recognition_languages,
                    )
                text_llm_generation_diagnostics = dict(_vce_request_diagnostics(VCE_TEXT_LLM_GENERATION_DIAGNOSTICS))
                text_llm_infer_time = time.time() - llm_started_at
                if "cancel_event" in locals() and cancel_event.is_set():
                    raise HTTPException(status_code=409, detail="Распознавание остановлено пользователем")
                text_llm_result["original_summary"] = original_summary_for_text_llm
                # Keep the improved summary in text_llm_result; meta.global_summary remains the baseline summary.
                valid_scene_ids = {int(s.get("scene_id", 0) or 0) for s in final_segments}
                for item in text_llm_result.get("scene_enrichment", []):
                    if not isinstance(item, dict) or item.get("scene_id") not in valid_scene_ids:
                        continue
                    target_seg = next((s for s in final_segments if int(s.get("scene_id", 0) or 0) == item["scene_id"]), None)
                    if target_seg is not None:
                        target_seg["text_llm"] = {
                            "topic": item.get("topic", ""),
                            "improved_description": item.get("improved_description", ""),
                            "key_points": item.get("key_points", []),
                        }
                text_llm_status = "success"
                print(f"✅ [Text LLM] Постобработка завершена за {text_llm_infer_time:.2f}s; исходные transcript/OCR/timestamps сохранены.")
            except HTTPException:
                raise
            except Exception as exc:
                text_llm_infer_time = time.time() - llm_started_at
                text_llm_error = str(exc)[:500]
                text_llm_raw_excerpt = str(getattr(exc, "raw_excerpt", "") or "")[:2000]
                text_llm_repair_raw_excerpt = str(getattr(exc, "repair_raw_excerpt", "") or "")[:2000]
                text_llm_primary_parse_error = str(getattr(exc, "primary_parse_error", "") or "")[:500]
                text_llm_repair_parse_error = str(getattr(exc, "repair_parse_error", "") or "")[:500]
                text_llm_generation_diagnostics = dict(
                    getattr(exc, "generation_diagnostics", None)
                    or _vce_request_diagnostics(VCE_TEXT_LLM_GENERATION_DIAGNOSTICS)
                )
                for _diag_key in ("raw_length", "first_brace_offset", "raw_tail_excerpt", "repair_skipped"):
                    if hasattr(exc, _diag_key):
                        text_llm_generation_diagnostics[_diag_key] = getattr(exc, _diag_key)
                text_llm_result = None
                text_llm_status = "failed"
                print("[VCE Text LLM raw diagnostic] " + json.dumps({
                    "primary_excerpt": text_llm_raw_excerpt,
                    "primary_tail_excerpt": text_llm_generation_diagnostics.get("raw_tail_excerpt", ""),
                    "repair_excerpt": text_llm_repair_raw_excerpt,
                    "primary_parse_error": text_llm_primary_parse_error,
                    "repair_parse_error": text_llm_repair_parse_error,
                    "generation_diagnostics": text_llm_generation_diagnostics,
                }, ensure_ascii=False), flush=True)
                # Keep the complete exception chain in the server log. The local
                # observer stores this bounded forensic block in its run directory.
                import traceback
                traceback.print_exc()
                print(
                    f"⚠️ [Text LLM] Постобработка не удалась; продолжаю с исходным результатом: {text_llm_error}",
                    flush=True,
                )

        set_job_progress(job_id, "compile_output", 95, "Собираем TXT/JSON и метаданные", stage_index=6, stage_count=6)
        process_duration = time.time() - start_process
        total_request_time = time.time() - request_start_time

        vlm_load_time = getattr(vlm_engine, "last_load_time", 0.0) if vlm_engine else 0.0

        print("===== VCE TIMING SUMMARY =====")
        print(f"⏱️ Total processing time: {process_duration:.2f}s")
        print(f"⏱️ Total request time (including I/O): {total_request_time:.2f}s")
        print(f"⏱️ Whisper: load={whisper_load_time:.2f}s, infer={whisper_infer_time:.2f}s")
        print(f"⏱️ VLM    : load={vlm_load_time:.2f}s, infer={vlm_infer_time:.2f}s")
        print(f"⏱️ Apple OCR: enabled={enable_apple_ocr}, infer={ocr_infer_time:.2f}s")
        print(f"ram_mode = {ram_mode}")
        print("================================")

        params = {
            "threshold": scene_threshold,
            "min_duration": min_scene_duration,
            "max_duration": max_scene_duration,
            "vlm": target_vlm,
            "whisper": target_whisper,
            "resolution": vlm_resolution,
            "keyframes_per_scene": keyframes_per_scene,
            "vlm_max_tokens_scene": vlm_max_tokens_scene,
            "vlm_max_tokens_summary": vlm_max_tokens_summary,
            "ram_mode": ram_mode,
            "runtime_profile": runtime_profile,
            "audio_track_available": audio_track_available,
            "audio_auto_skipped": audio_auto_skipped,
            "audio_status": audio_probe_message,
        }

        text_report_content = generate_text_report(
            source_name,
            video_duration,
            final_segments,
            process_duration,
            params,
            global_summary_text,
        )

        if text_llm_result:
            text_report_content += format_text_llm_report(
                text_llm_result, backend=inference_backend, model=text_llm_model
            )

        if source_snapshot(original_input_path)!=original_stat:
            raise VideoTimelineError("packet_source_changed", "Original media changed before result publication")
        unassigned_asr = _vce_asr_unassigned_timing(scenes_raw, whisper_segments)
        if unassigned_asr:
            text_report_content += "\n--- ASR: РЕЧЬ БЕЗ ТОЧНОЙ ПРИВЯЗКИ К СЦЕНЕ ---\n"
            text_report_content += "\n".join(
                row["untimed_text"] for row in unassigned_asr if row["untimed_text"]
            ) + "\n"

        txt_output_name = None
        txt_download_id = None
        if generate_txt:
            safe_name = sanitize_filename(source_name)
            txt_output_name = f"{safe_name}_context.txt"
            txt_path = str((output_directory / txt_output_name).resolve())
            with open(txt_path, "w", encoding="utf-8") as f:
                f.write(text_report_content)
            txt_download_id = secrets.token_urlsafe(24)
            OUTPUT_FILE_REGISTRY[txt_download_id] = (Path(txt_path), txt_output_name)

        timings = {
            "runtime_profile": runtime_profile,
            "total_process_time": round(process_duration, 3),
            "total_request_time": round(total_request_time, 3),
            "whisper": {
                "backend": whisper_backend,
                "model": target_whisper,
                "device": whisper_device,
                "acceleration": whisper_acceleration,
                "load_time": round(whisper_load_time, 3),
                "inference_time": round(whisper_infer_time, 3),
                "runtime": _vce_public_runtime_summary(_vce_request_diagnostics(VCE_MLX_RUNTIME_DIAGNOSTICS).get("whisper", {})),
            },
            "vlm": {
                "model": target_vlm,
                "load_time": round(vlm_load_time, 3),
                "inference_time": round(vlm_infer_time, 3),
                "runtime": _vce_public_runtime_summary(
                    _vce_request_diagnostics(VCE_BACKEND_DIAGNOSTICS).get("vlm", _vce_request_diagnostics(VCE_MLX_RUNTIME_DIAGNOSTICS).get("vlm", {}))
                ),
            },
            "parallelism": {
                "profile": runtime_profile,
                "enabled": runtime_profile == VCE_RUNTIME_PROFILE_MLX_PARALLEL,
                "whisper_backend": whisper_backend,
                "whisper_device": whisper_device,
                "whisper_runtime": _vce_public_runtime_summary(_vce_request_diagnostics(VCE_MLX_RUNTIME_DIAGNOSTICS).get("whisper", {})),
                "whisper_vlm_overlap_seconds": round(_vce_overlap_seconds, 3) if "_vce_overlap_seconds" in locals() else 0.0,
                "cpu_keyframe_prefetch_seconds": round(
                    float(locals().get("_vce_frame_prefetch_stats", {}).get("worker_seconds", locals().get("_vce_cpu_prefetch_seconds", 0.0))), 3
                ),
            },
            "apple_ocr": {
                "enabled": enable_apple_ocr,
                "inference_time": round(ocr_infer_time, 3),
            },
            "recognition_languages": recognition_languages,
            "recognition_language_policy": "ordered OCR and report languages; whole-file ASR with automatic language detection",
            "ram_mode": ram_mode,
        }
        if enable_stage_timing:
            timings["stage_diagnostics"] = {
                "scene_detection_seconds": round(float(locals().get("scene_detection_seconds", 0.0) or 0.0), 3),
                "whisper_load_seconds": round(float(locals().get("whisper_load_time", 0.0) or 0.0), 3),
                "whisper_inference_seconds": round(float(locals().get("whisper_infer_time", locals().get("whisper_inference_time", 0.0)) or 0.0), 3),
                "vlm_load_seconds": round(float(locals().get("vlm_load_time", 0.0) or 0.0), 3),
                "vlm_inference_seconds": round(float(locals().get("vlm_infer_time", 0.0) or 0.0), 3),
                "apple_ocr_seconds": round(float(locals().get("apple_ocr_seconds", 0.0) or 0.0), 3),
                "frame_prefetch_worker_seconds": round(float((locals().get("_vce_frame_prefetch_stats") or {}).get("worker_seconds", 0.0) or 0.0), 3),
                "frame_prefetch_wait_seconds": round(float((locals().get("_vce_frame_prefetch_stats") or {}).get("wait_seconds", 0.0) or 0.0), 3),
                "frame_prefetch_fallback_count": int((locals().get("_vce_frame_prefetch_stats") or {}).get("fallback_count", 0) or 0),
            }

        json_payload = {
                "meta": {
                    "source": source_name,
                    "asr_diagnostics": {"unassigned_timing_segments": unassigned_asr,
                                        **({"audio_timeline":audio_timeline} if audio_timeline else {})},
                    **({"media_recovery_note":_vce_media_recovery_note} if _vce_media_recovery_note else {}),
                    "duration": round(video_duration, 2),
                    "process_time": round(process_duration, 2),
                    "global_summary": global_summary_text,
                    "scene_count": len(final_segments),
                    "runtime_profile": runtime_profile,
                    "models": {
                        "vlm": target_vlm,
                        "whisper": target_whisper,
                    },
                    "skipped": {
                        "audio": skip_audio,
                        "visual": skip_visual,
                    },
                    "params": {
                        "audio_track_available": audio_track_available,
                        "audio_auto_skipped": audio_auto_skipped,
                        "audio_status": audio_probe_message,
                        "resolution": vlm_resolution,
                        "scene_threshold": scene_threshold,
                        "min_scene_duration": min_scene_duration,
                        "max_scene_duration": max_scene_duration,
                        "analysis_mode": analysis_mode,
                        "run_vlm": run_vlm,
                        "ocr_s": locals().get("_vce_ocr_s_report", {"mode": "not_requested"}),
                        "keyframes_per_scene": keyframes_per_scene,

                        "enable_apple_ocr": enable_apple_ocr,
                        "whisper_acceleration": whisper_acceleration,
                        "whisper_device": whisper_device,
                        "runtime_profile": runtime_profile,
                        "enable_audio_features": enable_audio_features,
                        "word_timestamps": word_timestamps,
                        "generate_json": generate_json,
                        "generate_summary": generate_summary,
                        "vlm_max_tokens_scene": vlm_max_tokens_scene,
                        "vlm_max_tokens_summary": vlm_max_tokens_summary,
                        "ram_mode": ram_mode,
                        "inference_backend": inference_backend,
                    },
                    "timings": timings,
                },
                "enhanced_analysis": text_llm_result,
                "text_llm": {
                    "enabled": bool(text_llm_enabled),
                    "model": text_llm_model if text_llm_enabled else None,
                    "status": text_llm_status,
                    "inference_time": round(text_llm_infer_time, 3),
                    "load_download_time": round(locals().get("_vce_text_llm_phase_times", {}).get("load_seconds", 0.0), 3),
                    "generation_time": round(max(0.0, text_llm_infer_time - locals().get("_vce_text_llm_phase_times", {}).get("load_seconds", 0.0)), 3),
                    "model_cached_before_run": bool(locals().get("_vce_text_llm_model_cached", True)) if text_llm_enabled else None,
                    "max_output_tokens": int(text_llm_max_tokens or TEXT_LLM_DEFAULT_MAX_TOKENS) if text_llm_enabled else None,
                    "error": text_llm_error or None,
                },
                "segments": final_segments,
                "txt_filename": txt_output_name,
            }
        json_payload["json_filename"] = None
        json_payload["txt_download_id"] = txt_download_id
        json_payload["json_download_id"] = None
        json_payload["output_directory"] = str(output_directory.resolve())
        text_llm_backend_info = (
            _vce_request_diagnostics(VCE_BACKEND_DIAGNOSTICS).get("text_llm")
            or _vce_request_diagnostics(VCE_MLX_RUNTIME_DIAGNOSTICS).get("text_llm")
            or {}
        )
        text_llm_backend = (
            "llama.cpp"
            if inference_backend == VCE_INFERENCE_BACKEND_LLAMA_CPP
            else "mlx-vlm"
        )
        text_llm_device_target = (
            text_llm_backend_info.get("accelerator")
            or text_llm_backend_info.get("device_target")
            or "Metal"
        )
        timings["text_llm"] = {
            "backend": text_llm_backend if text_llm_enabled else None,
            "device_target": text_llm_device_target if text_llm_enabled else None,
            "enabled": bool(text_llm_enabled),
            "model": text_llm_model if text_llm_enabled else None,
            "status": text_llm_status,
            "inference_time": round(text_llm_infer_time, 3),
            "runtime": _vce_public_runtime_summary(text_llm_backend_info),
            "error": text_llm_error or None,
        }

        if generate_json:
            json_output_name = f"{sanitize_filename(source_name)}_context.json"
            json_payload["json_filename"] = json_output_name
            json_download_id = secrets.token_urlsafe(24)
            json_payload["json_download_id"] = json_download_id
            json_path = str((output_directory / json_output_name).resolve())
            with open(json_path, "w", encoding="utf-8") as json_file:
                json.dump(json_payload, json_file, ensure_ascii=False, indent=2)
                json_file.write("\n")
            OUTPUT_FILE_REGISTRY[json_download_id] = (Path(json_path), json_output_name)

        set_job_progress(
            job_id, "completed", 100, "TXT/JSON сформированы; обработка завершена", stage_index=6, stage_count=6, status="done", indeterminate=False
        )
        if response_format == "text":
            download_name = f"{sanitize_filename(source_name)}_context.txt"
            return PlainTextResponse(
                content=text_report_content,
                headers={
                    "Content-Disposition": f'attachment; filename=\"{download_name}\"'
                },
            )
        return json_payload

    except HTTPException as he:
        if cancel_event.is_set() or he.status_code == 409:
            set_job_progress(job_id, "stopped", None, "Остановка запрошена; задача завершена", indeterminate=False, status="stopped")
        else:
            set_job_progress(job_id, "failed", None, f"Остановлено с HTTP-ошибкой: {he.status_code}", indeterminate=False, status="failed")
        raise he
    except Exception as e:
        set_job_progress(job_id, "failed", None, f"Ошибка: {str(e)[:180]}", indeterminate=False, status="failed")
        import traceback
        traceback.print_exc()
        raise HTTPException(500, f"Internal server error: {str(e)}")
    finally:
        # Keep the source available until Whisper has finished reading it.
        _vce_pending_whisper_task = locals().get('_vce_whisper_task')
        if _vce_pending_whisper_task is not None:
            try:
                await _vce_pending_whisper_task
            except (Exception, asyncio.CancelledError) as cleanup_error:
                # Cleanup should not replace the endpoint's original exception; retain a diagnostic.
                print(f"[VCE cleanup] Whisper task ended during cleanup: {cleanup_error!r}", flush=True)
        for _vce_prefetch in locals().get('_vce_prefetch_tasks', {}).values():
            try:
                await _vce_prefetch
            except (Exception, asyncio.CancelledError) as cleanup_error:
                print(f"[VCE cleanup] Prefetch task ended during cleanup: {cleanup_error!r}", flush=True)
        _vce_pf_stop = locals().get('_vce_frame_prefetch_stop')
        if _vce_pf_stop is not None:
            _vce_pf_stop.set()
        _vce_pf_thread = locals().get('_vce_frame_prefetch_thread')
        if _vce_pf_thread is not None and _vce_pf_thread.is_alive():
            await asyncio.to_thread(_vce_pf_thread.join, 2.0)
        stuck_prefetch = _vce_pf_thread is not None and _vce_pf_thread.is_alive()
        if cap is not None:
            try:
                cap.release()
            except Exception:
                # OpenCV may already have released the capture after a read failure.
                pass
        CANCEL_EVENTS.pop(job_id, None)
        holder = locals().get("audio_holder")
        preparing = locals().get("audio_prepare_task")
        if holder is None and preparing is not None:
            try:
                await asyncio.shield(preparing)
                holder = audio_context
            except (Exception, asyncio.CancelledError) as cleanup_error:
                print(f"[VCE cleanup] Clocked audio preparation ended during cleanup: {cleanup_error!r}", flush=True)
        if holder is not None:
            try:
                await asyncio.to_thread(holder.__exit__, None, None, None)
            except Exception as cleanup_error:
                print(f"[VCE cleanup] Clocked audio cleanup failed: {cleanup_error!r}", flush=True)
        owned = []
        if owns_temp_path and temp_path:
            owned.append(temp_path)
        original = locals().get("original_input_path")
        if locals().get("original_owned") and original and not any(
                Path(path).resolve()==Path(original).resolve() for path in owned):
            owned.append(original)
        if stuck_prefetch:
            _vce_defer_prefetch_cleanup(_vce_pf_thread, None, tuple(owned))
        else:
            for path in owned:
                if os.path.exists(path):
                    os.remove(path)
        for _vce_diagnostic_variable, _vce_diagnostic_token in reversed(_vce_diagnostic_tokens):
            _vce_diagnostic_variable.reset(_vce_diagnostic_token)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1" if VCE_EMBEDDED_LOCAL else "0.0.0.0", port=PORT_SERVEUR)
