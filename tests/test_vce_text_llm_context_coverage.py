import ast
import os
from pathlib import Path
import unittest

SOURCE = Path(os.environ.get("VCE_TEST_ENGINE", Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"))
TREE = ast.parse(SOURCE.read_text())
NAMES = ("_vce_text_llm_coverage_note", "_vce_text_llm_coverage_uncertainties")


def funcs():
    present = [n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name in NAMES]
    env = {}
    exec(compile(ast.Module(body=present, type_ignores=[]), str(SOURCE), "exec"), env)
    return [env[name] for name in NAMES]


class TextContextCoverage(unittest.TestCase):
    def test_both_scene_and_char_limits_reported(self):
        note, _ = funcs()
        report = note(455, 80, 49500, 47000, True)
        for phrase in ("80 сцен из 455", "превышает цель 47000", "сокращена", "Непереданные сведения не оценены"):
            self.assertIn(phrase, report)

    def test_text_only_limit_gets_warning(self):
        note, _ = funcs()
        self.assertIn("текста источников сокращена", note(12, 12, 100, 47000, True))
        self.assertNotIn("передано 12 сцен", note(12, 12, 100, 47000, True))
        self.assertEqual(note(12, 12, 100, 0, False), "Все сцены включены в контекст.")

    def test_actual_postprocess_keeps_warning_when_model_uses_all_slots(self):
        note, merge = funcs()
        coverage_note = note(455, 80, 49500, 47000, False)
        run = next(n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == "run_text_llm_postprocess")
        points = [n for n in ast.walk(run) if isinstance(n, ast.If)
                  and isinstance(n.test, ast.Compare) and isinstance(n.test.left, ast.Name)
                  and n.test.left.id == "coverage_note"]
        self.assertEqual(len(points), 1)
        parsed = {"uncertainties": [f"model note {i}" for i in range(30)]}
        exec(compile(ast.Module(body=points, type_ignores=[]), str(SOURCE), "exec"), {
            "parsed": parsed, "coverage_note": coverage_note, NAMES[1]: merge})
        self.assertEqual(parsed["uncertainties"][0], coverage_note)
        self.assertEqual(len(parsed["uncertainties"]), 30)
        self.assertEqual(parsed["uncertainties"][-1], "model note 28")
        self.assertEqual(merge(merge(["a"], coverage_note), coverage_note), [coverage_note, "a"])
