"""Regression coverage for punctuation-preserving normative entity identity."""
from __future__ import annotations

import ast
import copy
import json
import unittest
from pathlib import Path
from typing import Any, Dict

from vce_core import text_reconcile as core


ROOT = Path(__file__).resolve().parents[1]
SHORT = "СП 1.13130.2020"
WRONG = "СП 1.13.130.2020"
DASH = "СП 1.13130-2020"
LONG = SHORT + ".1"


def _formatter():
    """Use the real formatter without importing the model-serving engine."""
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


def _scene(sid, start, identifier):
    return {"scene_id": sid, "start": start,
            "ocr_text": identifier + "\nКонтрольная строка " + str(sid)}


def _entity(name, sids, kind="standard"):
    return {"name": name, "type": kind, "scene_ids": sids}


class NormativeEntityIdentityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.formatter = staticmethod(_formatter())

    def exercise(self, segments, entities):
        snapshot = copy.deepcopy(segments)
        points = [{"scene_id": s["scene_id"], "text": "Контрольная строка " + str(s["scene_id"])}
                  for s in segments]
        payload = {"executive_summary": points[0]["text"], "topics": [points[0]["text"]],
                   "key_points": points, "entities": copy.deepcopy(entities),
                   "scene_enrichment": [], "uncertainties": []}
        result = core.postprocess_text_llm_payload(copy.deepcopy(payload), segments)
        text = self.formatter(result)
        self.assertEqual(segments, snapshot)
        self.assertEqual(self.formatter(result), text)
        self.assertEqual(result["executive_summary"], payload["executive_summary"])
        self.assertEqual(result["topics"], payload["topics"])
        self.assertEqual(len(result["key_points"]), len(segments))
        for s in segments:
            expected = {"scene_id": s["scene_id"], "time": f"00:00:{s['start']:02d}",
                        "text": "Контрольная строка " + str(s["scene_id"]), "evidence": ["ocr"]}
            self.assertIn(expected, result["key_points"])
            self.assertIn(expected["text"], text)
        self.assertEqual({s["scene_id"] for s in result["scene_enrichment"]},
                         {s["scene_id"] for s in segments})
        return result, text, [(e["name"], e["scene_ids"]) for e in result["entities"]]

    def test_rejects_malformed_middle_dot_but_keeps_ordinary_name(self):
        result, text, witness = self.exercise(
            [_scene(1, 12, SHORT), _scene(2, 27, "CAD-Lib")],
            [_entity(WRONG, [1]), _entity(SHORT, [99]), _entity("CADLib", [2], "software")])
        self.assertEqual(witness, [(SHORT, [1]), ("CADLib", [2])])
        self.assertNotIn(WRONG, json.dumps(result, ensure_ascii=False))
        self.assertNotIn(WRONG, text)
        self.assertIn("CADLib", text)

    def test_keeps_distinct_literal_standard_punctuation(self):
        result, text, witness = self.exercise(
            [_scene(1, 12, SHORT), _scene(3, 39, DASH)],
            [_entity(SHORT, [1]), _entity(DASH, [3])])
        self.assertEqual(witness, [(SHORT, [1]), (DASH, [3])])
        self.assertIn(DASH, text)

    def test_rejects_numeric_continuation_but_keeps_terminal_dot(self):
        with self.subTest(case="long only"):
            result, text, witness = self.exercise(
                [_scene(3, 39, LONG)], [_entity(SHORT, [3]), _entity(LONG, [3])])
            self.assertEqual(witness, [(LONG, [3])])
        with self.subTest(case="independent short with terminal full stop"):
            result, text, witness = self.exercise(
                [_scene(1, 12, SHORT + ". Далее текст."), _scene(3, 39, LONG)],
                [_entity(SHORT, [1]), _entity(LONG, [3])])
            self.assertEqual(witness, [(SHORT, [1]), (LONG, [3])])
            self.assertIn(SHORT, text)
            self.assertIn(LONG, text)


if __name__ == "__main__":
    unittest.main()
