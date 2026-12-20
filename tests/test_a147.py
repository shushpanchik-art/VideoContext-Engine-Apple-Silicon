"""Both observer CLIs consume the same VCE response contract."""
import csv
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import vce_observed_run
from tools.bench import vce_observed_llama_cpp_run

OBSERVERS = (vce_observed_run, vce_observed_llama_cpp_run)


class ObserverOutputs(unittest.TestCase):
    def check_skipped(self, meta, expected):
        for observer in OBSERVERS:
            with self.subTest(observer=observer.__name__), redirect_stdout(io.StringIO()) as stream:
                observer.print_timing_summary({"meta": meta}, 200, 1)
                marker = "Ветви пропуска:"
                text = stream.getvalue().split(marker, 1)[1].splitlines()[0]
                self.assertEqual(json.loads(text), expected)

    def test_primary_flags_and_conflicting_legacy_values(self):
        flags = {"audio": False, "visual": True}
        self.check_skipped({"skipped": flags}, flags)
        self.check_skipped({"skipped": flags, "params": {"skipped": {"audio": True}}}, flags)
        self.check_skipped({"skipped": {}, "params": {"skipped": flags}}, {})

    def test_legacy_and_missing_values(self):
        self.check_skipped({"params": {"skipped": {"audio": True}}}, {"audio": True})
        self.check_skipped({"params": None}, {})
        self.check_skipped({}, {})

    def check_outputs(self, timings, expected):
        for observer in OBSERVERS:
            with self.subTest(observer=observer.__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                original = json.loads(json.dumps(timings))
                observer.save_timing_outputs(root, {"meta": {"timings": timings}})
                self.assertEqual(json.loads((root / "stage_timings.json").read_text()), original)
                with (root / "stage_timings.csv").open(newline="") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual([(r["metric"], float(r["value"]), r["unit"]) for r in rows],
                                 [(key, value, "seconds") for key, value in expected.items()])
                self.assertEqual(dict(observer.flatten_timing_metrics(timings)), expected)

    def test_nested_runtime_frame_count_is_not_seconds(self):
        self.check_outputs({"vlm": {"runtime": {"frames": 27, "device_verified": True, "wait_seconds": 0},
                                    "inference_time": 1.25}},
                           {"vlm.runtime.wait_seconds": 0, "vlm.inference_time": 1.25})

    def test_unrelated_units_and_parent_names(self):
        self.check_outputs({"duration": 4, "runtime": 40, "elapsed_milliseconds": 130,
                            "latency_ms": 11, "overlap_percent": 8, "time_samples": {"count": 2},
                            "frame_prefetch_worker_seconds": .75, "load_time": False},
                           {"duration": 4, "frame_prefetch_worker_seconds": .75})

    def test_compact_response_keeps_timings(self):
        self.check_outputs({"total_request_time": 12.1, "scene_count": 1,
                            "parallelism": {"whisper_vlm_overlap_seconds": 0},
                            "text_llm": {"runtime": {"device": "cpu"}, "load_time": 3}},
                           {"total_request_time": 12.1, "parallelism.whisper_vlm_overlap_seconds": 0,
                            "text_llm.load_time": 3})


if __name__ == "__main__":
    unittest.main()
