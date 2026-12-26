"""Regression controls for the local benchmark entry points, without model access."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def load_script(relative_path):
    target = ROOT / relative_path
    spec = importlib.util.spec_from_file_location(target.stem, target)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


unattended = load_script("scripts/vce_unattended_benchmark.py")
full = load_script("scripts/vce_full_profile_benchmark.py")
legacy_observer = load_script("scripts/vce_observed_run.py")
observer = load_script("tools/bench/vce_observed_llama_cpp_run.py")
installer = load_script("tools/bench/install_vce_mtmd_loader_fix.py")
smoke = load_script("tools/bench/vce_llama_json_smoke_test.py")


def analysis_fixture():
    return {
        "meta": {
            "scene_count": 1,
            "timings": {
                "whisper": {"inference_time": 0.3},
                "vlm": {"inference_time": 0.2},
                "apple_ocr": {"enabled": True, "inference_time": 0.1},
                "ffmpeg_ocr": {"available": True, "inference_time": 0.4},
            },
            "global_summary": "A synthetic caption.",
        },
        "segments": [{"start": 0, "end": 1, "visual_description": "One shape."}],
        "text_llm": {"status": "success"},
    }


class UnattendedBenchmarkTests(unittest.TestCase):
    def test_prompt_limit_never_replaces_saved_text(self):
        original = {"visual_user_prompt": "x" * 101, "generate_summary": False}
        with self.assertRaisesRegex(ValueError, "default API не подтверждён"):
            unattended.apply_prompt_limits(original, {"visual_user_prompt": {"maxLength": 100}})
        fields, adjustments = unattended.apply_prompt_limits(original, {
            "visual_user_prompt": {"maxLength": 100, "default": original["visual_user_prompt"]},
        })
        self.assertEqual(fields, {"generate_summary": False})
        self.assertEqual(original["visual_user_prompt"], "x" * 101)
        self.assertEqual(adjustments["visual_user_prompt"]["original_characters"], 101)

    def test_preflight_keeps_resolution_and_token_values_within_integer_bounds(self):
        props = {key: {} for key in unattended.PARAMS}
        props["vlm_resolution"] = {"type": "integer", "minimum": 128, "maximum": 1280}
        props["vlm_max_tokens_scene"] = {"type": "integer", "minimum": 16, "maximum": 512}
        current = {"vlm_resolution": 1280, "vlm_max_tokens_scene": 512}
        plan = unattended.make_plan(current, props)
        for key, minimum, maximum in (("vlm_resolution", 128, 1280), ("vlm_max_tokens_scene", 16, 512)):
            values = [fields[key] for _, fields in plan if key in fields]
            self.assertEqual(len(set(values)), 5)
            self.assertTrue(all(type(value) is int and minimum <= value <= maximum for value in values))
        self.assertTrue(all(not any("ffmpeg_ocr" in key for key in fields) for _, fields in plan))

    def test_only_an_actual_terminal_analysis_counts(self):
        progress_id = {"job_id": "job/fixture", "status": "running"}
        for state in ("failed", "cancelled", "completed"):
            with self.subTest(state=state):
                with patch.object(unattended, "http_json", return_value={"status": state}) as progress:
                    with self.assertRaises(RuntimeError):
                        unattended.await_analysis(progress_id, {}, {}, "http://127.0.0.1:1")
                    self.assertTrue(progress.call_args.args[0].endswith("/job%2Ffixture"))
        with self.assertRaisesRegex(RuntimeError, "invalid"):
            unattended.await_analysis({"detail": "invalid"}, {}, {}, "http://127.0.0.1:1")
        record = {}
        fixture = analysis_fixture()
        with patch.object(unattended, "http_json", return_value={"status": "completed", "result": fixture}):
            unattended.await_analysis(progress_id, {"text_llm_enabled": "true"}, record, "http://127.0.0.1:1")
        self.assertEqual(record["terminal_result"], fixture)

    def test_main_preserves_summary_choice_and_stops_after_unknown_second_request(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project = root / "repo"
            project.mkdir()
            (project / "VideoContextEngine_v3.19.py").touch()
            video = root / "tiny.mp4"
            video.write_bytes(b"synthetic")
            out = root / "runs"
            argv = ["benchmark", "--video", str(video), "--project", str(project), "--results-dir", str(out)]
            props = {key: {"type": "integer"} for key in ("vlm_resolution", "keyframes_per_scene")}
            props.update({"generate_summary": {"default": True}, "skip_audio": {"default": True}})
            base = {"generate_summary": False, "skip_audio": True, "skip_visual": True}
            plan = [("baseline", {}), ("next", {"keyframes_per_scene": 4}), ("last", {"keyframes_per_scene": 5})]
            with (
                patch.object(sys, "argv", argv), patch.object(Path, "home", return_value=root),
                patch.object(unattended, "http_json", return_value=base),
                patch.object(unattended, "openapi_fields", return_value=props),
                patch.object(unattended, "make_plan", return_value=plan),
                patch.object(unattended, "post_form", side_effect=[analysis_fixture(), TimeoutError("fixture timeout")]) as post,
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()),
            ):
                result = unattended.main()
            self.assertEqual(result, 1)
            self.assertEqual(post.call_count, 2)
            self.assertEqual(post.call_args_list[0].args[1]["generate_summary"], "false")
            self.assertEqual(json.loads((out / "002_next.json").read_text())["request_outcome"], "unknown")
            summary = json.loads((out / "summary.json").read_text())
            self.assertEqual((summary["completed"], summary["errors"], summary["not_run"]), (1, 1, 1))


class FullBenchmarkTests(unittest.TestCase):
    def test_http_200_without_requested_stages_fails_but_saves_the_response(self):
        fixture = analysis_fixture()
        fixture["text_llm"] = {"status": "failed", "error": "fixture failure"}

        def terminal_reply(api, fields, video, boundary, state):
            state.update(http_status=200, body=json.dumps(fixture).encode(), done=True)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "tiny.mp4"
            video.write_bytes(b"synthetic")
            with patch.object(full, "send_analysis", terminal_reply), contextlib.redirect_stdout(io.StringIO()):
                result = full.run_one(
                    key="baseline", label="Baseline", overrides={}, base_fields={"text_llm_enabled": True},
                    properties={}, api_url="http://127.0.0.1:1", video=video, run_root=root, log_path=None,
                    port=1, poll_seconds=0.5, pow_cmd=None, pow_mode="not sampled",
                    progress_template="/api/v1/progress/{job_id}", index=1, total=1,
                )
            artifact = root / "01_baseline/response.json"
            self.assertEqual(json.loads(artifact.read_text()), fixture)
            self.assertNotEqual(result["status"], "completed")

    def test_stage_evidence_is_checked_independently(self):
        fields = {"skip_audio": False, "skip_visual": False, "text_llm_enabled": True,
                  "enable_apple_ocr": True, "generate_summary": True}
        self.assertIsNone(full.required_stage_problem(analysis_fixture(), fields))
        for stage, patch_payload, expected in (
            ("ASR", lambda data: data["meta"]["timings"].pop("whisper"), "ASR"),
            ("VLM fallback", lambda data: data["meta"].update(params={"run_vlm": False}), "VLM"),
            ("Apple OCR", lambda data: data["meta"]["timings"]["apple_ocr"].update(inference_time=0), "Apple OCR"),
            ("summary", lambda data: data["meta"].update(global_summary=""), "Сводка"),
            ("non-text summary", lambda data: data["meta"].update(global_summary=42), "Сводка"),
        ):
            with self.subTest(stage=stage):
                fixture = analysis_fixture()
                patch_payload(fixture)
                self.assertIn(expected, full.required_stage_problem(fixture, fields))
        # Historical responses can still be audited with their original explicit request.
        historic_fields = {**fields, "enable_ffmpeg_ocr": True}
        historical = analysis_fixture()
        self.assertIsNone(full.required_stage_problem(historical, historic_fields))
        historical["meta"]["timings"]["ffmpeg_ocr"]["message"] = "one frame failed"
        self.assertIn("FFmpeg OCR", full.required_stage_problem(historical, historic_fields))


class ObserverLogSelectionTests(unittest.TestCase):
    def test_observers_ignore_existing_historical_logs_when_no_log_is_requested(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            stale = root / "previous log.txt"
            stale.write_text("previous run\n")
            for reader in (legacy_observer, observer):
                with self.subTest(reader=reader.__name__), patch.object(reader, "LOG_CANDIDATES", [stale], create=True):
                    self.assertIsNone(reader.find_log(None))
                    self.assertIsNone(reader.find_log(str(root / "missing log.txt")))

    def test_observers_keep_the_explicit_optional_log_and_only_read_appended_lines(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            current = root / "explicit log.txt"
            current.write_text("before observation\n")
            offset = current.stat().st_size
            with current.open("a") as stream:
                stream.write("during observation\n")
            for reader in (legacy_observer, observer):
                with self.subTest(reader=reader.__name__):
                    target = root / f"{reader.__name__}.jsonl"
                    self.assertEqual(reader.drain_server_log(None, 0, target), 0)
                    self.assertFalse(target.exists())
                    source = reader.find_log(str(current))
                    self.assertEqual(source, current)
                    self.assertEqual(reader.drain_server_log(source, offset, target), current.stat().st_size)
                    self.assertEqual([json.loads(line)["line"] for line in target.read_text().splitlines()],
                                     ["during observation"])


class BackendSettingsTests(unittest.TestCase):
    def test_only_changed_settings_are_restored_after_verified_http_terminal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = {"url": "http://127.0.0.1:1/api/v1/ui-settings", "dispatched": True, "terminal": True}
            args = SimpleNamespace(api_url="http://127.0.0.1:1")
            active = {"runtime_profile": "mlx_parallel", "enable_mlx_whisper": True,
                      "recognition_language_options": ["mock"], "unrelated": "original"}
            changed = {**active, "runtime_profile": "baseline_mps_sequential", "enable_mlx_whisper": False}
            final = dict(active, unrelated="changed by another client")
            with (
                patch.object(observer, "listener_generation", return_value=(321, "fixture pid")),
                patch.object(observer, "active_ui_settings", side_effect=[changed, changed, final]),
                patch.object(observer, "post_json", return_value=(200, {"ok": True})) as post,
            ):
                self.assertEqual(observer.begin_backend_change(
                    args, root, state, active, {"runtime_profile": "baseline_mps_sequential"},
                ), changed)
                self.assertTrue(observer.finish_backend_change(args, root, state))
            self.assertEqual([call.args[1] for call in post.call_args_list], [
                {"runtime_profile": "baseline_mps_sequential", "enable_mlx_whisper": False},
                {"runtime_profile": "mlx_parallel", "enable_mlx_whisper": True},
            ])
            self.assertEqual(json.loads((root / "settings_restore.json").read_text())["status"], "restored")

    def test_unknown_request_or_replaced_process_never_writes_settings(self):
        for terminal, generation, active, expected in (
            (False, (321, "old"), {"inference_backend": "llama_cpp_metal"}, "held_unknown_analysis"),
            (True, (321, "replaced"), {"inference_backend": "llama_cpp_metal"}, "unverified"),
            (True, (321, "old"), {"inference_backend": "changed upstream"}, "unverified"),
        ):
            with self.subTest(expected=expected, generation=generation):
                with tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    state = {
                        "url": "http://127.0.0.1:1/api/v1/ui-settings", "owner": (321, "old"),
                        "original": {"inference_backend": "mlx_metal"},
                        "requested": {"inference_backend": "llama_cpp_metal"},
                        "dispatched": True, "terminal": terminal,
                    }
                    with (
                        patch.object(observer, "listener_generation", return_value=generation),
                        patch.object(observer, "active_ui_settings", return_value=active),
                        patch.object(observer, "post_json") as post,
                    ):
                        self.assertFalse(observer.finish_backend_change(
                            SimpleNamespace(api_url="http://127.0.0.1:1"), root, state,
                        ))
                    post.assert_not_called()
                    self.assertEqual(json.loads((root / "settings_restore.json").read_text())["status"], expected)

    def test_unknown_settings_write_is_not_followed_by_analysis_or_restore(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            args = SimpleNamespace(api_url="http://127.0.0.1:1")
            state = {"url": args.api_url + "/api/v1/ui-settings", "dispatched": False, "terminal": False}
            active = {"runtime_profile": "mlx_parallel", "enable_mlx_whisper": True}
            with (
                patch.object(observer, "listener_generation", return_value=(321, "fixture pid")),
                patch.object(observer, "post_json", side_effect=TimeoutError("fixture")) as post,
            ):
                with self.assertRaises(TimeoutError):
                    observer.begin_backend_change(args, root, state, active, {"runtime_profile": "baseline_mps_sequential"})
                self.assertFalse(observer.finish_backend_change(args, root, state))
            post.assert_called_once()
            self.assertEqual(json.loads((root / "settings_restore.json").read_text())["status"], "held_unknown_settings")

    def test_listener_uses_requested_loopback_endpoint(self):
        with patch.object(observer, "pids_listening", return_value=[123]) as pids:
            self.assertEqual(observer.get_listener_pids("http://127.0.0.1:48973"), [123])
            self.assertEqual(pids.call_args.args[0], observer.local_listener_endpoint("http://127.0.0.1:48973"))
            self.assertEqual(observer.get_listener_pids("http://example.invalid:48973"), [])
            self.assertEqual(pids.call_count, 1)


class NativeToolValidationTests(unittest.TestCase):
    def test_ffmpeg_diagnostic_does_not_execute_a_launcher_without_resolve_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = root / "Fixture.app"
            launcher = app / "Contents/Resources/start_server.command"
            launcher.parent.mkdir(parents=True)
            launcher.write_text('#!/bin/bash\n: > "$FIXTURE_SENTINEL"\n')
            sentinel = root / "launched"
            env = dict(os.environ, VCE_APP=str(app), FIXTURE_SENTINEL=str(sentinel))
            result = subprocess.run(["/bin/bash", str(ROOT / "scripts/repair_vce_ffmpeg_path.command")],
                                    env=env, capture_output=True, text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Launcher требует обновления", result.stderr)
            self.assertFalse(sentinel.exists())

    def test_mtmd_hook_failure_restores_existing_bytes_and_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            site = root / "site"
            site.mkdir()
            module = site / "vce_mtmd_loader_fix.py"
            module.write_bytes(b"previous module")
            module.chmod(0o744)
            with patch.object(installer, "verify_hook", side_effect=RuntimeError("fixture ABI failure")):
                with self.assertRaisesRegex(RuntimeError, "fixture ABI failure"):
                    installer.install_hook(site, root / "backup")
            self.assertEqual(module.read_bytes(), b"previous module")
            self.assertEqual(stat.S_IMODE(module.stat().st_mode), 0o744)
            self.assertCountEqual(site.iterdir(), [module])
            backup, = (root / "backup").glob("*/vce_mtmd_loader_fix.py")
            self.assertEqual(backup.read_bytes(), module.read_bytes())
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o744)

    def test_mtmd_refuses_system_prefix_and_indirect_site_packages(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            env = root / "env"
            site = env / "site"
            site.mkdir(parents=True)
            (env / "pyvenv.cfg").touch()
            link = root / "indirect"
            link.symlink_to(site, target_is_directory=True)
            self.assertEqual(installer.venv_site_packages(env, root, site), site)
            for prefix, base, location in ((env, env, site), (env, root, link)):
                with self.assertRaises(ValueError):
                    installer.venv_site_packages(prefix, base, location)
            with patch.object(installer, "verify_hook", return_value={"status": "passed"}):
                self.assertEqual(installer.install_hook(site, root / "backup", verify_only=True)["status"], "passed")
            self.assertEqual(list(site.iterdir()), [])
            self.assertFalse((root / "backup").exists())

    def test_smoke_requires_exact_stop_and_json(self):
        valid = '{"ok":true,"backend":"llama.cpp"}'
        smoke.strict_result(valid, "stop")
        for raw, stop in (
            (valid, "length"), ("Here is JSON: " + valid, "stop"),
            ("```json\n" + valid + "\n```", "stop"), (valid + " {}", "stop"),
            ('{"ok":true,"ok":true,"backend":"llama.cpp"}', "stop"),
            ('{"ok":1,"backend":"llama.cpp"}', "stop"), ('{"ok":true}', "stop"),
        ):
            with self.subTest(raw=raw, stop=stop):
                with self.assertRaises(ValueError):
                    smoke.strict_result(raw, stop)

    def test_smoke_model_does_not_substitute_a_same_named_wrong_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            snapshot = root / "models--gguf--Qwen3.5-9B-GGUF/snapshots"
            wrong = snapshot / "other" / smoke.MODEL_FILENAME
            wrong.parent.mkdir(parents=True)
            wrong.touch()
            with patch.dict(smoke.os.environ, {"HF_HUB_CACHE": temp}):
                with self.assertRaises(FileNotFoundError):
                    smoke.find_model()
                exact = snapshot / smoke.MODEL_REVISION / smoke.MODEL_FILENAME
                exact.parent.mkdir()
                exact.touch()
                self.assertEqual(smoke.find_model(), exact)


if __name__ == "__main__":
    unittest.main()
