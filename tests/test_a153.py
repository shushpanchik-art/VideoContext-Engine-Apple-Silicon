"""Exercise the A/B launcher finalizer only, with local synthetic receipts."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.bench import vce_observed_llama_cpp_run as observer

LAUNCHER = ROOT / "tools/bench/vce_run_nsrspec_ab.command"


class Comparison(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.runs = []
        for index, backend in enumerate(("mlx_metal", "llama_cpp_metal"), 1):
            watchdog = self.root / f"run{index}_{backend}" / "watchdog_fixture"
            run = watchdog / "observed_runs" / "run_pair"
            run.mkdir(parents=True)
            self.runs.append(run)
            job = f"job{index}"
            backend_fields = observer.build_backend_settings(backend, "nsrspec")
            self.write(watchdog, "watchdog_summary", dict(runner_exit_code=0, observed_run_directory=str(run)))
            self.write(run, "request_settings", dict(job_id=job, inference_backend=backend,
                       backend_settings=backend_fields, effective_fields=dict(job_id=job,
                       recognition_languages_json=["ru", "en"], inference_backend=backend,
                       enable_ocr_cache=True, skip_visual=False, vlm_resolution=720,
                       visual_user_prompt="synthetic visual prompt", summary_user_prompt="synthetic summary prompt")))
            self.write(run, "active_server_settings_snapshot", dict(backend_fields, visual_user_prompt="original",
                       text_llm_name_reconciliation_prompt="synthetic name prompt"))
            self.write(run, "settings_restore", {"status": "restored"})
            self.write(run, "run_metadata", dict(job_id=job, inference_backend=backend, observer_profile="nsrspec",
                                                  video_sha256=hashlib.sha256(b"same").hexdigest()))

    def write(self, folder, name, value):
        (folder / (name + ".json")).write_text(json.dumps(value))

    def edit(self, name, **values):
        folder = self.runs[1]
        data = json.loads((folder / (name + ".json")).read_text())
        for key, value in values.items():
            if isinstance(value, dict):
                data[key].update(value)
            else:
                data[key] = value
        self.write(folder, name, data)

    def finish(self, expected):
        source = LAUNCHER.read_text()
        tail = source[source.index('"$PY" - "$OUT_ROOT/ab_summary.json"'):]
        env = dict(os.environ, PY=sys.executable, OUT_ROOT=str(self.root), VIDEO="same-path.mp4",
                   MTMD_INSTALLER_BLOB_SHA="fixture", MTMD_PREFLIGHT_EXIT="0",
                   RUN1_EXIT="0", RUN2_EXIT="0", RUN2_DIAGNOSTIC="0")
        result = subprocess.run(["bash", "-c", "set -e\n" + tail], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0 if expected else 1, result.stderr)
        summary = json.loads((self.root / "ab_summary.json").read_text())
        self.assertIs(summary["comparison_result_valid"], expected)
        return summary

    def test_same_media_different_job_and_backend(self):
        result = self.finish(True)
        self.assertEqual(result["comparison_input_evidence_status"], "verified_match")
        self.assertEqual(result["comparison_missing_inputs"], {})

    def test_same_path_different_bytes(self):
        self.edit("run_metadata", video_sha256=hashlib.sha256(b"changed").hexdigest())
        self.assertFalse(self.finish(False)["video_sha256_match"])

    def test_missing_or_malformed_digest(self):
        for digest in (None, "bad", "", "x"*64):
            with self.subTest(digest=digest):
                self.edit("run_metadata", video_sha256=digest)
                self.finish(False)

    def test_changed_form(self):
        self.edit("request_settings", effective_fields={"recognition_languages_json": ["en", "ru"]})
        self.assertFalse(self.finish(False)["comparison_parameters_match"])

    def test_changed_explicit_prompt(self):
        self.edit("request_settings", effective_fields={"visual_user_prompt": "different synthetic prompt"})
        result = self.finish(False)
        self.assertEqual(result["comparison_input_evidence_status"], "known_mismatch")
        self.assertEqual(result["comparison_known_mismatches"], ["visual_user_prompt"])
        self.assertNotIn("different synthetic prompt", json.dumps(result))

    def omit_analysis_prompts(self):
        for folder in self.runs:
            path = folder / "request_settings.json"
            request = json.loads(path.read_text())
            for key in ("visual_user_prompt", "summary_user_prompt"):
                del request["effective_fields"][key]
            self.write(folder, "request_settings", request)

    def test_default_observer_is_incomplete_even_if_snapshot_has_prompt(self):
        self.omit_analysis_prompts()
        self.edit("active_server_settings_snapshot", summary_user_prompt="unsupported snapshot-only evidence")
        result = self.finish(False)
        self.assertTrue(result["comparison_receipts_complete"])
        self.assertEqual(result["comparison_input_evidence_status"], "evidence_incomplete")
        self.assertIsNone(result["comparison_parameters_match"])
        self.assertTrue(result["video_sha256_match"])
        self.assertEqual(result["comparison_known_mismatches"], [])
        self.assertEqual(result["comparison_missing_inputs"], {
            run: ["visual_user_prompt", "summary_user_prompt"] for run in ("run1", "run2")
        })
        self.assertNotIn("unsupported snapshot-only evidence", json.dumps(result))

    def test_known_video_mismatch_kept_even_if_prompts_are_missing(self):
        self.omit_analysis_prompts()
        self.edit("run_metadata", video_sha256=hashlib.sha256(b"other").hexdigest())
        result = self.finish(False)
        self.assertEqual(result["comparison_input_evidence_status"], "known_mismatch")
        self.assertEqual(result["comparison_known_mismatches"], ["video_sha256"])
        self.assertIn("run1", result["comparison_missing_inputs"])

    def test_empty_explicit_prompt_is_not_proof_of_effective_default(self):
        self.edit("request_settings", effective_fields={"summary_user_prompt": ""})
        result = self.finish(False)
        self.assertEqual(result["comparison_input_evidence_status"], "evidence_incomplete")
        self.assertEqual(result["comparison_missing_inputs"], {"run2": ["summary_user_prompt"]})

    def test_changed_persisted_name_prompt(self):
        self.edit("active_server_settings_snapshot", text_llm_name_reconciliation_prompt="different synthetic name prompt")
        result = self.finish(False)
        self.assertTrue(result["comparison_receipts_complete"])
        self.assertFalse(result["comparison_parameters_match"])
        self.assertNotIn("different synthetic name prompt", json.dumps(result))

    def test_missing_name_prompt_is_not_a_proven_comparison_even_for_two_receipts(self):
        for folder in self.runs:
            path = folder / "active_server_settings_snapshot.json"
            active = json.loads(path.read_text())
            del active["text_llm_name_reconciliation_prompt"]
            self.write(folder, "active_server_settings_snapshot", active)
        result = self.finish(False)
        self.assertTrue(result["comparison_receipts_complete"])
        self.assertEqual(result["comparison_input_evidence_status"], "evidence_incomplete")
        self.assertEqual(result["comparison_missing_inputs"], {
            run: ["text_llm_name_reconciliation_prompt"] for run in ("run1", "run2")
        })

    def test_wrong_metadata_for_request(self):
        self.edit("run_metadata", job_id="job1")
        self.finish(False)

    def test_changed_common_backend_setting(self):
        self.edit("request_settings", backend_settings={"whisper_model": "other"})
        self.finish(False)

    def test_cache_flag_not_cache_activity(self):
        for folder, hit in zip(self.runs, (True, False)):
            self.write(folder, "stage_timings", {"apple_ocr": {"cache_hit": hit}})
        result = self.finish(True)
        self.assertTrue(result["ocr_cache_values_match"])
        self.assertIn("ocr_cache_state_match", result)
        self.assertIsNone(result["ocr_cache_state_match"])

    def test_digest_describes_uploaded_bytes_even_if_source_is_replaced(self):
        video = self.root / "sample.mp4"
        video.write_bytes(b"original")
        settings = self.root / "settings.json"
        settings.write_text("{}")
        active = {"inference_backend": "mlx_metal"}
        reply = io.BytesIO(json.dumps({"meta": {"params": active, "scene_count": 1},
                                        "segments": [{}]}).encode())
        reply.status = 200
        def replace_after_buffering(path):
            path.write_bytes(b"replacement")
            return 10
        with (patch.object(sys, "argv", ["observe", "--settings", str(settings), "--video", str(video),
                     "--out-root", str(self.root), "--inference-backend", "mlx_metal"]),
              patch.object(observer.platform, "system", return_value="Darwin"),
              patch.object(observer, "request_json", return_value=(200, {})),
              patch.object(observer, "active_ui_settings", return_value=active),
              patch.object(observer, "get_form_schema", return_value=({}, "")),
              patch.object(observer, "get_listener_pids", return_value=[]),
              patch.object(observer, "ffprobe_duration", side_effect=replace_after_buffering),
              patch.object(observer, "memory_pressure_snapshot", return_value=""),
              patch.object(observer, "process_snapshot", return_value=[]),
              patch.object(observer.urllib.request, "urlopen", return_value=reply) as post,
              patch.object(observer.threading, "Thread", side_effect=lambda target, **kw:
                           SimpleNamespace(start=target, join=lambda **k: None)),
              redirect_stdout(io.StringIO())):
            self.assertEqual(observer.main(), 0)
        self.assertIn(b"original", post.call_args.args[0].data)
        meta = json.loads(next(self.root.glob("run_*/run_metadata.json")).read_text())
        self.assertEqual(meta["video_sha256"], hashlib.sha256(b"original").hexdigest())
        self.assertEqual(meta["video_bytes"], len(b"original"))


if __name__ == "__main__":
    unittest.main()
