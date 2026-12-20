import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


LAUNCHER = Path(__file__).resolve().parents[1] / "tools/bench/vce_run_nsrspec_ab.command"


class NSRComparisonExitTests(unittest.TestCase):
    def test_exit_matches_saved_verdict(self):
        source = LAUNCHER.read_text(encoding="utf-8")
        start = source.index('"$PY" - "$OUT_ROOT/ab_summary.json"')
        # Run only real finalization, not startup, downloads or benchmarking.
        tail = "set -e\nnote() { :; }\n" + source[start:]
        for first, second, stage1, stage2, preflight, diagnostic, expected in (
            (True, True, 0, 0, 0, 0, 0),
            (False, False, 0, 0, 0, 0, 0),
            (True, False, 0, 0, 0, 0, 1),
            (True, None, 0, 0, 0, 0, 1),
            (True, "foreign_backend", 0, 0, 0, 0, 1),
            (True, "foreign_run", 0, 0, 0, 0, 1),
            (True, "restore_blocked", 0, 0, 0, 0, 1),
            (True, "flat_legacy", 0, 0, 0, 0, 1),
            (None, None, 125, 125, 42, 0, 42),
            (True, True, 3, 0, 0, 1, 1),
        ):
            with self.subTest(first=first, second=second, preflight=preflight, diagnostic=diagnostic):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    for name, backend, value in (
                        ("run1_mlx_metal", "mlx_metal", first), ("run2_llama_cpp_metal", "llama_cpp_metal", second),
                    ):
                        if value is None:
                            continue
                        watchdog = root / name / "watchdog_fixture"
                        observation = watchdog / "observed_runs" / "run_fixture"
                        if value == "foreign_run":
                            observation = root / "run_foreign"
                        if value == "flat_legacy":
                            observation = root / name
                        observation.mkdir(parents=True)
                        request = {"inference_backend": backend if value != "foreign_backend" else "mlx_metal",
                                   "effective_fields": {
                                       "enable_ocr_cache": True if isinstance(value, str) else value,
                                       "visual_user_prompt": "synthetic visual prompt",
                                       "summary_user_prompt": "synthetic summary prompt",
                                   }}
                        job = "fixture-" + backend
                        request.update(job_id=job, backend_settings={"inference_backend": backend})
                        (observation / "active_server_settings_snapshot.json").write_text(json.dumps({
                            **request["backend_settings"], "text_llm_name_reconciliation_prompt": "synthetic name prompt",
                        }))
                        (observation / "run_metadata.json").write_text(json.dumps({
                            "job_id": job, "inference_backend": backend, "observer_profile": "nsrspec",
                            "video_sha256": "a" * 64,
                        }))
                        (observation / "request_settings.json").write_text(json.dumps(request))
                        status = "conflict" if value == "restore_blocked" else "restored"
                        (observation / "settings_restore.json").write_text(json.dumps({"status": status}))
                        if value != "flat_legacy":
                            watchdog.mkdir(parents=True, exist_ok=True)
                            (watchdog / "watchdog_summary.json").write_text(json.dumps({
                                "runner_exit_code": 0, "observed_run_directory": str(observation),
                            }))
                    env = dict(os.environ, PY=sys.executable, OUT_ROOT=tmp, VIDEO="fixture.mp4",
                               MTMD_INSTALLER_BLOB_SHA="fixture", MTMD_PREFLIGHT_EXIT=str(preflight),
                               RUN1_EXIT=str(stage1), RUN2_EXIT=str(stage2), RUN2_DIAGNOSTIC=str(diagnostic))
                    result = subprocess.run(["bash", "-c", tail], env=env, capture_output=True, text=True)
                    summary = json.loads((root / "ab_summary.json").read_text())
                    self.assertIs(summary["comparison_result_valid"], expected == 0)
                    self.assertEqual(result.returncode, expected, result.stderr)
