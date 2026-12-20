#!/usr/bin/env python3
"""Запускает новый анализ видео и собирает показатели процесса, памяти и GPU.
Штатный наблюдатель отправляет видео выбранному API. В профиле current он может
изменить backend и параметры GGUF для llama.cpp через POST. Профиль nsrspec
дополнительно применяет настройки сравнения. Если исход запроса неизвестен,
изменения могут сохраниться. Проверьте settings_restore.json в папке прогона.
Активность GPU измеряется по всей системе.
"""
from __future__ import annotations
import argparse, datetime as dt, json, os, platform, re, shutil, signal, subprocess, sys, threading, time, urllib.request
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SETTINGS = Path.home() / "Library/Application Support/VideoContext Engine/settings.json"
DEFAULT_RUNNER = Path(__file__).with_name("vce_observed_llama_cpp_run.py")
DEFAULT_OUTPUT = Path.home() / "Downloads/VCE_watchdog_runs"
EVIDENCE_MARKERS = ("[VCE runtime]", "[VCE MLX]", "[VCE MLX TRACE]", "[VCE Whisper]", "[llama.cpp/Metal", "ggml_metal", "offloaded", "mtmd_get_video_config", "Device(cpu", "Device(gpu", "mlx-whisper", "metal_smoke_test", "Metal", "MPSGraph", "CoreML", "tesseract", "ffmpeg", "Qwen", "Traceback", "KeyError", "Exception", "ERROR", "generation_stream")


def now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="milliseconds")


def append_jsonl(path: Path, obj: Any) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")


