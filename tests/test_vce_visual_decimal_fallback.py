"""Regression coverage for preserving a decimal in visual fallback."""
from __future__ import annotations

import ast
import copy
import json
import unittest
from pathlib import Path
from typing import Any, Dict

from vce_core import text_reconcile as core


ROOT = Path(__file__).resolve().parents[1]
CLAIM = "Комиссия подтвердила превышение."


def _formatter():
    """Execute only the actual report formatter and its literal constants."""
    engine = ROOT / "VideoContextEngine_v3.19.py"
    tree = ast.parse(engine.read_text(encoding="utf-8"))
    selected = []
    for name in ("VCE_INFERENCE_BACKEND_MLX", "VCE_INFERENCE_BACKEND_LLAMA_CPP"):
        matches = [node for node in tree.body if isinstance(node, ast.Assign)
                   and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                   and node.targets[0].id == name]
        if len(matches) != 1 or not isinstance(matches[0].value, ast.Constant):
            raise AssertionError("formatter constant contract")
        selected.extend(matches)
    matches = [node for node in tree.body if isinstance(node, ast.FunctionDef)
               and node.name == "format_text_llm_report"]
    if len(matches) != 1 or matches[0].decorator_list:
        raise AssertionError("formatter identity")
    selected.extend(matches)
    namespace = {"Any": Any, "Dict": Dict}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(engine), "exec"), namespace)
    return namespace["format_text_llm_report"]


class VisualDecimalFallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.formatter = staticmethod(_formatter())

    def exercise(self, visual, expected):
        # Exact synthetic source clock; the report consumes existing scene seconds.
        start_pts, end_pts, timebase = 1091250, 1316250, 90000
        start, end = start_pts / timebase, end_pts / timebase
        self.assertEqual((start, end), (12.125, 14.625))
        segments = [{"scene_id": 1, "start": start, "end": end,
                     "visual_description": "[Кадр 12.125 с]\n" + visual}]
        snapshot = copy.deepcopy(segments)
        payload = {"executive_summary": "Контроль визуальной сцены",
                   "topics": ["Контроль визуальной сцены"],
                   "key_points": [{"scene_id": 1, "text": CLAIM}],
                   "entities": [], "scene_enrichment": [], "uncertainties": []}
        result = core.postprocess_text_llm_payload(copy.deepcopy(payload), segments)
        text = self.formatter(result)
        self.assertEqual(segments, snapshot)
        self.assertEqual(self.formatter(result), text)
        self.assertEqual(result["executive_summary"], payload["executive_summary"])
        self.assertEqual(result["topics"], payload["topics"])
        self.assertEqual(result["key_points"], [
            {"scene_id": 1, "time": "00:00:12", "text": expected, "evidence": ["visual"]}])
        self.assertIn(f"- [00:00:12] {expected}\n", text)
        self.assertEqual([s["scene_id"] for s in result["scene_enrichment"]], [1])
        self.assertNotIn(CLAIM, json.dumps(result, ensure_ascii=False))
        self.assertNotIn(CLAIM, text)

    def test_decimal_remains_in_first_sentence(self):
        self.exercise("Давление: 3.14 МПа. Далее измерения.", "Давление: 3.14 МПа")

    def test_ordinary_sentence_boundary_unchanged(self):
        self.exercise("Давление допустимо. Далее измерения.", "Давление допустимо")

    def test_newline_boundary_unchanged(self):
        self.exercise("Номинальное значение\nСледующая строка", "Номинальное значение")


if __name__ == "__main__":
    unittest.main()
