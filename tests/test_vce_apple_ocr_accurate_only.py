"""Inert native call argument test; no engine/model/OCR imports."""
import ast
import json
from pathlib import Path
import re
import sys
import types
import unittest
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[1]
TREE = ast.parse((ROOT / "VideoContextEngine_v3.19.py").read_text())

class AccurateOnly(unittest.TestCase):
    def test_legacy_setting_never_controls_native_recognition(self):
        node = next(n for n in TREE.body if getattr(n, "name", "") == "apple_vision_ocr")
        calls = []
        mock = types.SimpleNamespace(OCR=lambda image,**kw: calls.append(kw) or
                                     types.SimpleNamespace(recognize=lambda: [("literal", .75)]))
        for previous in ("fast", "accurate", "invalid", None, 1):
            queried = []
            def setting(k,default):
                queried.append(k)
                return previous if k=="apple_ocr_recognition_level" else default
            env = dict(Image=types.SimpleNamespace(Image=object),
                       _vce_effective_vision_locales=lambda _: ["en-US"],
                       setting=setting,re=re)
            exec(compile(ast.Module([node], []), "<inert engine definition>", "exec"),env)
            with patch.dict(sys.modules, {"ocrmac":types.SimpleNamespace(ocrmac=mock)}):
                self.assertEqual(env[node.name](object()),"literal")
            self.assertNotIn("apple_ocr_recognition_level",queried)
        self.assertEqual(calls,[{"recognition_level":"accurate","language_preference":["en-US"],
                                "confidence_threshold":.30,"detail":True}]*5)

    def test_templates_no_recognition_level_option(self):
        for p in (ROOT/"config").glob("videocontext_settings.*example.json"):
            self.assertNotIn("apple_ocr_recognition_level",json.loads(p.read_text()))

if __name__=="__main__":
    unittest.main()