def capture(argv: list[str], timeout: float = 8.0) -> tuple[int | None, str, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        err = exc.stderr if isinstance(exc.stderr, str) else ""
        return None, out, (err + "\ntimeout").strip()
    except Exception as exc:
        return None, "", repr(exc)


def parse_process_table_output(output: str, *, with_start: bool = False) -> list[dict[str, Any]]:
    """Parse macOS ps output with dot OR comma CPU decimal separators."""
    found = []
    for line in output.splitlines():
        match = re.match(r"\s*(\d+)\s+(\d+)\s+([\d.,]+)\s+(\d+)\s+(\S+)\s+(.*)$", line)
        if not match:
            continue
        pid_s, ppid_s, cpu_s, rss_s, elapsed, command = match.groups()
        try:
            cpu = float(cpu_s.replace(",", "."))
            pid, ppid, rss_kb = int(pid_s), int(ppid_s), int(rss_s)
        except ValueError:
            continue
        started_at = None
        if with_start:
            parts = command.split(None, 5)  # C-locale ps lstart is five fields
            if len(parts) != 6:
                continue
            started_at, command = " ".join(parts[:5]), parts[5]
        found.append({"pid": pid, "ppid": ppid, "cpu_percent": cpu, "rss_kb": rss_kb,
                      "rss_mib": round(rss_kb / 1024, 1), "elapsed": elapsed, "command": command[:1200],
                      "process_started_at": started_at})
    return found


def process_table() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rc, out, err = capture(["/usr/bin/env", "LC_ALL=C", "/bin/ps", "-axo",
                            "pid=,ppid=,%cpu=,rss=,etime=,lstart=,command="], timeout=4)
    rows = parse_process_table_output(out, with_start=True) if rc == 0 else []
    return rows, {"returncode": rc, "rows_parsed": len(rows), "stderr": err[:1000], "sample_prefix": out[:500] if not rows else ""}


def local_listener_endpoint(api_url: str) -> tuple[int, tuple[str, ...]] | None:
    """Only a loopback API gives this watchdog a defensible local socket scope."""
    try:
        target = urlsplit(api_url)
        if target.scheme not in {"http", "https"}:
            return None
        port = target.port if target.port is not None else {"http": 80, "https": 443}[target.scheme]
        if target.hostname == "localhost":
            return port, ("127.0.0.1", "::1")
        address = ip_address(target.hostname or "")
        if address.is_loopback:
            return port, (str(address),)
    except ValueError:
        pass
    return None


def parse_listener_pids(output: str, port: int, addresses: tuple[str, ...]) -> list[int]:
    """Use lsof's machine fields; do not guess from a process name or another binding."""
    candidates: dict[str, set[int]] = {address: set() for address in addresses}
    pid, family = None, None
    for line in output.splitlines():
        field, value = line[:1], line[1:]
        if field == "p":
            pid, family = int(value) if value.isdigit() else None, None
        elif field == "f":
            family = None
        elif field == "t":
            family = {"IPv4": 4, "IPv6": 6}.get(value)
        elif field == "n" and pid is not None and family is not None:
            address, _, socket_port = value.rpartition(":")
            if socket_port != str(port):
                continue
            address = address.strip("[]")
            for target, pids in candidates.items():
                target_ip = ip_address(target)
                wildcard = "0.0.0.0" if family == 4 else "::"
                if target_ip.version == family and address in {target, "*", wildcard}:
                    pids.add(pid)
    matched = [group for group in candidates.values() if group]
    # Even one address may have multiple listening PIDs. Attribute RSS
    # only when every matching address identifies the same single owner.
    return sorted(matched[0]) if matched and len(matched[0]) == 1 and all(
        group == matched[0] for group in matched) else []


def pids_listening(endpoint: tuple[int, tuple[str, ...]]) -> list[int]:
    port, addresses = endpoint
    rc, out, _ = capture(["/usr/sbin/lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpftn"], timeout=3)
    return parse_listener_pids(out, port, addresses) if rc == 0 else []


def select_processes(rows: list[dict[str, Any]], roots: set[int]) -> list[dict[str, Any]]:
    if len(roots) != 1:
        return []
    by_pid = {row["pid"]: row for row in rows}
    selected = roots & by_pid.keys()
    children: dict[int, list[int]] = {}
    for row in rows:
        children.setdefault(row["ppid"], []).append(row["pid"])
    pending = list(selected)
    while pending:
        for pid in children.get(pending.pop(), ()):
            if pid not in selected:
                selected.add(pid)
                pending.append(pid)
    return [by_pid[pid] for pid in sorted(selected)]


def current_process_sample(endpoint: tuple[int, tuple[str, ...]] | None) -> tuple[list[int], list[dict[str, Any]], dict[str, Any]]:
    active = pids_listening(endpoint) if endpoint is not None else []
    rows, diag = process_table()
    selected = select_processes(rows, set(active))
    return active, selected, diag


def summarize_process_samples(path: Path) -> dict[str, Any]:
    by_process: dict[tuple[int, str | None], dict[str, Any]] = {}
    count = invalid = 0
    if path.exists():
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                invalid += 1
                continue
            count += 1
            # Apply the same current-listener rules to saved samples, including
            # older records that may contain unrelated name-matched processes.
            selected = select_processes(record.get("processes", []), set(record.get("listener_pids", [])))
            for proc in selected:
                pid = proc["pid"]
                started_at = proc.get("process_started_at")
                info = by_process.setdefault((pid, started_at), {"pid": pid, "process_started_at": started_at,
                    "command": proc.get("command"), "max_rss_mib": 0.0, "max_cpu_percent": 0.0, "sample_count": 0})
                info["sample_count"] += 1
                rss_mib = float(proc.get("rss_mib") or 0)
                if rss_mib > info["max_rss_mib"]:
                    info["max_rss_mib"] = rss_mib
                    info["command"] = proc.get("command")
                info["max_cpu_percent"] = max(info["max_cpu_percent"], float(proc.get("cpu_percent") or 0))
    ranked = sorted(by_process.values(), key=lambda x: x["max_rss_mib"], reverse=True)
    return {"sample_records": count, "invalid_jsonl_records": invalid, "processes_ranked_by_max_rss": ranked,
            "max_observed_rss_mib": ranked[0]["max_rss_mib"] if ranked else None,
            "max_observed_rss_pid": ranked[0]["pid"] if ranked else None,
            "max_observed_rss_process_started_at": ranked[0]["process_started_at"] if ranked else None,
            "note": "Maximum sampled RSS of one process in the current local API listener tree. "
                    "Missing or ambiguous ownership is not attributed. This is not total unified-memory or Metal allocation."}


def memory_sample() -> dict[str, Any]:
    info = {"captured_at": now()}
    for key, command in (
        ("memory_pressure", ["/usr/bin/memory_pressure", "-Q"]),
        ("vm_stat", ["/usr/bin/vm_stat"]),
        ("swap", ["/usr/sbin/sysctl", "vm.swapusage"]),
    ):
        rc, out, err = capture(command, timeout=5)
        info[key] = {"returncode": rc, "stdout": (out or err)[:12000]}
    return info


def powermetrics_command() -> tuple[list[str] | None, str]:
    binary = "/usr/bin/powermetrics"
    if not Path(binary).is_file():
        return None, "not_installed"
    command = [binary, "--samplers", "gpu_power", "-i", "1000", "-n", "1"]
    if os.geteuid() == 0:
        return command, "root"
    sudo = shutil.which("sudo")
    return ([sudo, "-n", *command], "sudo_noninteractive") if sudo else (None, "sudo_missing")


def save_vmmap(pid: int, out_dir: Path, elapsed: float) -> dict[str, Any]:
    path = out_dir / f"vmmap_pid{pid}_t{int(elapsed)}.txt"
    rc, out, err = capture(["/usr/bin/vmmap", str(pid)], timeout=15)
    path.write_text(out, encoding="utf-8")
    pattern = re.compile(r"mlx|metal|mpsgraph|coreml|torch|whisper|tesseract|ffmpeg|onnx|\.metallib|ane|gpu", re.I)
    return {"pid": pid, "elapsed_seconds": elapsed, "returncode": rc, "stderr": err[:1000], "file": str(path),
            "matching_lines": [line.strip() for line in out.splitlines() if pattern.search(line)][:500]}


def save_stack(pid: int, out_dir: Path, elapsed: float) -> dict[str, Any]:
    path = out_dir / f"sample_pid{pid}_t{int(elapsed)}.txt"
    rc, out, err = capture(["/usr/bin/sample", str(pid), "2", "1", "-file", str(path)], timeout=10)
    if not path.exists() and out:
        path.write_text(out, encoding="utf-8")
    return {"pid": pid, "elapsed_seconds": elapsed, "returncode": rc, "stderr": err[:1000], "file": str(path), "exists": path.exists()}


def load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def gpu_activity(stdout: str) -> tuple[list[float], list[float]]:
    power = re.findall(r"(?im)^\s*GPU Power:\s*(\d+(?:\.\d+)?)\s*(mW|W)\b", stdout)
    residency = re.findall(r"(?im)^\s*GPU (?:HW )?active residency:\s*(\d+(?:\.\d+)?)\s*%", stdout)
    watts = [float(value) * (.001 if unit.casefold() == "mw" else 1) for value, unit in power]
    percentages = [float(value) for value in residency if 0 <= float(value) <= 100]
    return watts, percentages


def runtime_verdict(observed_dir: Path | None, console_path: Path, mappings_path: Path, power_path: Path) -> dict[str, Any]:
    timings = load_json(observed_dir / "stage_timings.json") if observed_dir else {}
    timings = timings if isinstance(timings, dict) else {}
    vlm = timings.get("vlm", {}) if isinstance(timings.get("vlm"), dict) else {}
    llm = timings.get("text_llm", {}) if isinstance(timings.get("text_llm"), dict) else {}
    vlm_runtime = vlm.get("runtime", {}) if isinstance(vlm.get("runtime"), dict) else {}
    llm_runtime = llm.get("runtime", {}) if isinstance(llm.get("runtime"), dict) else {}
    vlm_device, llm_device = str(vlm_runtime.get("device", "unknown")), str(llm_runtime.get("device", "unknown"))
    vlm_configured_device = str(vlm_runtime.get("configured_device", vlm_device))
    vlm_default_device_observed = str(vlm_runtime.get("default_device_observed", "not_recorded"))
    vlm_device_source = str(vlm_runtime.get("device_source", "legacy_or_unspecified"))
    console = console_path.read_text(encoding="utf-8", errors="replace") if console_path.exists() else ""
    log_parts = [console]
    if observed_dir:
        for log_path in (observed_dir / "server_events.jsonl", observed_dir / "server_log_key_lines.txt"):
            if not log_path.exists():
                continue
            for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    event = json.loads(raw_line)
                    line_text = str(event.get("line", raw_line)) if isinstance(event, dict) else raw_line
                except Exception:
                    line_text = raw_line
                log_parts.append(line_text)
    app_text = "\n".join(log_parts)
    logged_runtime = {}
    runtime_marker = "[VCE runtime] "
    for line_text in app_text.splitlines():
        marker_at = line_text.find(runtime_marker)
        if marker_at < 0:
            continue
        try:
            payload = json.loads(line_text[marker_at + len(runtime_marker):])
        except (TypeError, ValueError):
            continue
        stage = payload.get("stage") if isinstance(payload, dict) else None
        if stage in {"vlm", "text_llm", "whisper"}:
            logged_runtime[stage] = payload
    vlm_runtime = logged_runtime.get("vlm", vlm_runtime)
    llm_runtime = logged_runtime.get("text_llm", llm_runtime)
    vlm_device, llm_device = str(vlm_runtime.get("device", "unknown")), str(llm_runtime.get("device", "unknown"))
    vlm_configured_device = str(vlm_runtime.get("configured_device", vlm_device))
    vlm_default_device_observed = str(vlm_runtime.get("default_device_observed", "not_recorded"))
    vlm_device_source = str(vlm_runtime.get("device_source", "legacy_or_unspecified"))
    request_settings = load_json(observed_dir / "request_settings.json") if observed_dir else {}
    request_settings = request_settings if isinstance(request_settings, dict) else {}
    effective_fields = request_settings.get("effective_fields", {})
    effective_fields = effective_fields if isinstance(effective_fields, dict) else {}
    run_metadata = load_json(observed_dir / "run_metadata.json") if observed_dir else {}
    run_metadata = run_metadata if isinstance(run_metadata, dict) else {}
    inference_backend = str(
        effective_fields.get("inference_backend")
        or request_settings.get("inference_backend")
        or run_metadata.get("inference_backend")
        or "unknown"
    )
    trace_snapshots = []
    for line_text in app_text.splitlines():
        marker_pos = line_text.find("[VCE MLX TRACE] ")
        if marker_pos < 0:
            continue
        try:
            obj = json.loads(line_text[marker_pos + len("[VCE MLX TRACE] "):])
            trace_snapshots.append({
                "phase": obj.get("phase"),
                "function": obj.get("function"),
                "thread_name": obj.get("thread_name"),
                "thread_ident": obj.get("thread_ident"),
                "mlx_default_device": obj.get("mlx_default_device"),
                "mlx_gpu_available": obj.get("mlx_gpu_available"),
                "metal_available": obj.get("metal_available"),
                "common_generation_stream": obj.get("mlx_vlm.generate.common.generation_stream"),
                "dispatch_generation_stream": obj.get("mlx_vlm.generate.dispatch.generation_stream"),
                "mlx_snapshot_error": obj.get("mlx_snapshot_error"),
                "error": obj.get("error"),
            })
        except Exception:
            pass
    vlm_generation_stream_devices = sorted({
        str(stream.get("device"))
        for snap in trace_snapshots
        for stream in (snap.get("common_generation_stream"), snap.get("dispatch_generation_stream"))
        if isinstance(stream, dict) and stream.get("device")
    })
    vlm_scene_trace_snapshots = [
        snap for snap in trace_snapshots
        if "describe_scene" in str(snap.get("function", "")).lower()
    ]
    vlm_scene_default_devices = sorted({
        str(snap.get("mlx_default_device"))
        for snap in vlm_scene_trace_snapshots
        if snap.get("mlx_default_device")
    })
    vlm_scene_gpu_default_device_snapshot_count = sum(
        "gpu" in str(snap.get("mlx_default_device", "")).lower()
        for snap in vlm_scene_trace_snapshots
    )
    vlm_scene_cpu_default_device_snapshot_count = sum(
        "cpu" in str(snap.get("mlx_default_device", "")).lower()
        for snap in vlm_scene_trace_snapshots
    )
    gpu_generation_stream_seen = any("gpu" in device.lower() for device in vlm_generation_stream_devices)
    maps = mappings_path.read_text(encoding="utf-8", errors="replace") if mappings_path.exists() else ""
    power_records = []
    if power_path.exists():
        for line in power_path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                obj = json.loads(line)
                if obj.get("status") == "sampled" and obj.get("returncode") == 0:
                    power_records.append(obj)
            except Exception:
                pass
    power_text = "\n".join(str(sample.get("stdout", "")) for sample in power_records)
    watts, residency = gpu_activity(power_text)
    activity_measured = any(value > 0 for value in (*watts, *residency))
    gpu_stream_setup = bool(re.search(r"Applied GPU-aware|generation_stream.*Device\(gpu", app_text, re.I))
    # A generic "[VCE runtime]" prefix is emitted by both MLX and llama.cpp; it is not MLX proof.
    mlx_reported = bool(
        inference_backend == "mlx_metal"
        or vlm_runtime.get("backend") == "MLX"
        or llm_runtime.get("backend") == "MLX"
        or "mlx-whisper" in app_text
        or "[VCE MLX TRACE]" in app_text
        or "[VCE MLX]" in app_text
    )
    llama_reported = bool(
        inference_backend == "llama_cpp_metal"
        or "llama.cpp/Metal" in app_text
        or "loaded MTL backend" in app_text
        or "ggml_metal_device_init" in app_text
    )
    mtmd_missing_symbol = "mtmd_get_video_config" in app_text
    native_abort = (
        "Unexpected empty grammar stack" in app_text
        or "libc++abi: terminating" in app_text
    )
    llama_offload_lines = [
        line.strip() for line in app_text.splitlines()
        if re.search(r"offloaded.*(?:GPU|Metal)|(?:GPU|Metal).*offload", line, re.I)
    ]
    llama_offload_reported = bool(llama_offload_lines)
    metal_reported = bool(
        vlm_runtime.get("accelerator") == "Metal"
        or llm_runtime.get("accelerator") == "Metal"
        or vlm_runtime.get("metal_smoke_test") == "passed"
        or re.search(r"accelerator\s*[=:]\s*Metal|metal_smoke_test.{0,40}passed|loaded MTL backend|ggml_metal_device_init", app_text, re.I)
    )
    gpu_power_label = bool(re.search(r"GPU Power|GPU active residency|GPU HW active|GPU frequency|GPU active", power_text, re.I))
    mapped = bool(re.search(r"mlx|libmetal|metal\.framework|mpsgraph|coreml|libmtmd|libggml|libllama", maps, re.I))
    if "cpu" in vlm_device.lower() and "gpu" in llm_device.lower():
        status = "VLM_CPU_REPORTED_TEXT_LLM_GPU_REPORTED"
    elif "cpu" in vlm_device.lower():
        status = "VLM_CPU_REPORTED"
    elif "gpu" in vlm_device.lower():
        status = "VLM_GPU_REPORTED"
    else:
        status = "VLM_DEVICE_UNKNOWN"
    explicit_gpu_target = (vlm_device_source == "explicit_gpu_target"
                           and "gpu" in vlm_configured_device.lower())
    scene_gpu_trace_consistent = (
        explicit_gpu_target
        and gpu_generation_stream_seen
        and vlm_scene_gpu_default_device_snapshot_count > 0
        and vlm_scene_cpu_default_device_snapshot_count == 0
    )
    if inference_backend == "llama_cpp_metal":
        if native_abort:
            overall = "LLAMA_CPP_METAL_NATIVE_ABORT_GRAMMAR_OR_TRANSPORT"
        elif mtmd_missing_symbol:
            overall = "LLAMA_CPP_METAL_MTMD_ABI_SYMBOL_MISSING"
        elif status == "VLM_GPU_REPORTED" and metal_reported and llama_offload_reported and activity_measured:
            overall = "LLAMA_CPP_METAL_GPU_OFFLOAD_AND_SYSTEM_GPU_ACTIVITY_CORROBORATED_EXECUTION_NOT_PER_OPERATOR_PROVEN"
        elif llama_reported and status == "VLM_GPU_REPORTED":
            overall = "LLAMA_CPP_METAL_VLM_GPU_DEVICE_REPORTED_EXECUTION_NOT_INDEPENDENTLY_PROVEN"
        elif llama_reported and metal_reported:
            overall = "LLAMA_CPP_METAL_BACKEND_LOADED_MODEL_OR_INFERENCE_NOT_CONFIRMED"
        elif llama_reported:
            overall = "LLAMA_CPP_BACKEND_REPORTED_METAL_UNCONFIRMED"
        else:
            overall = "LLAMA_CPP_BACKEND_RUNTIME_EVIDENCE_MISSING"
    elif scene_gpu_trace_consistent and metal_reported and power_records and activity_measured:
        # powermetrics is system-wide, not attributable to this PID, but many
        # successful high-residency samples during the end-to-end run add
        # independent system-GPU corroboration to the scene-call GPU snapshots.
        overall = "VLM_SCENE_GPU_WIRING_AND_SYSTEM_GPU_ACTIVITY_CORROBORATED_EXECUTION_NOT_PER_OPERATOR_PROVEN"
    elif scene_gpu_trace_consistent:
        # Prefer snapshots around actual scene-description calls over a single
        # load-time mx.default_device() read. The load-time CPU value can be a
        # concurrent mx.stream(mx.cpu) context; scene snapshots still aren't
        # per-operator execution proof.
        overall = "VLM_SCENE_TRACE_DEFAULT_AND_GENERATION_STREAM_GPU_EXECUTION_UNPROVEN"
    elif explicit_gpu_target and "cpu" in vlm_default_device_observed.lower() and gpu_generation_stream_seen:
        overall = "VLM_GPU_TARGET_CONFIGURED_BUT_DEFAULT_DEVICE_SNAPSHOT_CPU"
    elif explicit_gpu_target and gpu_generation_stream_seen:
        overall = "VLM_GPU_TARGET_AND_GENERATION_STREAM_CONFIGURED_EXECUTION_UNPROVEN"
    elif status == "VLM_GPU_REPORTED" and mlx_reported and metal_reported and activity_measured:
        overall = "MLX_METAL_AND_SYSTEM_GPU_ACTIVITY_CORROBORATED"
    elif "cpu" in vlm_device.lower() and gpu_stream_setup:
        overall = "VLM_DEVICE_CPU_CONFLICTS_WITH_GPU_STREAM_SETUP"
    elif mlx_reported and metal_reported:
        overall = "MLX_METAL_REPORTED_BUT_GPU_EXECUTION_NOT_PROVEN"
    elif mlx_reported:
        overall = "MLX_REPORTED_METAL_UNCONFIRMED"
    else:
        overall = "NO_DIRECT_MLX_RUNTIME_EVIDENCE"
    return {"overall_verdict": overall, "inference_backend": inference_backend,
            "native_abort_detected": native_abort,
            "llama_cpp_reported": llama_reported,
            "mtmd_missing_symbol": mtmd_missing_symbol, "llama_offload_reported": llama_offload_reported,
            "llama_offload_evidence_lines": llama_offload_lines,
            "vlm_device": vlm_device, "text_llm_device": llm_device,
            "vlm_configured_device": vlm_configured_device,
            "vlm_device_source": vlm_device_source,
            "vlm_default_device_observed": vlm_default_device_observed,
            "vlm_generation_stream_devices": vlm_generation_stream_devices,
            "vlm_scene_trace_snapshot_count": len(vlm_scene_trace_snapshots),
            "vlm_scene_default_devices": vlm_scene_default_devices,
            "vlm_scene_gpu_default_device_snapshot_count": vlm_scene_gpu_default_device_snapshot_count,
            "vlm_scene_cpu_default_device_snapshot_count": vlm_scene_cpu_default_device_snapshot_count,
            "gpu_generation_stream_seen": gpu_generation_stream_seen,
            "vlm_runtime": vlm_runtime, "text_llm_runtime": llm_runtime,
            "mlx_reported": mlx_reported, "metal_reported": metal_reported,
            "gpu_stream_setup_log_found": gpu_stream_setup,
            "successful_powermetrics_samples": len(power_records), "gpu_power_activity_label_found": gpu_power_label,
            "positive_system_gpu_activity_measured": activity_measured,
            "sampled_max_gpu_power_watts": max(watts, default=None),
            "sampled_max_gpu_active_residency_percent": max(residency, default=None),
            "ml_or_metal_libraries_mapped": mapped,
            "runtime_trace_snapshot_count": len(trace_snapshots),
            "runtime_trace_snapshots": trace_snapshots[-16:],
            "limits": [
                "Device values come from structured stage_timings.json, not from arbitrary stream-setup text.",
                "gpu_stream_smoke_test proves only that a small arithmetic probe was explicitly scheduled on the GPU stream.",
                "configured_device records the chosen target; default_device_observed is a process-global snapshot and may reflect another thread's mx.stream context.",
                "Generation-stream and before/after scene-call device snapshots prove runtime wiring/default-device observations around those calls, not that every VLM operator executed on GPU.",
                "powermetrics is system-wide and cannot attribute GPU activity to the VCE PID.",
                "vmmap proves mappings, not execution; sample captures CPU stacks, not GPU kernels.",
                "Per-operator GPU execution needs VLM-side instrumentation or a profiler that can attribute GPU work to the process.",
            ]}


def main() -> int:
    if platform.system() != "Darwin" or platform.machine().lower() not in {"arm64", "aarch64"}:
        print("ERROR: watchdog рассчитан на macOS / Apple Silicon.", file=sys.stderr)
        return 2
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--video", required=True, help="Path to the local source video.")
    ap.add_argument("--settings", default=str(DEFAULT_SETTINGS if DEFAULT_SETTINGS.is_file()
                                                else ROOT / "videocontext_settings.json"))
    ap.add_argument("--runner", default=str(DEFAULT_RUNNER),
                    help="Observer that accepts --inference-backend and --profile. Defaults to the A/B observer.")
    ap.add_argument("--api-url", default="http://127.0.0.1:7555")
    ap.add_argument("--out-root", default=str(DEFAULT_OUTPUT))
    ap.add_argument("--server-log", help="Forward an explicitly selected server log to the observer.")
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--inference-backend", choices=("mlx_metal", "llama_cpp_metal"), required=True)
    ap.add_argument("--observer-profile", choices=("current", "nsrspec"), default="current")
    ap.add_argument("--powermetrics", action="store_true")
    ap.add_argument("--sample-stacks", action="store_true")
    ap.add_argument("--vmmap", action="store_true")
    args = ap.parse_args()
    video, settings, runner = Path(args.video).expanduser(), Path(args.settings).expanduser(), Path(args.runner).expanduser()
    for label, path in (("video", video), ("settings", settings), ("runner", runner)):
        if not path.is_file():
            print(f"ERROR: {label} not found: {path}", file=sys.stderr)
            return 2
    try:
        with urllib.request.urlopen(args.api_url.rstrip("/") + "/openapi.json", timeout=3) as response:
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
    except Exception as exc:
        print(f"ERROR: VCE API not reachable at {args.api_url}: {exc}", file=sys.stderr)
        return 2

    root = Path(args.out_root).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    out = root / ("watchdog_" + dt.datetime.now().strftime("%Y%m%d_%H%M%S"))
    out.mkdir()
    console_path, process_path = out / "observed_runner_console.log", out / "process_samples.jsonl"
    memory_path, power_path = out / "memory_samples.jsonl", out / "powermetrics_gpu_power.jsonl"
    mapping_path, stack_path = out / "runtime_mappings.jsonl", out / "stack_samples.jsonl"
    evidence_path, ps_debug_path = out / "runtime_evidence.jsonl", out / "ps_parser_diagnostics.jsonl"
    note = (
        "Штатный наблюдатель запускает новый анализ и может временно изменить настройки VCE через POST. "
        "При неизвестном исходе изменения могут сохраниться. Проверьте settings_restore.json."
        if runner.resolve() == DEFAULT_RUNNER.resolve() else
        "Выбран другой наблюдатель. Его действия с настройками определяет указанный скрипт."
    )
    config = {"started_at": now(), "platform": platform.platform(), "machine": platform.machine(),
              "python": sys.version, "video": str(video), "settings": str(settings), "runner": str(runner),
              "api_url": args.api_url, "inference_backend": args.inference_backend,
              "runtime_profile": "baseline_mps_sequential" if args.observer_profile == "nsrspec" else None,
              "observer_profile": args.observer_profile,
              "server_log_requested": args.server_log,
              "interval_seconds": args.interval, "powermetrics_requested": args.powermetrics,
              "sample_stacks": args.sample_stacks, "vmmap": args.vmmap,
              "note": note}
    (out / "watchdog_config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    endpoint = local_listener_endpoint(args.api_url)
    cmd = [sys.executable, str(runner), "--video", str(video), "--settings", str(settings),
           "--api-url", args.api_url, "--out-root", str(out / "observed_runs"),
           "--interval", str(max(0.5, args.interval)),
           "--inference-backend", args.inference_backend, "--profile", args.observer_profile]
    if args.server_log:
        cmd.extend(("--server-log", args.server_log))
    pow_cmd, pow_mode = powermetrics_command() if args.powermetrics else (None, "disabled")
    append_jsonl(power_path, {"at": now(), "status": pow_mode, "command": pow_cmd})
    print("VCE Runtime Watchdog v2")
    print("Output:", out)
    print("Runner:", runner)
    print(note, flush=True)
    print("GPU power sampler:", pow_mode if args.powermetrics else "disabled")
    print("Starting analysis; do not launch another job on this server.")

    child = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1)
    def drain() -> None:
        assert child.stdout is not None
        with console_path.open("w", encoding="utf-8") as log:
            for line in child.stdout:
                log.write(line)
                log.flush()
                print(line, end="", flush=True)
                if any(marker.lower() in line.lower() for marker in EVIDENCE_MARKERS):
                    append_jsonl(evidence_path, {"at": now(), "source": "runner_console", "line": line.rstrip()})
    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    start = time.monotonic()
    next_memory, next_map, next_stack, next_power = start, start + 8, start + 15, start
    interrupted = False
    try:
        while child.poll() is None:
            elapsed = round(time.monotonic() - start, 3)
            active, selected, ps_diag = current_process_sample(endpoint)
            roots = sorted(set(active) & {row["pid"] for row in selected})
            append_jsonl(ps_debug_path, {"at": now(), "elapsed_seconds": elapsed, **ps_diag})
            append_jsonl(process_path, {"at": now(), "elapsed_seconds": elapsed, "listener_pids": active, "processes": selected})
            if time.monotonic() >= next_memory:
                snap = memory_sample()
                snap["elapsed_seconds"] = elapsed
                append_jsonl(memory_path, snap)
                next_memory = time.monotonic() + 15
            if args.powermetrics and time.monotonic() >= next_power:
                if pow_cmd:
                    rc, out_text, err_text = capture(pow_cmd, timeout=9)
                    append_jsonl(power_path, {"at": now(), "elapsed_seconds": elapsed, "returncode": rc,
                        "stdout": out_text, "stderr": err_text, "mode": pow_mode,
                        "status": "sampled" if rc == 0 else "unavailable_or_permission_denied"})
                    next_power = time.monotonic() + (12 if rc == 0 else 60)
                else:
                    append_jsonl(power_path, {"at": now(), "elapsed_seconds": elapsed, "status": pow_mode, "detail": "No command available"})
                    next_power = time.monotonic() + 60
            if args.vmmap and time.monotonic() >= next_map:
                for pid in roots:
                    append_jsonl(mapping_path, save_vmmap(pid, out, elapsed))
                next_map = time.monotonic() + 30
            if args.sample_stacks and time.monotonic() >= next_stack:
                for pid in roots:
                    append_jsonl(stack_path, save_stack(pid, out, elapsed))
                next_stack = time.monotonic() + 30
            time.sleep(max(0.5, args.interval))
    except KeyboardInterrupt:
        interrupted = True
        print("\nCtrl-C: stopping runner; the server-side job may continue.")
        try:
            child.send_signal(signal.SIGINT)
        except Exception:
            pass
    finally:
        try:
            child.wait(timeout=8)
        except subprocess.TimeoutExpired:
            child.terminate()
            child.wait(timeout=3)
        reader.join(timeout=3)

    observed_root = out / "observed_runs"
    observed_dirs = sorted((p for p in observed_root.glob("run_*") if p.is_dir())) if observed_root.exists() else []
    observed_dir = observed_dirs[0] if len(observed_dirs) == 1 else None
    metrics = summarize_process_samples(process_path)
    metrics["ps_parser_diagnostics"] = str(ps_debug_path)
    (out / "process_resource_summary.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    verdict = runtime_verdict(observed_dir, console_path, mapping_path, power_path)
    (out / "watchdog_verdict.json").write_text(json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report = ["# VCE Runtime Watchdog v2", "", f"- Finished: {now()}", f"- Runner exit code: {child.returncode}",
              f"- Observed run: {observed_dir}", f"- Max sampled RSS (MiB): {metrics.get('max_observed_rss_mib')}",
              f"- Max RSS PID: {metrics.get('max_observed_rss_pid')}", f"- VLM device: {verdict['vlm_device']}",
              f"- Text LLM device: {verdict['text_llm_device']}", f"- Verdict: **{verdict['overall_verdict']}**",
              "", "## Runtime evidence", json.dumps(verdict, ensure_ascii=False, indent=2), "",
              "## Interpretation limits", *[f"- {line}" for line in verdict["limits"]], "",
              "Artifacts: " + ", ".join(p.name for p in (console_path, process_path, memory_path, power_path, mapping_path, stack_path, evidence_path, ps_debug_path)),
              "Do not upload full response/transcript to public repositories."]
    (out / "watchdog_verdict.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    summary = {"finished_at": now(), "runner_exit_code": child.returncode, "interrupted": interrupted,
               "watchdog_directory": str(out), "observed_run_directory": str(observed_dir) if observed_dir else None,
               "process_resource_summary": metrics, "verdict": verdict,
               "note": "GPU power is system-wide. Runtime traces record per-call configuration, not per-op GPU proof."}
    (out / "watchdog_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("\n=== WATCHDOG COMPLETE ===")
    print("Output:", out)
    print("Verdict:", verdict["overall_verdict"])
    print("Max sampled RSS MiB:", metrics.get("max_observed_rss_mib"))
    print("Summary:", out / "watchdog_summary.json")
    return 130 if interrupted else (child.returncode or (0 if observed_dir else 2))


if __name__ == "__main__":
    raise SystemExit(main())
