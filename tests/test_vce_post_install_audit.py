"""Regression controls for report grounding, OCR values and two-pass VLM dispatch."""
from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
import unittest

from vce_core.ocr_s_frames import identity, match
from vce_core.text_reconcile import postprocess_text_llm_payload


ENGINE = Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"


def engine_tree():
    return ast.parse(ENGINE.read_text(encoding="utf-8"))


def format_report(result):
    node = next(n for n in engine_tree().body if getattr(n, "name", None) == "format_text_llm_report")
    namespace = {"Any": Any, "Dict": Dict, "VCE_INFERENCE_BACKEND_LLAMA_CPP": "llama.cpp",
                 "VCE_INFERENCE_BACKEND_MLX": "mlx"}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(ENGINE), "exec"), namespace)
    return namespace[node.name](result)


def report_input(claim, independent=None):
    return {
        "executive_summary": claim,
        "topics": [claim] + ([independent] if independent else []),
        "key_points": [{"scene_id": 1, "text": claim}],
        "entities": [],
        "scene_enrichment": [{"scene_id": 1, "topic": claim, "improved_description": claim,
                              "key_points": [claim] + ([independent] if independent else [])}],
        "uncertainties": [],
    }


class ReportGroundingTests(unittest.TestCase):
    def test_unsupported_decision_is_absent_from_derived_fields_and_export(self):
        unsupported = "Бюджет единогласно утверждён."
        agenda = "Agenda: budget discussion"
        scene = {"scene_id": 1, "start": 12, "ocr_text": "[Кадр 12.00 с]\n" + agenda}
        payload = report_input(unsupported, agenda)
        snapshot = copy.deepcopy(scene)
        result = postprocess_text_llm_payload(payload, [scene])
        self.assertNotIn(unsupported, json.dumps(result, ensure_ascii=False))
        exported = format_report(result)
        self.assertNotIn(unsupported, exported)
        self.assertIn(agenda, exported)
        self.assertIn(agenda, result["scene_enrichment"][0]["key_points"])
        self.assertEqual(scene, snapshot)

    def test_late_negation_cannot_leave_an_early_approval_in_derived_fields(self):
        early = "Совет утвердил запуск пилота."
        alternative = "Решение о пилоте принято единогласно."
        correction = "На повторном заседании Совет не утвердил запуск пилота."
        background = " Первое сообщение вошло в предварительный журнал."
        for repeats in (2, 7):
            for wording in (early, alternative):
                with self.subTest(repeats=repeats, wording=wording):
                    speech = early + background * repeats + " " + correction
                    scene = {"scene_id": 1, "start": 17, "audio_transcript": speech, "ocr_text": early}
                    result = postprocess_text_llm_payload(report_input(wording), [scene])
                    description = result["scene_enrichment"][0]
                    self.assertNotEqual(description["topic"], early)
                    self.assertNotIn(early, description["key_points"])
                    self.assertNotIn(alternative, format_report(result))
                    if repeats == 2:
                        self.assertIn(correction.removesuffix("."), description["improved_description"])
                        self.assertTrue(all(p["evidence"] == ["speech"] for p in result["key_points"]))
                    else:
                        self.assertFalse(result["key_points"])
                        self.assertNotIn(early, format_report(result))
                        self.assertIn("исходном транскрипте", description["improved_description"])
                        self.assertIn("не включён", description["improved_description"])
                    self.assertEqual(scene["audio_transcript"], speech)

    def test_fallback_keeps_full_ocr_values_and_source(self):
        rows = (
            "Давление: 3.14 МПа",
            "Температура: −5,25 °C",
            "Время: 10:42:09",
            "Версия: 2.8.4",
            "Допуск: +0.02 мм.",
        )
        for row in rows:
            with self.subTest(row=row):
                scene = {"scene_id": 1, "start": 12, "ocr_text": "[Кадр 12.00 с]\n" + row + "\nПримечания"}
                result = postprocess_text_llm_payload(report_input("Комиссия признала превышение."), [scene])
                self.assertEqual(result["key_points"], [
                    {"scene_id": 1, "time": "00:00:12", "evidence": ["ocr"], "text": row}
                ])
                self.assertIn(f"[00:00:12] {row}", format_report(result))

    def test_overlong_ocr_is_never_used_as_a_truncated_fact(self):
        row = "Значение: 3.14 МПа " + (" контрольная последовательность" * 9)
        scene = {"scene_id": 1, "start": 12, "ocr_text": row}
        result = postprocess_text_llm_payload(report_input("Подтверждено превышение."), [scene])
        self.assertFalse(result["key_points"])
        self.assertNotIn(row[:120], result["scene_enrichment"][0]["improved_description"])


