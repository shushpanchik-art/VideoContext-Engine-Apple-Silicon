"""Golden regression tests for the model-free report post-processing chain.

Unlike the source-text assertions elsewhere in this suite, these tests execute the
real chain on a frozen fixture and compare the *result*. They fail when a change
alters what the report actually contains, which is what "not worse" means here.

The fixture is a small but realistic recording: Russian speech, OCR with a
standard number, product names, an end card, and an LLM payload that carries the
mistakes the chain is supposed to repair.
"""

from __future__ import annotations

import ast
import copy
import json
import unittest
from pathlib import Path
from typing import Any, Dict

from vce_core import text_reconcile as core


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "reconcile"

SETTINGS = {
    "text_llm_summary_max_words": 90,
    "text_llm_max_key_points": 18,
    "text_llm_max_topics": 15,
}


def _load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class TextCoreGoldenTests(unittest.TestCase):
    """Result-level regression coverage for the report post-processing chain."""

    def setUp(self):
        self.segments = _load("segments.json")
        self.payload = _load("llm_payload.json")


    def _run(self):
        return core.postprocess_text_llm_payload(
            copy.deepcopy(self.payload), copy.deepcopy(self.segments), ""
        )

    def test_generic_profile_matches_frozen_golden_output(self):
        result = self._run()
        expected = _load("expected_generic.json")
        self.assertEqual(
            json.dumps(result, ensure_ascii=False, sort_keys=True),
            json.dumps(expected, ensure_ascii=False, sort_keys=True),
            "generic post-processing output drifted from the frozen golden file",
        )


    # ---- the individual repairs the chain must keep doing ----

    def test_unsupported_claim_keeps_full_ocr_row_in_json_and_txt(self):
        engine = ROOT / "VideoContextEngine_v3.19.py"
        formatter = next(node for node in ast.parse(engine.read_text()).body
                         if getattr(node, "name", None) == "format_text_llm_report")
        formatter_globals = {"Any": Any, "Dict": Dict, "VCE_INFERENCE_BACKEND_LLAMA_CPP": "llama.cpp",
                             "VCE_INFERENCE_BACKEND_MLX": "mlx"}
        exec(compile(ast.Module(body=[formatter], type_ignores=[]), str(engine), "exec"),
             formatter_globals)
        export = formatter_globals[formatter.name]
        claim = "Комиссия подтвердила превышение."
        for row in ("Давление: 3.14 МПа", "Температура: −5,25 °C", "Время: 10:42:09",
                    "Версия: 2.8.4", "Допуск: +0.02 мм."):
            with self.subTest(row=row):
                scene = {"scene_id": 1, "start": 12, "ocr_text": "[Кадр 12.00 с]\n" + row + "\nПримечания"}
                original = copy.deepcopy(scene)
                result = core.postprocess_text_llm_payload(
                    {"key_points": [{"scene_id": 1, "text": claim}]}, [scene])
                self.assertEqual(result["key_points"], [
                    {"scene_id": 1, "time": "00:00:12", "evidence": ["ocr"], "text": row}
                ])
                self.assertIn(f"- [00:00:12] {row}\n", export(result))
                self.assertEqual(scene, original)

    def test_fallback_does_not_create_a_fact_from_a_prefix_of_an_overlong_ocr_row(self):
        row = "Давление: 3.14 МПа. " + "Оговорка к измерению. " * 12
        scene = {"scene_id": 1, "start": 12, "ocr_text": "[Кадр 12.00 с]\n" + row}
        result = core.postprocess_text_llm_payload(
            {"key_points": [{"scene_id": 1, "text": "Предел достигнут."}]}, [scene])
        self.assertEqual(result["key_points"], [])

    def test_duplicate_key_points_are_collapsed(self):
        result = self._run()
        texts = [str(p.get("text", "")).strip() for p in result["key_points"]]
        self.assertEqual(len(texts), len(set(texts)))
        self.assertLess(len(result["key_points"]), len(self.payload["key_points"]))

    def test_unknown_scene_references_are_dropped(self):
        result = self._run()
        known = {int(s["scene_id"]) for s in self.segments}
        for point in result["key_points"]:
            self.assertIn(int(point["scene_id"]), known)
        for item in result["scene_enrichment"]:
            self.assertIn(int(item["scene_id"]), known)

    def test_entity_not_present_in_sources_is_removed(self):
        result = self._run()
        names = {e.get("name") for e in result["entities"]}
        self.assertNotIn("AutoCAD Plant 3D", names)
        self.assertIn("CADLib", names)
        self.assertIn("BuildChat", names)

    def test_every_scene_ends_up_enriched(self):
        result = self._run()
        covered = {int(i["scene_id"]) for i in result["scene_enrichment"]}
        self.assertEqual(covered, {int(s["scene_id"]) for s in self.segments})

    def test_unsupported_scene_six_claim_is_replaced_with_the_recorded_speech(self):
        result = self._run()
        speech = self.segments[5]["audio_transcript"]
        self.assertEqual(
            [p for p in result["key_points"] if p["scene_id"] == 6],
            [{"scene_id": 6, "time": "00:01:32", "evidence": ["speech"],
              "text": f"В речи говорится: «{speech.rstrip('.')}»."}],
        )
        self.assertNotIn("проектную документацию", json.dumps(result, ensure_ascii=False))

    def test_exact_evidence_distinguishes_negation_units_and_modality(self):
        scenes = [
            {"scene_id": 1, "start": 0, "audio_transcript": "Нарушения не обнаружены."},
            {"scene_id": 2, "start": 10, "ocr_text": "Длина шва: 120 мм."},
            {"scene_id": 3, "start": 20, "audio_transcript": "Уклон не более 1:20."},
            {"scene_id": 4, "start": 30, "ocr_text": "Температура −5 °C.",
             "audio_transcript": "Ожидается нормальная температура."},
        ]
        statements = ["Нарушения обнаружены.", "Длина шва: 120 см.",
                      "Уклон не менее 1:20.", "Температура −5 °C."]
        payload = {"key_points": [{"scene_id": index + 1, "text": claim, "evidence": ["speech"]}
                                  for index, claim in enumerate(statements)]}
        result = core.reconcile_text_llm_result(payload, scenes, "")
        points = {point["scene_id"]: point for point in result["key_points"]}
        for index in range(1, 4):
            self.assertNotEqual(points[index]["text"], statements[index - 1])
        self.assertIn("не обнаружены", points[1]["text"])
        self.assertIn("120 мм", points[2]["text"])
        self.assertIn("не более 1:20", points[3]["text"])
        self.assertEqual(points[4]["text"], statements[3])
        self.assertEqual(points[4]["evidence"], ["ocr"])

    def test_recovers_omitted_spoken_result_with_its_original_negation(self):
        speech = "Проверка завершилась: нарушения требований не обнаружены."
        scenes = [
            {"scene_id": 1, "start": 12, "audio_transcript": speech},
            {"scene_id": 2, "start": 23, "ocr_text": "Обнаружены нарушения требований."},
        ]
        output = {"executive_summary": "Синтетический отчёт.", "topics": [], "key_points": []}
        result = core.postprocess_text_llm_payload(output, scenes)
        self.assertEqual(result["key_points"], [{
            "scene_id": 1,
            "time": "00:00:12",
            "text": f"В речи сообщается: «{speech.rstrip('.')}».",
            "evidence": ["speech"],
        }])

    def test_omitted_spoken_results_retain_both_ends_of_the_quote(self):
        context = "в отчёте версии предварительного монтажа, " * 4
        cases = {
            "late_refutation": (
                "Обнаружены нарушения требований " + context
                + "но затем выяснилось, что нарушений не было."
            ),
            "no_refutation": (
                "Обнаружены нарушения требований " + context
                + "о чём затем сообщили комиссии."
            ),
            "early_refutation": (
                "Нарушений требований не было " + context
                + "а заключение передали комиссии."
            ),
        }
        for case, speech in cases.items():
            with self.subTest(case=case):
                scene = {"scene_id": 1, "start": 12, "audio_transcript": speech}
                output = {"executive_summary": "Синтетический отчёт.", "topics": [], "key_points": []}
                result = core.postprocess_text_llm_payload(output, [scene])
                point, = result["key_points"]
                self.assertIn(f"«{speech.rstrip('.')}»", point["text"])
                self.assertEqual((point["scene_id"], point["time"], point["evidence"]), (1, "00:00:12", ["speech"]))
                self.assertIn(speech, result["scene_enrichment"][0]["improved_description"])
                self.assertEqual(scene["audio_transcript"], speech)

    def test_source_quote_does_not_inherit_opposite_ocr_or_a_model_claim(self):
        speech = (
            "Обнаружены нарушения требований "
            + ("в отчёте версии предварительного монтажа, " * 4)
            + "но затем выяснилось, что нарушений не было."
        )
        scene = {"scene_id": 1, "start": 12, "audio_transcript": speech,
                 "ocr_text": "Обнаружены нарушения требований."}
        output = {"executive_summary": "Синтетический отчёт.", "topics": [],
                  "key_points": [{"scene_id": 1, "text": "Комиссия признала нарушения."}]}
        result = core.postprocess_text_llm_payload(output, [scene])
        point, = result["key_points"]
        self.assertIn(f"«{speech.rstrip('.')}»", point["text"])
        self.assertEqual(point["evidence"], ["speech"])
        self.assertEqual(scene["ocr_text"], "Обнаружены нарушения требований.")

    def test_oversize_spoken_result_stays_in_its_original_transcript(self):
        speech = (
            "Обнаружены нарушения требований "
            + ("в отчёте версии предварительного монтажа, " * 8)
            + "но при перепроверке нарушений не обнаружили."
        )
        source = {"scene_id": 1, "start": 12, "audio_transcript": speech,
                  "ocr_text": "Обнаружены нарушения требований."}
        for claim in ("", "Комиссия подтвердила результат.", speech):
            with self.subTest(omitted=not claim, exact=claim == speech):
                output = {"executive_summary": "Синтетический отчёт.", "topics": [],
                          "key_points": [{"scene_id": 1, "text": claim}] if claim else []}
                scenes = [copy.deepcopy(source)]
                result = core.postprocess_text_llm_payload(output, scenes)
                self.assertEqual(result["key_points"], [])
                desc = result["scene_enrichment"][0]["improved_description"]
                self.assertIn("в исходном транскрипте", desc)
                self.assertNotIn(speech[:100], desc)
                self.assertEqual(scenes, [source])

    def test_related_scene_enrichment_cannot_replace_a_complete_spoken_correction(self):
        initial = "Проверка обнаружила нарушения."
        speech = (
            initial + " Речь шла об отчёте, который подготовили для обсуждения на комиссии. "
            + "Повторная проверка не подтвердила этот вывод."
        )
        scenes = [{"scene_id": sid, "start": sid * 12, "audio_transcript": speech}
                  for sid in (1, 2)]
        payload = {
            "executive_summary": "Синтетический отчёт.",
            "topics": [],
            "key_points": [{"scene_id": 2, "text": "Первоначальный результат признали окончательным."}],
            "scene_enrichment": [{"scene_id": 2, "topic": "Результат проверки", "key_points": [initial]}],
        }
        result = core.postprocess_text_llm_payload(payload, scenes)
        self.assertTrue(result["key_points"])
        for point in result["key_points"]:
            self.assertIn(f"«{speech.rstrip('.')}»", point["text"])
            self.assertEqual(point["evidence"], ["speech"])

    def test_supported_early_statement_keeps_the_late_spoken_correction(self):
        first = "Обнаружены нарушения требований."
        late = "После дополнительной проверки выяснилось, что нарушений не было."
        speech = first + " " + ("Эта запись входила в предварительный отчёт. " * 3) + late
        quoted = f"«{first.removesuffix('.')}»"
        examples = [(claim, ocr) for claim in (first, first.removesuffix(".")) for ocr in ("", first)]
        examples.append((quoted, quoted))
        for claim, ocr in examples:
            with self.subTest(claim=claim, ocr=ocr):
                scene = {"scene_id": 1, "start": 12, "audio_transcript": speech, "ocr_text": ocr}
                original = copy.deepcopy(scene)
                payload = {"executive_summary": "Синтетический отчёт.", "topics": [],
                           "key_points": [{"scene_id": 1, "text": claim}]}
                point, = core.postprocess_text_llm_payload(payload, [scene])["key_points"]
                self.assertIn(f"«{speech.removesuffix('.')}»", point["text"])
                self.assertEqual((point["time"], point["evidence"]), ("00:00:12", ["speech"]))
                self.assertEqual(scene, original)

    def test_ocr_echo_cannot_publish_a_multi_sentence_excerpt_from_speech(self):
        excerpt = "The test initially passed. This status was logged."
        correction = "A second test invalidated that result."
        scene = {"scene_id": 1, "start": 12, "audio_transcript": f"{excerpt} {correction}",
                 "ocr_text": excerpt}
        payload = {
            "executive_summary": "Review of the test.",
            "topics": [],
            "key_points": [{"scene_id": 1, "text": excerpt}],
            "scene_enrichment": [{"scene_id": 1, "improved_description": excerpt, "key_points": [excerpt]}],
        }
        result = core.postprocess_text_llm_payload(payload, [scene])
        point, = result["key_points"]
        self.assertIn(correction.removesuffix("."), point["text"])
        self.assertEqual(point["evidence"], ["speech"])
        self.assertIn(correction.removesuffix("."), result["scene_enrichment"][0]["improved_description"])
        self.assertNotIn(excerpt, result["scene_enrichment"][0]["key_points"])

    def test_structured_ocr_keeps_independent_rows_without_echoing_partial_speech(self):
        initial = "Объектов группы «опор»: 12."
        independent = "Объектов группы «стоек»: 3."
        speech = initial + " По уточнённому подсчёту опор оказалось 8."
        scene = {"scene_id": 1, "start": 12, "audio_transcript": speech,
                 "ocr_text": f"{initial}\n{independent}"}
        payload = {"executive_summary": "Синтетический отчёт.", "topics": [],
                   "key_points": [{"scene_id": 1, "text": initial}, {"scene_id": 1, "text": independent}]}
        result = core.postprocess_text_llm_payload(payload, [scene])
        by_text = {point["text"]: point["evidence"] for point in result["key_points"]}
        self.assertEqual(len(by_text), 2)
        self.assertEqual(by_text[independent], ["ocr"])
        self.assertNotIn(initial, by_text)
        quote, = [text for text, evidence in by_text.items() if evidence == ["speech"]]
        self.assertIn(f"«{speech.removesuffix('.')}»", quote)

    def test_overlength_early_statement_cannot_be_rescued_by_its_ocr_echo(self):
        initial = "Inspection shows a fault."
        correction = "A retest proved the system was working."
        speech = initial + (" The initial reading was recorded before calibration." * 6) + " " + correction
        scene = {"scene_id": 1, "start": 12, "audio_transcript": speech, "ocr_text": initial}
        payload = {"executive_summary": "Review of findings.", "topics": [],
                   "key_points": [{"scene_id": 1, "text": initial}]}
        result = core.postprocess_text_llm_payload(payload, [scene])
        self.assertEqual(result["key_points"], [])
        self.assertEqual(scene["audio_transcript"], speech)
        self.assertEqual(scene["ocr_text"], initial)

    def test_typographic_edits_do_not_detach_a_claim_from_spoken_context(self):
        cases = (
            ("Prototype is approved. That was provisional; the board rejected it.",
             "Prototype is approved!"),
            ("Узел – безопасен. Это было предварительное мнение; испытание выявило опасность.",
             "Узел — безопасен."),
            ("The engineer said “calibration passed”. A second measurement disproved that.",
             'The engineer said «calibration passed».'),
        )
        for speech, echo in cases:
            with self.subTest(echo=echo):
                scene = {"scene_id": 1, "start": 12, "audio_transcript": speech, "ocr_text": echo}
                original = copy.deepcopy(scene)
                payload = {
                    "executive_summary": "Синтетический отчёт.", "topics": [],
                    "key_points": [{"scene_id": 1, "text": echo}],
                    "scene_enrichment": [{"scene_id": 1, "improved_description": echo, "key_points": [echo]}],
                }
                result = core.postprocess_text_llm_payload(payload, [scene])
                quoted = f"«{speech.removesuffix('.')}»"
                point, = result["key_points"]
                self.assertIn(quoted, point["text"])
                self.assertEqual(point["evidence"], ["speech"])
                enrichment = result["scene_enrichment"][0]
                self.assertIn(quoted, enrichment["improved_description"])
                self.assertNotIn(echo, enrichment["key_points"])
                self.assertEqual(scene, original)

    def test_typographic_echo_is_held_in_structured_ocr_but_independent_row_survives(self):
        initial = "Объектов группы «опор»: 12."
        echo = 'Объектов группы "опор": 12.'
        independent = "Объектов группы «стоек»: 3."
        speech = initial + " После сверки число опор исправили на 8."
        scene = {"scene_id": 1, "start": 12, "audio_transcript": speech,
                 "ocr_text": f"{echo}\n{independent}"}
        payload = {"executive_summary": "Синтетический отчёт.", "topics": [], "key_points": []}
        result = core.postprocess_text_llm_payload(payload, [scene])
        self.assertEqual(result["key_points"], [
            {"scene_id": 1, "time": "00:00:12", "text": independent, "evidence": ["ocr"]},
        ])

    def test_typographic_matching_preserves_value_sign_units_and_negation(self):
        cases = (
            ("Узел – небезопасен.", "Узел — безопасен."),
            ("Смещение – 5 мм.", "Смещение +5 мм."),
            ("Температура: −5 °C.", "Температура: +5 °C."),
            ("Уклон не более 1:20.", "Уклон не менее 1:20."),
            ("Длина: 1.20 м.", "Длина: 1,20 мм."),
        )
        for original, other in cases:
            with self.subTest(other=other):
                scene = {"scene_id": 1, "start": 12, "ocr_text": other,
                         "audio_transcript": original + " Это данные предыдущей сессии."}
                payload = {"executive_summary": "Синтетический отчёт.", "topics": [],
                           "key_points": [{"scene_id": 1, "text": other}]}
                result = core.postprocess_text_llm_payload(payload, [scene])
                point, = result["key_points"]
                self.assertEqual((point["text"], point["evidence"]), (other, ["ocr"]))

    def test_editorial_stop_variants_keep_the_rest_of_the_utterance(self):
        first = "Prototype is approved"
        speech = f"{first}. That was provisional; the board rejected it."
        for excerpt in (first + "…", first + "...", first + "．．．", first + "｡", f"«{first}…»"):
            with self.subTest(excerpt=excerpt):
                scene = {"scene_id": 1, "start": 12, "audio_transcript": speech, "ocr_text": excerpt}
                payload = {
                    "executive_summary": "Synthetic report.", "topics": [],
                    "key_points": [{"scene_id": 1, "text": excerpt}],
                    "scene_enrichment": [{"scene_id": 1, "improved_description": excerpt, "key_points": [excerpt]}],
                }
                result = core.postprocess_text_llm_payload(payload, [scene])
                point, = result["key_points"]
                quoted = f"«{speech.removesuffix('.')}»"
                self.assertIn(quoted, point["text"])
                self.assertEqual(point["evidence"], ["speech"])
                self.assertIn(quoted, result["scene_enrichment"][0]["improved_description"])
                self.assertNotIn(excerpt, result["scene_enrichment"][0]["key_points"])
                self.assertEqual(scene["audio_transcript"], speech)
                self.assertEqual(scene["ocr_text"], excerpt)

    def test_context_matching_respects_question_and_numeric_boundaries(self):
        cases = (
            ("Prototype is approved?", "Prototype is approved."),
            ("Prototype is approved？", "Prototype is approved."),
            ("Prototype is approved?!", "Prototype is approved."),
            ("Prototype is approved…?", "Prototype is approved."),
            ("Смещение: −5 мм.", "5 мм."),
            ("Смещение: − 5 мм.", "5 мм."),
            ("Температура: +5,2.", "Температура: +5."),
            ("Результат: 5!.", "Результат: 5."),
            ("Результат: 5 !.", "Результат: 5."),
        )
        for spoken, independent in cases:
            with self.subTest(spoken=spoken, independent=independent):
                scene = {"scene_id": 1, "start": 12, "ocr_text": independent,
                         "audio_transcript": spoken + " The remarks apply to an earlier test."}
                payload = {"executive_summary": "Synthetic report.", "topics": [],
                           "key_points": [{"scene_id": 1, "text": independent}]}
                result = core.postprocess_text_llm_payload(payload, [scene])
                point, = result["key_points"]
                self.assertEqual((point["text"], point["evidence"]), (independent, ["ocr"]))

    def test_standard_number_remains_as_in_generic_report(self):
        result = self._run()
        self.assertIn("СП 1.13.130.2020", result["executive_summary"])

    def test_key_point_count_is_exactly_the_expected_number(self):
        """A count check, not just set membership: collapsing or losing points must fail."""
        result = self._run()
        expected = _load("expected_generic.json")
        self.assertEqual(
            len(result["key_points"]), len(expected["key_points"]),
            f"key_points count drifted: {len(result['key_points'])} vs {len(expected['key_points'])}",
        )
        self.assertEqual(len(result["entities"]), len(expected["entities"]))
        self.assertEqual(len(result["topics"]), len(expected["topics"]))
        self.assertEqual(len(result["scene_enrichment"]), len(expected["scene_enrichment"]))

    def test_no_two_key_points_are_identical(self):
        result = self._run()
        pairs = [
            (int(p["scene_id"]), str(p.get("text", "")).strip().casefold())
            for p in result["key_points"]
        ]
        self.assertEqual(len(pairs), len(set(pairs)), "duplicate (scene, text) survived de-duplication")

    def test_near_duplicate_claims_are_collapsed(self):
        """The fixture contains two identical CADLib claims; exactly one may survive."""
        result = self._run()
        cadlib = [
            p for p in result["key_points"]
            if "cadlib" in str(p.get("text", "")).casefold()
        ]
        self.assertEqual(len(cadlib), 1, f"expected one CADLib claim, got {len(cadlib)}")

    def test_long_report_retains_late_supported_key_points(self):
        """The old config still loads, but cannot silently truncate the analytical list."""

        examples = ("Отметка пола", "Глубина котлована", "Уклон кровли", "Ширина пролета",
                    "Высота ограждений", "Размер проема", "Длина балки", "Количество ступеней",
                    "Освещение в коридоре", "Прочность раствора", "Класс бетона", "Толщина фанеры",
                    "Масса опоры", "Площадь перекрытия", "Сечение провода", "Давление подачи",
                    "Температура воды", "Скорость потока", "Объем бака", "Радиус изгиба",
                    "Огнестойкость перегородки", "Шаг креплений", "Диаметр трубы", "Высота антресоли")
        scenes, points = [], []
        for num, title in enumerate(examples, 1):
            claim = f"{title}: {num * 17} единиц."
            scenes.append({"scene_id": num, "start": num * 90, "end": num * 90 + 10,
                           "audio_transcript": claim, "ocr_text": "", "visual_description": ""})
            points.append({"scene_id": num, "text": claim, "evidence": ["speech"]})
        payload = {"executive_summary": "Сводка проверенных результатов.", "topics": [],
                   "entities": [], "scene_enrichment": [], "key_points": points}
        result = core.postprocess_text_llm_payload(payload, scenes, "")
        self.assertEqual([p["scene_id"] for p in result["key_points"]], list(range(1, 25)))
        self.assertIn("Высота антресоли", result["key_points"][-1]["text"])

    def test_two_supported_distinct_claims_stay_together_in_one_spoken_quote(self):
        claims = ["Отметка антресоли составляет 3120 мм.", "Усилие крепежа составляет 38 кН."]
        scene = {"scene_id": 1, "start": 0, "end": 90, "audio_transcript": " ".join(claims),
                 "ocr_text": "", "visual_description": ""}
        points = [{"scene_id": 1, "text": text, "evidence": ["speech"]}
                  for text in [*claims, claims[0]]]
        payload = {"executive_summary": "Сводка.", "topics": [], "entities": [],
                   "scene_enrichment": [], "key_points": points}
        result = core.postprocess_text_llm_payload(payload, [scene], "")
        point, = result["key_points"]
        self.assertEqual(point["text"], f"В речи говорится: «{scene['audio_transcript'].removesuffix('.')}».")
        self.assertEqual((point["scene_id"], point["evidence"]), (1, ["speech"]))

    def test_shared_excerpt_does_not_merge_two_distinct_spoken_quotes(self):
        repeated = "Архив хранится в закрытой комнате здания."
        changed = "Отметка антресоли составляет 3120 мм."
        alternative = "Отметка антресоли составляет 3320 мм."
        scenes = [
            {"scene_id": 1, "start": 0, "end": 10, "audio_transcript": repeated + " " + changed},
            {"scene_id": 2, "start": 10, "end": 20, "audio_transcript": repeated + " " + alternative},
        ]
        payload = {"executive_summary": "Сводка.", "topics": [], "entities": [], "scene_enrichment": [],
                   "key_points": [{"scene_id": sid, "text": text, "evidence": ["speech"]}
                                  for sid, text in [(1, repeated), (1, changed), (2, repeated), (2, alternative)]]}
        result = core.postprocess_text_llm_payload(payload, scenes, "")
        self.assertEqual([p["scene_id"] for p in result["key_points"]], [1, 2])
        for point, scene in zip(result["key_points"], scenes):
            self.assertEqual(point["text"], f"В речи говорится: «{scene['audio_transcript'].removesuffix('.')}».")
            self.assertEqual(point["evidence"], ["speech"])

    def test_opposite_signed_values_are_distinct_and_need_source(self):

        negative = "Отметка пола составляет −5 мм."
        positive = "Отметка пола составляет +5 мм."
        def run(source, claims):
            scene = {"scene_id": 1, "start": 0, "end": 10, "audio_transcript": source}
            data = {"key_points": [{"scene_id": 1, "text": value, "evidence": ["speech"]}
                                   for value in claims]}
            return " ".join(p["text"] for p in core.postprocess_text_llm_payload(data, [scene])["key_points"])
        with self.subTest("both signs occur"):
            both = run(f"{negative} {positive}", [negative, positive])
            self.assertIn(negative, both)
            self.assertIn(positive.removesuffix("."), both)
        with self.subTest("unsupported positive sign"):
            self.assertNotIn("+5 мм", run(negative, [positive]))

    def test_extra_claim_cannot_add_unsupported_value_or_unit(self):

        true_claim = "Отметка антресоли составляет 3120 мм."
        other_claim = "Усилие крепежа составляет 38 кН."
        scene = {"scene_id": 1, "start": 0, "end": 10,
                 "audio_transcript": true_claim + " " + other_claim}
        for unsupported in ("Отметка антресоли составляет 3270 мм.",
                            "Отметка антресоли составляет 3120 см."):
            with self.subTest(unsupported=unsupported):
                data = {"key_points": [{"scene_id": 1, "text": value, "evidence": ["speech"]}
                                       for value in (unsupported, other_claim)]}
                text = " ".join(p["text"] for p in core.postprocess_text_llm_payload(data, [scene])["key_points"])
                self.assertNotIn(unsupported, text)
                self.assertIn(other_claim.removesuffix("."), text)

    def test_near_duplicate_claims_are_never_left_identical(self):
        """Cross-scene near-duplicates must not survive as identical strings.

        The chain rewrites a repeated claim from its scene enrichment when one is
        available, otherwise keeps the scene's own claim. Either way the report must
        not end up carrying the same sentence twice.
        """
        segs = [
            {"scene_id": 1, "start": 0.0, "end": 10.0,
             "audio_transcript": "Проверка коллизий выполняется в CADLib.",
             "ocr_text": "CADLib", "visual_description": "Окно проверки."},
            {"scene_id": 2, "start": 10.0, "end": 20.0,
             "audio_transcript": "Далее открываем результаты проверки.",
             "ocr_text": "Результаты", "visual_description": "Таблица результатов."},
        ]
        pay = {
            "executive_summary": "Проверка коллизий.",
            "topics": ["проверка"],
            "key_points": [
                {"scene_id": 1, "time": "00:00:00", "text": "Проверка коллизий выполняется в CADLib.", "evidence": ["speech"]},
                {"scene_id": 2, "time": "00:00:10", "text": "Проверка коллизий выполняется в CADLib.", "evidence": ["speech"]},
            ],
            "entities": [], "scene_enrichment": [], "uncertainties": [],
        }
        result = core.postprocess_text_llm_payload(pay, segs, "")
        texts = [str(p.get("text", "")).strip().casefold() for p in result["key_points"]]
        self.assertEqual(len(texts), len(set(texts)),
                         f"identical claim survived twice: {texts}")

    def test_every_report_has_distinct_claims(self):
        result = self._run()
        texts = [str(p.get("text", "")).strip().casefold() for p in result["key_points"]]
        self.assertEqual(len(texts), len(set(texts)), "report contains duplicate claim text")

    def test_chain_is_deterministic(self):
        first = self._run()
        second = self._run()
        self.assertEqual(
            json.dumps(first, ensure_ascii=False, sort_keys=True),
            json.dumps(second, ensure_ascii=False, sort_keys=True),
        )

    def test_chain_does_not_mutate_its_input(self):
        payload_copy = copy.deepcopy(self.payload)
        segments_copy = copy.deepcopy(self.segments)
        self._run()
        self.assertEqual(payload_copy, self.payload)
        self.assertEqual(segments_copy, self.segments)

    def test_unsupported_claim_uses_current_scene_speech(self):
        scenes = [
            {"scene_id": 1, "audio_transcript": "Первый кадр показывает таблицу."},
            {"scene_id": 2, "audio_transcript": "Диктор объясняет настройку камеры."},
        ]
        payload = {"key_points": [{"scene_id": 2, "text": "Марсоход отправился на орбиту."}]}
        result = core.postprocess_text_llm_payload(payload, scenes)
        point = next(point for point in result["key_points"] if point["scene_id"] == 2)
        self.assertIn("Диктор объясняет настройку камеры", point["text"])
        self.assertEqual(point["evidence"], ["speech"])

    def test_requirement_scene_does_not_invent_a_specific_id(self):
        scene = {
            "scene_id": 1,
            "start": 0.0,
            "end": 4.0,
            "ocr_text": "ID требования: 90210. Сегментация. Генерация калькулятора.",
        }
        claim = "Сегментация. Генерация калькулятора."
        payload = {
            "executive_summary": claim,
            "key_points": [{"scene_id": 1, "text": claim, "evidence": ["ocr"]}],
        }
        for profile in ("generic",):
            with self.subTest(profile=profile):

                result = core.postprocess_text_llm_payload(copy.deepcopy(payload), [scene])
                self.assertTrue(result["key_points"])
                self.assertNotIn("44846", json.dumps(result, ensure_ascii=False))

    def test_finalizer_links_entities_without_rewriting_summary(self):
        segments = [{"scene_id": 1, "ocr_text": "Workspace Monitor"}]
        payload = {"executive_summary": "Текст исходной сводки.", "topics": [],
                   "key_points": [], "entities": [{"name": "Workspace Monitor", "scene_ids": [99]}],
                   "scene_enrichment": []}
        result = core.postprocess_text_llm_payload(payload, segments)
        self.assertEqual(result["executive_summary"], payload["executive_summary"])
        self.assertEqual(result["entities"][0]["scene_ids"], [1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
