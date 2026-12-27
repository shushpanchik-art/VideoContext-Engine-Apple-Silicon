"""Static and inert fixture checks for the standalone OCR retirement; no engine import."""
import ast
import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from typing import Dict, Any

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "VideoContextEngine_v3.19.py").read_text()
UI = (ROOT / "videocontext_web_ui.html").read_text()
TREE = ast.parse(SOURCE)

class HTTPError(Exception):
    def __init__(self, status_code, detail):
        self.status_code, self.detail = status_code, detail

def fn(name, env):
    node = next(n for n in TREE.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    node.decorator_list = []
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<inert extracted definition>", "exec"), env)
    return env[name]

class StandaloneAppleOnly(unittest.TestCase):
    def test_runtime_has_no_retired_ocr_execution(self):
        names = {n.name for n in TREE.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        self.assertIn("apple_vision_ocr", names)
        self.assertIn("_vce_cached_apple_vision_ocr", names)
        self.assertFalse(any("tesseract" in n or "ffmpeg_ocr" in n for n in names))
        self.assertNotIn("cfg-ffmpeg-ocr", UI)
        self.assertNotIn("cfg-tesseract", UI)
        self.assertNotIn("Tesseract", UI)
        self.assertIn("cfg-apple-ocr", UI)
        self.assertIn("ffprobe", SOURCE)
        for name in ("videocontext_settings.apple_silicon.example.json", "videocontext_settings.local-example.json"):
            cfg = json.loads((ROOT / "config" / name).read_text())
            self.assertTrue(cfg["enable_apple_ocr"])
            self.assertFalse(any("ffmpeg_ocr" in k or "tesseract" in k for k in cfg))

    def test_download_dimensions_apple_only(self):
        f = fn("_vce_auto_download_dimension", {})
        self.assertEqual(f(768, "full", False, True), 1472)
        self.assertEqual(f(768, "full", False, False), 883)
        self.assertEqual(f(768, "ocr_only", True, True), 1472)
        self.assertEqual(f(768, "whisper_ocr", True, False), 736)

    def test_explicit_retired_request_rejected_before_processing(self):
        analyze = next(n for n in TREE.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "analyze_video")
        first = analyze.body[0]
        for value in (None, False):
            exec(compile(ast.Module(body=[first], type_ignores=[]), "<first statement>", "exec"),
                 {"enable_ffmpeg_ocr": value, "HTTPException": HTTPError})
        with self.assertRaises(HTTPError) as cm:
            exec(compile(ast.Module(body=[first], type_ignores=[]), "<first statement>", "exec"),
                 {"enable_ffmpeg_ocr": True, "HTTPException": HTTPError})
        self.assertEqual(cm.exception.status_code, 422)
        self.assertIn("Apple Vision", cm.exception.detail)

    def test_old_settings_remain_inert(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            original = b'{"enable_ffmpeg_ocr":true,"enable_apple_ocr":false,"custom":42}'
            path.write_bytes(original)
            env = {"SETTINGS_FILE":path,"json":json,"Dict":Dict,"Any":Any,
                   "HTTPException":HTTPError,"VCE_INFERENCE_BACKEND_LLAMA_CPP":"llama",
                   "TEXT_LLM_DEFAULT_MODEL":"text"}
            fn("_vce_without_retired_visual_settings", env)
            save = fn("save_ui_settings", env)
            with self.assertRaises(HTTPError) as cm:
                asyncio.run(save({"enable_ffmpeg_ocr": True}))
            self.assertEqual(cm.exception.status_code, 422)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(asyncio.run(save({"enable_ffmpeg_ocr":False,"ffmpeg_ocr_workers":8}))["settings"], {})
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(asyncio.run(save({"enable_apple_ocr":True,"enable_ffmpeg_ocr":False}))["settings"],
                             {"enable_apple_ocr":True})
            self.assertEqual(json.loads(path.read_text()), {"enable_ffmpeg_ocr":True,"enable_apple_ocr":True,"custom":42})

    def test_old_read_notice_preserves_explicit_apple_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            original = b'{"enable_ffmpeg_ocr":true,"enable_apple_ocr":false,"custom":42}'
            path.write_bytes(original)
            env = {"SETTINGS_FILE":path,"json":json,"HTTPException":HTTPError,
                   "_vce_legacy_apple_languages":lambda _: ["ru","en"],
                   "_vce_recognition_language_status":lambda: [],
                   "VCE_RUNTIME_PROFILE_BASELINE":"baseline","VCE_INFERENCE_BACKEND_MLX":"mlx",
                   "DEFAULT_VLM_MODEL_GGUF":"vlm","DEFAULT_MMPROJ_GGUF":"mmproj",
                   "DEFAULT_TEXT_LLM_MODEL_GGUF":"llm","TEXT_LLM_DEFAULT_MODEL":"text",
                   "TEXT_LLM_DEFAULT_MAX_TOKENS":1024,"TEXT_LLM_NAME_RECONCILIATION_PROMPT_DEFAULT":"default"}
            settings = asyncio.run(fn("get_ui_settings", env)())
            self.assertIs(settings["enable_apple_ocr"], False)
            self.assertNotIn("enable_ffmpeg_ocr", settings)
            self.assertIn("Apple Vision", settings["retired_ocr_notice"])
            self.assertEqual(path.read_bytes(), original)

    def test_installer_no_retired_patch_apply(self):
        entry = (ROOT / "scripts/install_vce_clean.command").read_text()
        self.assertNotIn("brew install tesseract", entry)
        self.assertNotIn("bash \"$project/scripts/install_vce_recognition_languages_patch.command\"", entry)
        self.assertIn('macos/installer.py" overlay', entry)
        manual = (ROOT / "scripts/install_vce_recognition_languages_patch.command").read_text()
        self.assertNotIn("--apply", manual)
        self.assertIn("exit 2", manual)

    def test_stock_overlay_not_reapplied_custom_preserved(self):
        tree = ast.parse((ROOT / "macos/installer.py").read_text())
        n = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name=="carry_overlay")
        env = {"os":os,"Path":Path,"BUNDLE":"patches/legacy.tar.gz","OVERLAY":".vce-language-overlay.tar.gz"}
        exec(compile(ast.Module(body=[n], type_ignores=[]), "<overlay seam>", "exec"), env)
        carry = env["carry_overlay"]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            os.environ.pop("VCE_LANGUAGE_BUNDLE", None)
            old, staged = Path(tmp)/"old",Path(tmp)/"staged"
            old.mkdir(); staged.mkdir()
            archive = staged / env["BUNDLE"];archive.parent.mkdir();archive.write_bytes(b"stock")
            overlay = old / env["OVERLAY"];overlay.write_bytes(b"stock")
            carry(old,staged)
            self.assertFalse((staged/env["OVERLAY"]).exists())
            self.assertEqual(overlay.read_bytes(),b"stock")
            overlay.write_bytes(b"custom")
            with self.assertRaisesRegex(ValueError,"отдельного переноса"):
                carry(old,staged)
            self.assertEqual(overlay.read_bytes(),b"custom")
            self.assertFalse((staged/env["OVERLAY"]).exists())

if __name__ == "__main__":
    unittest.main()
