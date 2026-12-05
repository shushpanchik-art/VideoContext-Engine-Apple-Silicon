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
            (None, None, 125, 125, 42, 0, 42),
            (True, True, 3, 0, 0, 1, 1),
        ):
            with self.subTest(first=first, second=second, preflight=preflight, diagnostic=diagnostic):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    for name, value in (("run1_mlx_metal", first), ("run2_llama_cpp_metal", second)):
                        if value is not None:
                            path = root / name / "request_settings.json"
                            path.parent.mkdir()
                            path.write_text(json.dumps({"effective_fields": {"enable_ocr_cache": value}}))
                    env = dict(os.environ, PY=sys.executable, OUT_ROOT=tmp, VIDEO="fixture.mp4",
                               MTMD_INSTALLER_BLOB_SHA="fixture", MTMD_PREFLIGHT_EXIT=str(preflight),
                               RUN1_EXIT=str(stage1), RUN2_EXIT=str(stage2), RUN2_DIAGNOSTIC=str(diagnostic))
                    result = subprocess.run(["bash", "-c", tail], env=env, capture_output=True, text=True)
                    summary = json.loads((root / "ab_summary.json").read_text())
                    self.assertIs(summary["comparison_result_valid"], expected == 0)
                    self.assertEqual(result.returncode, expected, result.stderr)
