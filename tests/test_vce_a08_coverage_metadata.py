"""A08: real context builder and coverage disclosure, no model import or load."""
import ast
import copy
import json
import unittest
from pathlib import Path
from typing import Any, Dict


def _extract_context():
    path = Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"
    parsed = ast.parse(path.read_text(encoding="utf-8"))
    names = {"_text_llm_clip", "_vce_text_llm_coverage_note",
             "_vce_text_llm_coverage_uncertainties"}
    helpers = [node for node in parsed.body
               if isinstance(node, ast.FunctionDef) and node.name in names]
    if {node.name for node in helpers} != names or len(helpers) != 3:
        raise AssertionError("coverage helper closure changed")
    outer, = [node for node in parsed.body if isinstance(node, ast.FunctionDef)
              and node.name == "run_text_llm_postprocess"]
    block, = [node for node in outer.body if isinstance(node, ast.Try)
              and any(isinstance(item, ast.FunctionDef) and item.name == "make_context"
                      for item in node.body)]
    start, = [i for i, node in enumerate(block.body)
              if isinstance(node, ast.FunctionDef) and node.name == "make_context"]
    end, = [i for i, node in enumerate(block.body)
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "coverage_note" for t in node.targets)]
    assert start < end
    wrapper = ast.parse(
        "def evaluate(segments, source_name, existing_summary, video_duration, setting):\n"
        "    return context, context_json, coverage_note, "
        "_vce_text_llm_coverage_uncertainties(['model-note'], coverage_note)\n"
    ).body[0]
    wrapper.body = block.body[start:end + 1] + wrapper.body
    module = ast.fix_missing_locations(ast.Module(body=helpers + [wrapper], type_ignores=[]))
    namespace = {"json": json, "Any": Any, "Dict": Dict}
    exec(compile(module, str(path), "exec"), namespace)
    return namespace["evaluate"]


class CoverageMetadataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.evaluate = staticmethod(_extract_context())

    def evaluate_case(self, *, tags=None, source="synthetic", summary="", limit=47000, audio=""):
        scene = {"scene_id": 1, "start": 12.125, "end": 14.625,
                 "audio_transcript": audio, "ocr_text": "12.5 kPa",
                 "visual_description": "Gauge", "visual_tags": tags or {}}
        original = copy.deepcopy(scene)

        def setting(key, default):
            return limit if key == "text_llm_context_max_chars" else default

        context, context_json, note, uncertainty = self.evaluate(
            [scene], source, summary, 20, setting)
        self.assertEqual(scene, original)
        self.assertEqual(json.loads(context_json), context)
        self.assertEqual(len(context["scenes"]), 1)
        self.assertEqual(context["scenes"][0]["scene_id"], 1)
        return context, note, uncertainty

    def test_exact_boundaries_no_disclosure(self):
        tags = {"k" * 80: "v" * 120}
        tags.update({str(i): "value" for i in range(11)})
        for values in ({"tags": tags, "source": "s" * 500, "summary": "x" * 4000},
                       {"tags": {"literal": "quoted …[обрезано]"}}):
            with self.subTest(values=values):
                _, note, uncertainty = self.evaluate_case(**values)
                self.assertEqual(note, "Все сцены включены в контекст.")
                self.assertEqual(uncertainty, ["model-note"])

    def test_metadata_only_clipping_disclosed(self):
        cases = (
            ({"tags": {"tag": "a" * 121}}, "value"),
            ({"tags": {"k" * 81: "value"}}, "key"),
            ({"tags": {str(i): "value" for i in range(13)}}, "count"),
            ({"tags": {1: "first", "1": "second"}}, "key collision"),
            ({"source": "s" * 501}, "source"),
            ({"summary": "x" * 4001}, "summary"),
        )
        for kwargs, label in cases:
            with self.subTest(label=label):
                _, note, uncertainty = self.evaluate_case(**kwargs)
                self.assertEqual(note, "Анализ ограничен входным контекстом: "
                                       "часть текста источников сокращена. Непереданные сведения не оценены.")
                self.assertEqual(uncertainty, [note, "model-note"])

    def test_rebuild_and_next_invocation(self):
        # Original context exceeds 700 chars; the shorter limits reduce it.
        context, note, uncertainty = self.evaluate_case(
            tags={"tag": "v" * 121}, audio="a" * 500, limit=700)
        self.assertTrue(context["scenes"][0]["transcript"].endswith(" …[обрезано]"))
        self.assertIn("часть текста источников сокращена", note)
        self.assertEqual(uncertainty[0], note)
        _, note, uncertainty = self.evaluate_case(tags={"tag": "v" * 120})
        self.assertEqual(note, "Все сцены включены в контекст.")
        self.assertEqual(uncertainty, ["model-note"])


if __name__ == "__main__":
    unittest.main()
