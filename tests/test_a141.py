"""Exercise the real benchmark entry point on private, synthetic JSONL."""
import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import vce_benchmark as bench


class Coverage(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.rows = []

    def case(self, key, run, reference, data, wall=None, pointer="/segments/*/text"):
        name = f"{key}-{run}"
        ref, hyp = name + ".txt", name + ".json"
        (self.root / ref).write_text(reference, encoding="utf-8")
        (self.root / hyp).write_text(json.dumps(data), encoding="utf-8")
        self.rows.append(dict(case_id=key, run_id=run, reference_text_path=ref,
                              hypothesis_json_path=hyp, hypothesis_json_pointer=pointer,
                              video_seconds=10, wall_seconds=wall, stage_seconds={"asr": 1}))

    def report(self, *args):
        path = self.root / "manifest.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in self.rows), encoding="utf-8")
        out = self.root / "out"
        self.assertEqual(bench.main(["--manifest", str(path), "--out-dir", str(out), *args]), 0)
        with (out / "per_case.csv").open(encoding="utf-8-sig") as handle:
            self.csv = list(csv.DictReader(handle))
        self.md = (out / "summary.md").read_text(encoding="utf-8")
        return json.loads((out / "summary.json").read_text(encoding="utf-8"))

    def test_partial_wildcard_is_visible_without_changing_scores(self):
        self.case("one", "trial", "one two", {"segments": [{"text":"one"}, {}, {"text":"two"}]})
        run = self.report()["runs"]["trial"]
        self.assertEqual(float(self.csv[0]["wer"]), 0)
        self.assertEqual(self.csv[0]["skipped_json_branches"], "1")
        self.assertEqual(run["skipped_json_branches"], 1)
        self.assertIn("Skipped JSON branches", self.md)

    def test_count_each_unresolved_branch_once_but_keep_silence(self):
        self.case("a", "trial", "", {"groups": {"a": {}, "b":{"rows":[]},
                  "c":{"rows":[{"text":""}, {"text":None}, {"text":7}]}}},
                  pointer="/groups/*/rows/*/text")
        self.case("b", "trial", "ok", {"segments":[{"text":"ok"}, None]}, pointer="/segments")
        run = self.report()["runs"]["trial"]
        self.assertEqual([row["skipped_json_branches"] for row in self.csv], ["4", "1"])
        self.assertEqual(run["skipped_json_branches"], 5)
        self.assertEqual(self.csv[0]["wer"], "")

    def test_metric_specific_pair_counts(self):
        for run in ("base", "new"):
            for key, text in enumerate(["word", "!", ""]):
                wall = None if key == 1 and run == "new" else 0 if key == 2 else 3
                self.case(str(key), run, text, {"segments":[{"text":text}]}, wall)
        summary = self.report("--baseline", "base")
        pair = summary["comparisons"]["new"]
        self.assertEqual((pair["paired_case_count"], pair["paired_quality_case_count"]), (3, 1))
        self.assertEqual([pair[f"paired_{m}_case_count"] for m in ("wer","cer","rtf")], [1,2,2])
        self.assertEqual([summary["runs"]["base"][m + "_case_count"] for m in ("wer","cer","rtf")], [1,2,3])
        self.assertIn("| new | 3 | 1 | 2 | 2 |", self.md)
        self.assertLess(self.md.index("| new |"), self.md.index("median stage times"))

    def test_entirely_unresolved_still_fails(self):
        with self.assertRaises(ValueError):
            bench._read_json_pointer([{}, {}], "/*/text")
        self.assertEqual(bench._read_json_pointer([{"text":""}], "/*/text"), [""])


if __name__ == "__main__":
    unittest.main()
