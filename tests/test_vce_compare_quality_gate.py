import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

TARGET = Path(__file__).resolve().parents[1] / "scripts/vce_compare_runs.py"
SPEC = importlib.util.spec_from_file_location("vce_compare", TARGET)
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class ExplicitProfileControls(unittest.TestCase):
    def test_preserves_explicit_full_flags(self):
        out = runner.effective_settings({}, {"analysis_mode": "full", "skip_audio": True, "skip_visual": True})
        self.assertEqual((out["skip_audio"], out["skip_visual"]), ("true", "true"))

    def test_preserves_inherited_profile_flags_and_cache(self):
        base = {"analysis_mode": "full", "skip_audio": True, "skip_visual": True,
                "enable_ocr_cache": True, "runtime_profile": "mlx_parallel"}
        out = runner.effective_settings(base, {})
        self.assertEqual((out["skip_audio"], out["skip_visual"], out["enable_ocr_cache"]), ("true", "true", "true"))
        self.assertEqual(out["runtime_profile"], "mlx_parallel")

    def test_rejects_conflicting_mode(self):
        with self.assertRaisesRegex(ValueError, "skip_audio"):
            runner.effective_settings({}, {"analysis_mode": "ocr_only", "skip_audio": False})
        with self.assertRaisesRegex(ValueError, "skip_visual"):
            runner.effective_settings({}, {"analysis_mode": "whisper_ocr", "skip_visual": False})

    def test_rejects_ambiguous_boolean(self):
        with self.assertRaisesRegex(ValueError, "skip_audio"):
            runner.effective_settings({}, {"skip_audio": "maybe"})


class AllProfilesPreflight(unittest.TestCase):
    def test_invalid_second_profile_never_posts_or_creates_results(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            (root / "input.mp4").write_bytes(b"synthetic")
            (root / "base.json").write_text("{}")
            (root / "profiles.json").write_text(json.dumps({"profiles": [
                {"name": "first"},
                {"name": "second", "settings": {"analysis_mode": "ocr_only", "skip_audio": False}},
            ]}))
            out = root / "out"
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.object(runner, "post_video", return_value=({"meta": {}}, 200, 1.0)) as posted, contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = runner.main(["--video", str(root / "input.mp4"), "--profiles", str(root / "profiles.json"), "--base-settings", str(root / "base.json"), "--out-dir", str(out)])
            self.assertEqual(rc, 2)
            posted.assert_not_called()
            self.assertFalse(out.exists())
            self.assertIn("skip_audio", stderr.getvalue())


    def test_unknown_upload_does_not_submit_later_profiles(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            (root / "input.mp4").write_bytes(b"synthetic")
            (root / "base.json").write_text("{}")
            (root / "profiles.json").write_text(json.dumps({"profiles": [{"name": "first"}, {"name": "second"}]}))
            out = root / "out"
            with (
                patch.object(runner, "post_video", side_effect=TimeoutError("fixture")) as post,
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()),
            ):
                rc = runner.main(["--video", str(root / "input.mp4"), "--profiles", str(root / "profiles.json"),
                                  "--base-settings", str(root / "base.json"), "--out-dir", str(out)])
            self.assertEqual(rc, 1)
            post.assert_called_once()
            self.assertEqual(json.loads((out / "runs/first/run.json").read_text())["request_outcome"], "unknown")
            self.assertFalse((out / "runs/second").exists())


class RequiredStageGate(unittest.TestCase):
    def run_fixture(self, payload, required, expected_status):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            (root / "input.mp4").write_bytes(b"synthetic")
            (root / "base.json").write_text("{}")
            (root / "profiles.json").write_text(json.dumps({"profiles": [{"name": "P", "settings": {
                "text_llm_enabled": required, "skip_audio": True, "skip_visual": True,
            }}]}))
            out = root / "out"
            with patch.object(runner, "post_video", return_value=(payload, 200, 1.0)), contextlib.redirect_stdout(io.StringIO()):
                rc = runner.main(["--video", str(root / "input.mp4"), "--profiles", str(root / "profiles.json"), "--base-settings", str(root / "base.json"), "--out-dir", str(out)])
            record = json.loads((out / "runs/p/run.json").read_text())
            self.assertEqual((rc, record["status"]), (0 if expected_status == "ok" else 1, expected_status))
            self.assertEqual(json.loads((out / "runs/p/result.json").read_text()), payload)

    def valid_response(self, **fields):
        return {"meta": {"scene_count": 1}, "segments": [{"start": 0, "end": 1}], **fields}

    def test_explicit_failed_is_not_ok(self):
        self.run_fixture(self.valid_response(text_llm={"status": "failed", "error": "fixture"}), True, "incomplete")

    def test_missing_required_stage_is_not_ok(self):
        self.run_fixture(self.valid_response(), True, "incomplete")

    def test_empty_result_is_not_ok_even_with_no_required_llm(self):
        self.run_fixture({}, False, "incomplete")

    def test_disabled_optional_stage_accepted(self):
        self.run_fixture(self.valid_response(text_llm={"status": "disabled"}), False, "ok")

    def test_successful_required_stage_accepted(self):
        self.run_fixture(self.valid_response(text_llm={"status": "success"}), True, "ok")


if __name__ == "__main__":
    unittest.main()
