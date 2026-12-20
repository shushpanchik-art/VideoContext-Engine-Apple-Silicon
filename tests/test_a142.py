"""Exercise profile sequencing and report generation without a VCE server."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import vce_compare_runs as compare


class NullableAnalysis(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name)
        self.video = self.out / "input.mp4"
        self.video.write_bytes(b"synthetic")
        settings = self.out / "settings.json"
        settings.write_text('{"analysis_mode":"ocr_only"}')
        profiles = self.out / "profiles.json"
        profiles.write_text(json.dumps({"profiles": [
            {"name":"first", "settings":{"text_llm_enabled": False}},
            {"name":"second", "settings":{"text_llm_enabled": True}},
        ]}))
        self.args = ["--video", str(self.video), "--base-settings", str(settings),
                     "--profiles", str(profiles), "--out-dir", str(self.out / "report")]

    def test_null_then_enabled_profile(self):
        first = dict(meta=dict(scene_count=1, global_summary="First <fallback>"),
                     segments=[{}], enhanced_analysis=None)
        second = dict(meta=dict(scene_count=1), segments=[{}], text_llm=dict(status="success"),
                      enhanced_analysis=dict(executive_summary="Second result"))
        with patch.object(compare, "post_video", side_effect=[(first, 200, 1), (second, 200, 2)]) as post:
            self.assertEqual(compare.main(self.args), 0)
            self.assertEqual(post.call_count, 2)
        root = self.out / "report"
        page = (root / "comparison.html").read_text(encoding="utf-8")
        self.assertIn("<p>First &lt;fallback&gt;</p>", page)
        self.assertIn("<p>Second result</p>", page)
        for name, expected in (("first", first), ("second", second)):
            saved = root / "runs" / name / "result.json"
            self.assertEqual(json.loads(saved.read_bytes()), expected)

    def check_summary(self, fields, expected):
        payload = dict(meta=dict(global_summary="Fallback"), **fields)
        record = dict(payload=payload, name="demo", slug="demo", status="incomplete", error="missing stage")
        compare.write_comparison(self.out, self.video, [record])
        page = (self.out / "comparison.html").read_text(encoding="utf-8")
        self.assertIn(f"<p>{expected}</p>", page)
        self.assertIn("missing stage", page)

    def test_missing(self):
        self.check_summary({}, "Fallback")

    def test_wrong_type(self):
        self.check_summary({"enhanced_analysis": ["text"]}, "Fallback")

    def test_summary_priority(self):
        self.check_summary({"enhanced_analysis": {"executive_summary": "Preferred"}}, "Preferred")

    def test_unknown_request_outcome_still_stops(self):
        with patch.object(compare, "post_video", side_effect=OSError("lost reply")) as post:
            self.assertEqual(compare.main(self.args), 1)
            self.assertEqual(post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
