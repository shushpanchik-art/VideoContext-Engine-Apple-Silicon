"""Report writers must keep the summary rows in a single Markdown table."""
from pathlib import Path
import sys
import html
import json
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import vce_compare_runs as compare
import vce_full_profile_benchmark as full


def first_table(markdown):
    lines = markdown.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("| Профиль |"))
    rows = []
    for line in lines[start:]:
        if not line.startswith("|"):
            break
        rows.append([value.strip() for value in line.strip("|").split("|")])
    return rows


class ComparisonTables(unittest.TestCase):
    def render(self, *statuses):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            items = [dict(name=f"Run {i}", slug=f"r{i}", status=status, error=f"reason-{i}",
                          payload=dict(meta=dict(process_time=i), enhanced_analysis={}))
                     for i, status in enumerate(statuses, 1)]
            compare.write_comparison(root, root / "test.mp4", items)
            return (root / "comparison.md").read_text(encoding="utf-8")

    def test_profiles_precede_details(self):
        md = self.render("ok", "incomplete", "failed")
        rows = first_table(md)
        self.assertEqual([len(r) for r in rows], [11] * 5)
        self.assertEqual([r[:2] for r in rows[2:]],
                         [["Run 1", "ok"], ["Run 2", "incomplete"], ["Run 3", "failed"]])
        self.assertLess(md.index("| Run 3 |"), md.index("## Run 1"))
        self.assertIn("runs/r2/result.json", md)
        self.assertIn("Неполный результат: reason-2", md)
        self.assertIn("Ошибка: reason-3", md)

    def test_single_profile_keeps_links(self):
        md = self.render("ok")
        self.assertEqual(len(first_table(md)), 3)
        self.assertIn("runs/r1/settings.json", md)

    def test_profile_name_is_one_cell_in_each_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "profiles.json"
            name = "CPU | reference"
            path.write_text(json.dumps({"profiles": [{"name": name, "settings": {"text_llm_enabled": False}}]}))
            profile, = compare.load_profiles(path)
            compare.write_comparison(root, root / "clip.mp4", [dict(profile, status="ok", payload={})])
            md = (root / "comparison.md").read_text()
            row = first_table(md)[2]
            self.assertEqual(len(row), 11)
            self.assertEqual(html.unescape(row[0]), name)
            self.assertIn("## " + name, md)
            self.assertIn("runs/cpu-reference/result.json", md)
            self.assertIn(name, (root / "comparison.html").read_text())

    def test_label_and_monitor_name_are_one_cell(self):
        for name in ("CPU | reference", "A || B & C", "R&#124;D | V"):
            with self.subTest(name=name):
                result = dict(profile=name, label=name, status="ok")
                md = full.make_markdown("id", {}, [result], [])
                tables = [md, md.split("## Мониторинг", 1)[1]]
                for table, width in zip(tables, (13, 5)):
                    row = first_table(table)[2]
                    self.assertEqual(len(row), width)
                    self.assertEqual(html.unescape(row[0]), name)

    def test_overlap_occupies_one_column(self):
        results = [dict(profile=name, status="ok", stage_seconds=timings)
                   for name, timings in [("one", {"cpu_whisper_gpu_vlm_overlap": 1.25}), ("two", {})]]
        rows = first_table(full.make_markdown("id", {}, results, []))
        self.assertEqual([len(r) for r in rows], [13] * 4)
        self.assertIn("overlap", rows[0][-2])
        self.assertEqual([r[-2] for r in rows[2:]], ["1.2", "—"])


if __name__ == "__main__":
    unittest.main()
