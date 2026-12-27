from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "vce_full_profile_benchmark.py"
SPEC = importlib.util.spec_from_file_location("vce_full_profile_benchmark", SCRIPT)
BENCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BENCH)


class VCEFullProfileBenchmarkTests(unittest.TestCase):
    def test_omitted_log_never_selects_an_existing_historical_file(self):
        with tempfile.TemporaryDirectory() as temp:
            historical = Path(temp) / "previous-run.log"
            historical.write_text("historical")
            with patch.object(BENCH, "LOG_CANDIDATES", [historical], create=True):
                self.assertIsNone(BENCH.pick_log(None))

    def test_explicit_log_must_belong_to_the_current_listener_and_be_writable(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "current log.log"
            log.write_text("baseline")
            with patch.object(BENCH, "http_json", return_value=(200, {"pid": 123}, "")), \
                    patch.object(BENCH, "get_listener_pids", return_value=[123]) as listeners, \
                    patch.object(BENCH, "run_command", return_value=(0, "p123\nf3\nar\n", "")) as lsof:
                with self.assertRaisesRegex(RuntimeError, "--server-log"):
                    BENCH.pick_log(str(log))
                lsof.return_value = (0, "p123\nf1\naw\n", "")
                source = BENCH.pick_log(str(log))
                self.assertEqual((source.path, source.pid), (log.resolve(), 123))
                self.assertEqual((source.device, source.inode), (log.stat().st_dev, log.stat().st_ino))
                self.assertEqual(lsof.call_args.args[0][-2:], ["--", str(log.resolve())])
                listeners.return_value = [123, 456]
                with self.assertRaisesRegex(RuntimeError, "--server-log"):
                    BENCH.pick_log(str(log))
            with self.assertRaisesRegex(RuntimeError, "--server-log"):
                BENCH.pick_log(str(Path(temp) / "missing.log"))

    def test_log_capture_does_not_read_a_rotated_file_or_a_new_listener(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            log = base / "server.log"
            log.write_text("previous\n")
            target = base / "delta.log"
            with patch.object(BENCH, "http_json", return_value=(200, {"pid": 123}, "")), \
                    patch.object(BENCH, "get_listener_pids", return_value=[123]), \
                    patch.object(BENCH, "run_command", return_value=(0, "p123\nf1\naw\n", "")):
                source = BENCH.pick_log(str(log))
            before = log.stat().st_size
            with log.open("a") as out:
                out.write("current\n")
            offset, error = BENCH.drain_server_log(source, before, target, [123])
            self.assertIsNone(error)
            self.assertEqual(target.read_text(), "current\n")
            self.assertIsNotNone(BENCH.drain_server_log(source, offset, target, [456])[1])
            log.write_text("truncated\n")
            self.assertIsNotNone(BENCH.drain_server_log(source, offset, target, [123])[1])
            log.rename(base / "rotated.log")
            log.write_text("foreign\n")
            self.assertIsNotNone(BENCH.drain_server_log(source, offset, target, [123])[1])
            self.assertEqual(target.read_text(), "current\n")

    def test_quality_profile_is_hardware_aware_and_keeps_ocr(self):
        keys = {
            "analysis_mode", "skip_audio", "skip_visual", "vlm_model", "whisper_model",
            "vlm_resolution", "scene_threshold", "min_scene_duration", "max_scene_duration",
            "keyframes_per_scene", "vlm_max_tokens_scene", "vlm_max_tokens_summary",
            "enable_apple_ocr", "enable_ffmpeg_ocr",
            "whisper_acceleration", "enable_audio_features", "generate_summary", "generate_txt",
            "generate_json", "word_timestamps", "text_llm_enabled", "enable_stage_timing",
            "enable_ocr_cache", "runtime_profile",
            "response_format", "text_llm_max_tokens", "job_id",
        }
        properties = {key: {} for key in keys}
        active = {"ffmpeg_ocr_available": True}
        fields, missing = BENCH.build_base_fields(properties, active, 32 * 1024**3)
        self.assertEqual(missing, [])
        self.assertEqual(fields["vlm_resolution"], 1280)
        self.assertEqual(fields["keyframes_per_scene"], 1)
        self.assertTrue(fields["enable_apple_ocr"])
        self.assertNotIn("enable_ffmpeg_ocr", fields)
        self.assertNotIn("ffmpeg_ocr_workers", fields)
        self.assertNotIn("ffmpeg_ocr_interval", fields)
        self.assertTrue(fields["enable_stage_timing"])
        for retired in ("enable_adaptive_keyframes", "enable_fast_scene_detection"):
            old_fields, _ = BENCH.build_base_fields({**properties, retired: {"default": True}},
                                                    {**active, retired: True}, 32 * 1024**3)
            self.assertNotIn(retired, old_fields)
        self.assertFalse(fields["generate_txt"])
        self.assertFalse(fields["generate_json"])

    def test_retired_ocr_is_not_resent_or_silently_enabled(self):
        keys = ("enable_apple_ocr", "enable_ffmpeg_ocr", "ffmpeg_ocr_workers",
                "ffmpeg_ocr_interval", "ffmpeg_ocr_timeout", "tesseract_timeout")
        properties = {key: {} for key in keys}
        old = {"enable_ffmpeg_ocr": False, "ffmpeg_ocr_workers": 4, "ffmpeg_ocr_interval": 2}
        fields, _ = BENCH.build_base_fields(properties, old, 32 * 1024**3)
        self.assertEqual(fields, {"enable_apple_ocr": True})
        self.assertEqual(old["ffmpeg_ocr_workers"], 4)
        with self.assertRaisesRegex(ValueError, "OCR удалён"):
            BENCH.build_base_fields(properties, {**old, "enable_ffmpeg_ocr": True}, 32 * 1024**3)

    def test_baseline_does_not_validate_experiment_controls(self):
        self.assertEqual([row[0] for row in BENCH.build_plan({}, {}, baseline_only=True)], ["baseline"])
        with self.assertRaisesRegex(RuntimeError, "enable_ocr_cache"):
            BENCH.build_plan({}, {})

    def test_upload_worker_reports_failure_before_opening_connection(self):
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "missing.mp4"
            state = {}
            BENCH.send_analysis("http://127.0.0.1:1", {}, video, "test-boundary", state)
            self.assertTrue(state["done"])
            self.assertIn("FileNotFoundError", state["transport_error"])
            self.assertNotIn("http_status", state)

    def test_runtime_table_uses_whisper_backend_and_device_from_the_response(self):
        for backend, device in (("pytorch_whisper", "mps"), ("mlx_whisper", "cpu"), (None, None)):
            with self.subTest(backend=backend, device=device):
                payload = {"meta": {"timings": {"whisper": {"backend": backend, "device": device}}}}
                row, = BENCH.runtime_stage_rows("baseline", "Baseline", payload, {"whisper_inference": 1})
                self.assertEqual(row["processor"], device or "unknown")
                self.assertIn(backend or "unknown", row["acceleration_or_method"])

    def test_smaller_memory_uses_conservative_vlm_resolution(self):
        properties = {key: {} for key in ("vlm_resolution", "enable_ffmpeg_ocr")}
        fields, _ = BENCH.build_base_fields(properties, {"ffmpeg_ocr_available": False}, 16 * 1024**3)
        self.assertEqual(fields["vlm_resolution"], 768)
        self.assertNotIn("enable_ffmpeg_ocr", fields)

    def test_experiments_are_one_factor_at_a_time_then_combined(self):
        properties = {key: {} for key in (
            "keyframes_per_scene", "enable_ocr_cache",
            "runtime_profile",
        )}
        plan = BENCH.build_plan({}, properties)
        self.assertEqual([item[0] for item in plan], [
            "baseline", "ocr_cache", "mlx_parallel", "all_experiments",
        ])
        self.assertEqual(plan[1][2], {"enable_ocr_cache": True})
        self.assertEqual(plan[2][2], {"runtime_profile": "mlx_parallel"})
        self.assertEqual(plan[3][2], {"enable_ocr_cache": True, "runtime_profile": "mlx_parallel"})

    def test_multipart_content_length_matches_file_and_boundaries(self):
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "video.mp4"
            video.write_bytes(b"sample-video-bytes")
            prefix, closing, length = BENCH.build_multipart({"skip_audio": False}, video, "boundary", "job")
            self.assertIn(b'name="skip_audio"', prefix)
            self.assertIn(b'name="video_file"', prefix)
            self.assertEqual(length, len(prefix) + video.stat().st_size + len(closing))
            self.assertTrue(closing.endswith(b"--boundary--\r\n"))

    def test_stage_metrics_expose_cpu_gpu_overlap(self):
        payload = {
            "meta": {
                "process_time": 15,
                "scene_count": 4,
                "timings": {
                    "whisper": {"load_time": 1, "inference_time": 4},
                    "vlm": {"load_time": 2, "inference_time": 8},
                    "parallelism": {"whisper_vlm_overlap_seconds": 3.5},
                    "stage_diagnostics": {"scene_detection_seconds": 0.5},
                },
            },
            "text_llm": {"inference_time": 2.5},
        }
        stages, _ = BENCH.stage_metrics(payload)
        self.assertEqual(stages["scene_detection"], 0.5)
        self.assertEqual(stages["whisper_inference"], 4.0)
        self.assertEqual(stages["vlm_inference"], 8.0)
        self.assertEqual(stages["cpu_whisper_gpu_vlm_overlap"], 3.5)
        self.assertEqual(stages["text_llm"], 2.5)

    def test_transcript_word_count_is_a_coverage_metric(self):
        payload = {"segments": [{"audio_transcript": "Тестовый русский текст"}, {"audio_transcript": "ещё слова"}]}
        self.assertEqual(BENCH.count_transcript_words(payload), 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