class ImageStub:
    size = (4, 1)
    mode = "RGB"

    def __init__(self, name):
        self.name = name

    def convert(self, mode):
        if mode != self.mode:
            raise ValueError(mode)
        return self

    def tobytes(self):
        return self.name.encode() * 12


def frame(name, time, index):
    image = ImageStub(name)
    return {"image": name, "original_image": image, "time": round(time, 2),
            "source_time": time, "source_frame_index": index}


def engine_dispatch(first, reread, selected_index):
    """Execute the engine's actual post-read block without native or model startup."""
    engine = next(n for n in engine_tree().body if getattr(n, "name", None) == "analyze_video")
    branch = next(n for n in ast.walk(engine) if isinstance(n, ast.If)
                  and ast.unparse(n.test).startswith("run_vlm or enable_apple_ocr or")
                  and any(isinstance(x, ast.If) and ast.unparse(x.test) == "keyframes" for x in n.body))
    keyframe_block = next(n for n in branch.body if isinstance(n, ast.If) and ast.unparse(n.test) == "keyframes")
    prelude = branch.body[2:branch.body.index(keyframe_block)]
    inner = []
    for node in keyframe_block.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "full_visual_prompt"
                                                for t in node.targets):
            break
        inner.append(node)
    prelude.append(ast.If(test=keyframe_block.test, body=inner or [ast.Pass()], orelse=[]))
    namespace = dict(
        keyframes=reread, idx=0, scene_id=1, first_frame_img=None, run_vlm=True,
        _vce_ocr_s_selection={0: [identity(first[selected_index])]},
        _vce_ocr_s_report={"unavailable": []}, images=[], match_ocr_s_frames=match,
    )
    tree = ast.fix_missing_locations(ast.Module(body=prelude, type_ignores=[]))
    exec(compile(tree, str(ENGINE), "exec"), namespace)
    return namespace["images"], namespace["_vce_ocr_s_report"]["unavailable"]


class FrameDispatchTests(unittest.TestCase):
    def setUp(self):
        self.first = [frame("a", 1.002, 24), frame("b", 2.002, 48), frame("c", 3.002, 72)]

    def test_sampler_records_decoder_position_and_does_not_invent_one(self):
        node = next(n for n in engine_tree().body if getattr(n, "name", None) == "sample_keyframes_for_scene")
        decoder = SimpleNamespace(VideoCapture=object, CAP_PROP_POS_MSEC=0, CAP_PROP_POS_FRAMES=1,
                                  COLOR_BGR2RGB=2, cvtColor=lambda image, color: image)
        namespace = {"cv2": decoder, "Any": Any, "Dict": Dict, "List": List,
                     "Image": SimpleNamespace(fromarray=lambda image: image),
                     "resize_keep_aspect": lambda image, res: image}
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(ENGINE), "exec"), namespace)
        fixture = namespace[node.name]
        for next_index, expected in ((49.0, 48), (0.0, None), (float("nan"), None)):
            with self.subTest(next_index=next_index):
                raw = SimpleNamespace(copy=lambda: "rgb")
                decoder_read = SimpleNamespace(set=lambda prop, when: None, read=lambda: (True, raw),
                                               get=lambda prop: next_index)
                (item,) = fixture(decoder_read, {"start": 0, "end": 4}, 400, 1)
                self.assertEqual(item["source_frame_index"], expected)
                self.assertEqual(item["source_time"], 2.0)

    def test_dropped_earlier_frame_does_not_shift_selection(self):
        images, unavailable = engine_dispatch(self.first, self.first[1:], 1)
        self.assertEqual(images, ["b"])
        self.assertFalse(unavailable)

    def test_missing_selected_frame_is_recorded_and_never_substituted(self):
        for reread in ([], [self.first[0], self.first[2]],
                       [self.first[0], frame("c", 2.002, 48)],
                       [self.first[0], frame("b", 2.002, 49)],
                       [self.first[0], frame("b", 2.004, 48)],
                       [self.first[0], frame("b", 2.002, None)],
                       [self.first[1], self.first[1]]):
            with self.subTest(reread=reread):
                images, unavailable = engine_dispatch(self.first, reread, 1)
                self.assertEqual(images, [])
                self.assertEqual(unavailable, [{"scene_id": 1, "source_time": 2.002,
                                                "source_frame_index": 48}])

    def test_identical_pixels_at_other_time_are_not_the_same_occurrence(self):
        other = frame("b", 1.002, 24)
        images, unavailable = engine_dispatch(self.first, [other, self.first[1]], 1)
        self.assertEqual(images, ["b"])
        self.assertFalse(unavailable)
