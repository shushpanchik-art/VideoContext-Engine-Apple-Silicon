import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
class TestVCERecognitionLanguagesPatch(unittest.TestCase):
    def _assert_clocked_asr_input(self, engine):
        whisper_calls = [
            node for node in ast.walk(engine)
            if isinstance(node, ast.Call) and node.args
            and ast.unparse(node.func) == "asyncio.to_thread"
            and ast.unparse(node.args[0]) == "w_model.transcribe"
        ]
        self.assertEqual(len(whisper_calls), 1)
        self.assertEqual(ast.unparse(whisper_calls[0].args[1]), "str(audio_wav)")

        caller = next(n for n in engine.body
                      if isinstance(n, ast.AsyncFunctionDef) and n.name == "analyze_video")
        assignments = [n for n in ast.walk(caller) if isinstance(n, ast.Assign)]
        def values(target):
            return [ast.unparse(n.value) for n in assignments
                    if any(ast.unparse(t) == target for t in n.targets)]

        # The WAV is owned by the same original-source presentation adapter,
        # not a different recovered file or a direct unclocked model input.
        self.assertEqual(values("original_timeline"), [
            "await asyncio.to_thread(_vce_video_timeline, original_input_path, audio_only=_vce_audio_only_fallback)"])
        self.assertEqual(values("presentation"), ["original_timeline['presentation_source']"])
        self.assertEqual(values("source_presentation"), ["(original_input_path, original_timeline)"])
        prepares = [n.value for n in assignments
                    if any(ast.unparse(t) == "audio_context" for t in n.targets)
                    and isinstance(n.value, ast.Call)]
        self.assertEqual(len(prepares), 1)
        self.assertEqual(ast.unparse(prepares[0].func), "clocked_audio")
        self.assertEqual([ast.unparse(a) for a in prepares[0].args],
                         ["_vce_which_binary('ffmpeg')", "original_input_path", "presentation"])
        kwargs = {kw.arg: ast.unparse(kw.value) for kw in prepares[0].keywords}
        self.assertEqual(kwargs["expected_snapshot"], "original_stat")
        self.assertEqual(kwargs["ordinal"], "0")
        self.assertEqual(kwargs["check_cancelled"], "_vce_timeline_cancel")
        self.assertEqual(values("audio_prepare_task"), [
            "None", "asyncio.create_task(asyncio.to_thread(audio_context.__enter__))"])
        self.assertEqual(values("audio_wav"), ["None"])
        self.assertEqual(values("(audio_wav, observed_audio, audio_samples, audio_packet_end)"),
                         ["await asyncio.shield(audio_prepare_task)"])
        self.assertEqual(sum(isinstance(n, ast.Name) and n.id == "audio_wav"
                             and isinstance(n.ctx, ast.Store) for n in ast.walk(caller)), 2)
        self.assertEqual(values("audio_holder"), ["None", "audio_context"])

    def test_clocked_asr_rejects_direct_source_fallback(self):
        engine = ast.parse((ROOT / "VideoContextEngine_v3.19.py").read_text(encoding="utf-8"))
        call = next(n for n in ast.walk(engine) if isinstance(n, ast.Call) and n.args
                    and ast.unparse(n.func) == "asyncio.to_thread"
                    and ast.unparse(n.args[0]) == "w_model.transcribe")
        call.args[1] = ast.Name(id="temp_path", ctx=ast.Load())
        with self.assertRaises(AssertionError):
            self._assert_clocked_asr_input(engine)

    def test_current_engine_recognition_parseable(self):
        source = (ROOT / "VideoContextEngine_v3.19.py").read_text(encoding="utf-8")
        updated = source
        engine = ast.parse(source)
        self._assert_clocked_asr_input(engine)
        self.assertNotIn("_vce_transcribe_allowed_language_chunks", updated)
        self.assertIn("recognition_languages_json", updated)
        self.assertIn("_vce_effective_vision_locales", updated)
        self.assertNotIn("_vce_tesseract_installed_languages", updated)
        self.assertIn("_vce_language_policy_prompt(recognition_languages)", updated)
        self.assertNotIn("language_preference=None", updated)

    def test_current_web_ui_has_multiple_language_checkboxes(self):
        source = (ROOT / "videocontext_web_ui.html").read_text(encoding="utf-8")
        updated = source
        self.assertIn('id="cfg-recognition-languages"', updated)
        self.assertIn('value="ru"', updated)
        self.assertIn('value="en"', updated)
        self.assertIn("recognition_languages_json", updated)
        self.assertIn("fillRecognitionLanguageChecks(s)", updated)

    def test_config_migrates_legacy_apple_vision_locales_and_preserves_other_keys(self):
        source = (ROOT / "VideoContextEngine_v3.19.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        names = {"_VCE_RECOGNITION_LANGUAGE_CATALOG", "_VCE_DEFAULT_RECOGNITION_LANGUAGES"}
        nodes = [n for n in tree.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in n.targets)]
        nodes += [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_vce_legacy_apple_languages"]
        env = {}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "<language seam>", "exec"), env)
        original = {"apple_ocr_languages": ["ru-RU", "en-US"], "visual_user_prompt": "keep this", "custom_setting": 17}
        before = dict(original)
        self.assertEqual(env["_vce_legacy_apple_languages"](original["apple_ocr_languages"]), ["ru", "en"])
        self.assertEqual(original, before)



if __name__ == "__main__":
    unittest.main()
