from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "vce_compare_runs.py"
SPEC = importlib.util.spec_from_file_location("vce_compare_runs", SCRIPT)
COMPARE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(COMPARE)


class VCECompareRunsTests(unittest.TestCase):
    def test_missing_video_path_does_not_substitute_unique_same_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Downloads"
            root.mkdir()
            actual = root / "renamed-folder"
            actual.mkdir()
            video = actual / "telegram-cloud-document.mp4"
            video.write_bytes(b"fake video")
            with self.assertRaisesRegex(ValueError, "укажи подтверждённый путь") as error:
                COMPARE.resolve_video_path(Path(tmp) / "old-folder" / video.name, search_root=root)
            self.assertIn(str(video), str(error.exception))

    def test_missing_video_path_shows_candidates_without_guessing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Downloads"
            root.mkdir()
            candidate = root / "actual-video.mp4"
            candidate.write_bytes(b"fake video")
            with self.assertRaisesRegex(ValueError, "actual-video.mp4"):
                COMPARE.resolve_video_path(root / "wrong-name.mp4", search_root=root)

    def test_missing_video_path_rejects_duplicate_same_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Downloads"
            (root / "one").mkdir(parents=True)
            (root / "two").mkdir(parents=True)
            (root / "one" / "same.mp4").write_bytes(b"1")
            (root / "two" / "same.mp4").write_bytes(b"2")
            with self.assertRaisesRegex(ValueError, "укажи подтверждённый путь") as error:
                COMPARE.resolve_video_path(root / "missing" / "same.mp4", search_root=root)
            for name in ("one", "two"):
                self.assertIn(str(root / name / "same.mp4"), str(error.exception))

    def test_profile_file_accepts_named_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "profiles.json"
            path.write_text(json.dumps({
                "profiles": [
                    {"name": "baseline", "settings": {}},
                    {"name": "medium", "settings": {"whisper_model": "medium"}},
                ]
            }), encoding="utf-8")
            profiles = COMPARE.load_profiles(path)
            self.assertEqual([p["name"] for p in profiles], ["baseline", "medium"])
            self.assertEqual(profiles[1]["settings"], {"whisper_model": "medium"})

    def test_rejects_unknown_setting_before_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "profiles.json"
            path.write_text(json.dumps({
                "profiles": [{"name": "bad", "settings": {"random_switch": True}}]
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "random_switch"):
                COMPARE.load_profiles(path)

    def test_retired_memory_base_ignored_without_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old-settings.json"
            raw = b'{"ram_mode":"ram+","ramplus_retention_policy":"old","whisper_model":"large"}'
            path.write_bytes(raw)
            base = COMPARE.read_object(path)
            form = COMPARE.effective_settings(base, {})
            self.assertNotIn("ram_mode", form)
            self.assertNotIn("ramplus_retention_policy", form)
            self.assertEqual(form["whisper_model"], "large")
            self.assertEqual(base, json.loads(raw))
            self.assertEqual(path.read_bytes(), raw)
            self.assertEqual(form, COMPARE.effective_settings({"whisper_model": "large"}, {}))

    def test_explicit_retired_memory_ab_profiles_rejected_before_upload(self):
        for key, value in (("ram_mode", "ram+"), ("ram_mode", "ram-"),
                           ("ramplus_retention_policy", None)):
            with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "profiles.json"
                raw = json.dumps({"profiles": [
                    {"name":"baseline","settings":{}},
                    {"name":"legacy-memory","settings":{key:value}}
                ]}).encode()
                path.write_bytes(raw)
                with self.assertRaisesRegex(ValueError, "режима памяти удалены.*legacy-memory.*" + key):
                    COMPARE.load_profiles(path)
                with self.assertRaisesRegex(ValueError, "режима памяти удалены.*" + key):
                    COMPARE.effective_settings({}, {key:value})
                self.assertEqual(path.read_bytes(), raw)

    def test_mode_fields_match_web_ui_without_mutating_base_settings(self):
        base = {"analysis_mode": "full", "whisper_model": "large", "generate_txt": True}
        form = COMPARE.effective_settings(base, {"analysis_mode": "ocr_only"})
        self.assertEqual(form["analysis_mode"], "ocr_only")
        self.assertEqual(form["skip_audio"], "true")
        self.assertEqual(form["skip_visual"], "true")
        self.assertEqual(form["generate_txt"], "false")
        self.assertEqual(base["generate_txt"], True)
        self.assertEqual(form["whisper_model"], "large")

    def test_saved_prompts_are_not_resent_when_profile_does_not_override_them(self):
        base = {
            "visual_user_prompt": "v" * 1420,
            "summary_user_prompt": "s" * 2138,
            "whisper_model": "large",
        }
        form = COMPARE.effective_settings(base, {})
        self.assertNotIn("visual_user_prompt", form)
        self.assertNotIn("summary_user_prompt", form)
        self.assertEqual(form["whisper_model"], "large")

    def test_explicit_prompt_overrides_are_sent_when_within_api_limits(self):
        base = {"visual_user_prompt": "long saved prompt", "summary_user_prompt": "long saved summary"}
        form = COMPARE.effective_settings(base, {
            "visual_user_prompt": "Опиши только видимые детали.",
            "summary_user_prompt": "Сделай краткий итог.",
        })
        self.assertEqual(form["visual_user_prompt"], "Опиши только видимые детали.")
        self.assertEqual(form["summary_user_prompt"], "Сделай краткий итог.")

    def test_explicit_overlong_prompt_is_rejected_before_upload(self):
        for field, limit in (("visual_user_prompt", 1000), ("summary_user_prompt", 2000)):
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, str(limit)):
                    COMPARE.effective_settings({}, {field: "x" * (limit + 1)})

    def test_profile_loader_rejects_non_string_prompt_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "profiles.json"
            path.write_text(json.dumps({
                "profiles": [{"name": "bad-prompt", "settings": {"visual_user_prompt": 42}}]
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "должен быть строкой"):
                COMPARE.load_profiles(path)

    def test_apple_ocr_and_text_postprocessing_settings_are_passed_per_run(self):
        base = {
            "enable_apple_ocr": True,
            "text_llm_enabled": True,
            "text_llm_model": "mlx-community/Qwen3.5-9B-MLX-4bit",
            "text_llm_max_tokens": 4096,
        }
        form = COMPARE.effective_settings(base, {
            "enable_apple_ocr": False,
            "text_llm_enabled": False,
            "text_llm_max_tokens": 2048,
        })
        self.assertEqual(form["enable_apple_ocr"], "false")
        self.assertEqual(form["text_llm_enabled"], "false")
        self.assertEqual(form["text_llm_max_tokens"], "2048")
        self.assertTrue(base["enable_apple_ocr"])
        self.assertTrue(base["text_llm_enabled"])

    def test_form_booleans_are_lowercase_and_overrides_are_per_run(self):
        base = {"enable_apple_ocr": False, "keyframes_per_scene": 5}
        form = COMPARE.effective_settings(base, {"enable_apple_ocr": True, "keyframes_per_scene": 2})
        self.assertEqual(form["enable_apple_ocr"], "true")
        self.assertEqual(form["keyframes_per_scene"], "2")
        self.assertFalse(base["enable_apple_ocr"])


    def test_retired_profile_false_is_inert_and_true_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "profiles.json"
            legacy = {"enable_ffmpeg_ocr": False, "ffmpeg_ocr_workers": 4, "ffmpeg_ocr_interval": 2}
            path.write_text(json.dumps({"profiles": [{"name": "legacy", "settings": legacy}]}), encoding="utf-8")
            saved = path.read_bytes()
            profile, = COMPARE.load_profiles(path)
            form = COMPARE.effective_settings({"enable_apple_ocr": False}, profile["settings"])
            self.assertFalse(set(legacy) & set(form))
            self.assertEqual(form["enable_apple_ocr"], "false")
            self.assertEqual(path.read_bytes(), saved)
            path.write_text(json.dumps({"profiles": [{"name": "legacy", "settings": {**legacy, "enable_ffmpeg_ocr": True}}]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "OCR удалён"):
                COMPARE.load_profiles(path)
            with self.assertRaisesRegex(ValueError, "OCR удалён"):
                COMPARE.effective_settings({}, {"enable_ffmpeg_ocr": True})

    def test_report_includes_structured_analysis_and_stage_timings(self):
        payload = {
            "meta": {
                "source": "lecture.mp4", "duration": 60, "process_time": 30,
                "scene_count": 1, "global_summary": "Raw summary",
                "timings": {
                    "whisper": {"inference_time": 4.2},
                    "vlm": {"inference_time": 7.5},
                    "apple_ocr": {"inference_time": 0.8},
                    "ffmpeg_ocr": {"inference_time": 0.0},
                },
            },
            "enhanced_analysis": {
                "executive_summary": "Structured summary",
                "topics": ["Building code"],
                "key_points": [{"scene_id": 1, "time": "00:00:01", "text": "Ramp slope rule", "evidence": ["ocr"]}],
                "entities": [{"name": "SP 1.13130.2020", "type": "standard", "scene_ids": [1]}],
                "uncertainties": ["The final violation is not visually confirmed."],
                "scene_enrichment": [{"scene_id": 1, "topic": "Search", "improved_description": "Answer shown on screen", "key_points": ["The value 1:20 is visible."]}],
            },
            "text_llm": {"status": "success", "model": "Qwen3.5", "inference_time": 3.1},
            "segments": [{"start": 0, "end": 4, "audio_transcript": "Ramp slope", "ocr_text": "1:20", "ffmpeg_ocr_text": "Extra text"}],
        }
        report = COMPARE.make_report("baseline", payload, 31.4)
        for expected in ("Structured summary", "Raw summary", "Building code", "Ramp slope rule",
                         "SP 1.13130.2020", "НЕОПРЕДЕЛЁННОСТИ", "The final violation is not visually confirmed.", "3.10", "7.50", "Apple OCR"):
            self.assertIn(expected.casefold(), report.casefold())

    def test_stage_time_extraction_uses_all_available_models(self):
        payload = {
            "meta": {"timings": {"whisper": {"inference_time": 1.0}, "vlm": {"inference_time": 2.0}}},
            "text_llm": {"inference_time": 3.0},
        }
        self.assertEqual(COMPARE._stage_times(payload), [("Whisper", 1.0), ("Qwen3-VL", 2.0), ("Qwen3.5 text", 3.0)])

    def test_report_extracts_transcript_and_summary(self):
        payload = {
            "meta": {"source": "lecture.mp4", "duration": 60, "process_time": 30,
                     "scene_count": 1, "global_summary": "Итог лекции"},
            "segments": [{"start": 0, "end": 4, "audio_transcript": "Привет, мир",
                          "visual_description": "На экране слайд"}],
        }
        report = COMPARE.make_report("test", payload, 31.4)
        self.assertIn("Итог лекции", report)
        self.assertIn("Речь: Привет, мир", report)
        self.assertIn("Визуально: На экране слайд", report)
        self.assertIn("00:00:00.000", report)


if __name__ == "__main__":
    unittest.main()
