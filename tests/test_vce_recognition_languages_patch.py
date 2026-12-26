import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
class TestVCERecognitionLanguagesPatch(unittest.TestCase):
    def test_current_engine_recognition_parseable(self):
        source = (ROOT / "VideoContextEngine_v3.19.py").read_text(encoding="utf-8")
        updated = source
        engine = ast.parse(source)
        whisper_calls = [
            node for node in ast.walk(engine)
            if isinstance(node, ast.Call) and node.args
            and ast.unparse(node.func) == "asyncio.to_thread"
            and ast.unparse(node.args[0]) == "w_model.transcribe"
        ]
        self.assertEqual(len(whisper_calls), 1)
        self.assertEqual(ast.unparse(whisper_calls[0].args[1]), "temp_path")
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
