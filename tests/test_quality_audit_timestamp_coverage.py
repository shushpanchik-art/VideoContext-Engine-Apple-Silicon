"""Regression tests for per-point timestamps in the offline Text LLM auditor."""
import importlib.util
import unittest
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / "tools/eval/quality_check_text_llm_variants.py"
SPEC = importlib.util.spec_from_file_location("vce_quality_auditor", PATH)
AUDIT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(AUDIT)


class TimestampCoverageTest(unittest.TestCase):
    def measure(self, points):
        result = AUDIT.quality_run(
            {"executive_summary": "A complete synthetic paragraph supplied to the automated report quality fixture.",
             "topics": [], "key_points": points, "entities": [], "uncertainties": [],
             "scene_enrichment": [{"scene_id": 1, "improved_description": "Example."}]},
            [{"scene_id": 1, "start": 0}], [1], "", {})
        return (result["missing_timestamps_scene_ids"],
                result["subscores"]["scene_enrichment_completeness_and_timestamps"])

    def test_zero(self):
        self.assertEqual(self.measure([{"scene_id": 1, "time": 0}]), ([], 30))

    def test_each_untimed_point_is_counted_but_warning_deduplicates_scene(self):
        self.assertEqual(self.measure([{"scene_id": 1}, {"scene_id": 1}]), ([1], 0))

    def test_empty_time_falls_back_to_timestamp(self):
        self.assertEqual(self.measure([{"scene_id": 1, "time": "", "timestamp": "0:00"}]), ([], 30))

    def test_mixed_points_in_one_scene(self):
        self.assertEqual(self.measure([{"scene_id": 1, "time": 3}, {"scene_id": 1}]), ([1], 15))


if __name__ == "__main__":
    unittest.main()
