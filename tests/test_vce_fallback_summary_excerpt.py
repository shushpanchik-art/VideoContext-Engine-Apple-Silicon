"""A07: execute the actual bounded no-VLM fallback without loading the engine."""
import ast
import os
from pathlib import Path
import unittest


SOURCE = Path(os.environ.get("VCE_TEST_ENGINE", Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"))
TREE = ast.parse(SOURCE.read_text())


def run_actual_fallback(context_log):
    helpers = [n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == "_vce_fallback_summary_excerpt"]
    fallback = [
        n for n in ast.walk(TREE) if isinstance(n, ast.If)
        and isinstance(n.test, ast.BoolOp)
        and any(isinstance(x, ast.Name) and x.id == "run_vlm" for x in n.test.values)
        and any(isinstance(x, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "global_summary_text" for t in x.targets)
                for x in n.orelse)
    ]
    assert len(fallback) == 1
    env = {"context_log": context_log}
    exec(compile(ast.Module(body=helpers+fallback[0].orelse, type_ignores=[]), str(SOURCE), "exec"), env)
    return env["global_summary_text"]


class FallbackSummaryExcerpt(unittest.TestCase):
    def test_empty_and_short_input_remain_identical(self):
        for value in ("", "Ранний факт\nПоздний факт", "я"*2000):
            self.assertEqual(run_actual_fallback(value), value)

    def test_long_input_is_bounded_and_preserves_late_evidence(self):
        text = "- Scene 1: FIRST_DATE 14.02.2026\n" + ("- Scene middle: " + "с"*92 + "\n") * 39
        text += "- Scene 41: LAST_DECISION перенести подписание\n- Scene 42: LAST_AMOUNT 5 250 ₽"
        summary = run_actual_fallback(text)
        self.assertLessEqual(len(summary), 2000)
        self.assertIn("Неполный фрагмент", summary)
        self.assertIn("Средняя часть опущена", summary)
        self.assertIn("FIRST_DATE 14.02.2026", summary)
        self.assertIn("LAST_DECISION перенести подписание", summary)
        self.assertTrue(summary.endswith("LAST_AMOUNT 5 250 ₽"))

    def test_single_long_scene_preserves_tail(self):
        text = "START " + "X"*5000 + " ЛИМИТ 2080"
        summary = run_actual_fallback(text)
        self.assertLessEqual(len(summary), 2000)
        self.assertIn("Неполный фрагмент",summary)
        self.assertTrue(summary.endswith("ЛИМИТ 2080"))


if __name__ == "__main__":
    unittest.main()
