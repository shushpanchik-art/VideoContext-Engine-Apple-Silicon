import ast
import asyncio
import json
import os
from pathlib import Path
import tempfile
from typing import Dict, Any
import unittest

SOURCE = Path(os.environ.get("VCE_TEST_ENGINE", Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"))


class HTTPException(Exception):
    def __init__(self, status_code, detail):
        self.status_code, self.detail = status_code, detail


def route(tmp, config_path=None):
    tree = ast.parse(SOURCE.read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "save_ui_settings")
    fn.decorator_list.clear()
    ns = dict(Path=Path, Dict=Dict, Any=Any, json=json, HTTPException=HTTPException,
              __file__=str(tmp / "engine.py"),
              SETTINGS_FILE=config_path if config_path is not None else tmp / "videocontext_settings.json",
              VCE_RUNTIME_PROFILES={"baseline"},
              VCE_INFERENCE_BACKEND_MLX="mlx", VCE_INFERENCE_BACKEND_LLAMA_CPP="llama_cpp",
              VCE_RUNTIME_PROFILE_MLX_PARALLEL="mlx_parallel", DEFAULT_VLM_MODEL_GGUF="vlm.gguf",
              DEFAULT_MMPROJ_GGUF="mmproj.gguf", DEFAULT_TEXT_LLM_MODEL_GGUF="text.gguf",
              _vce_normalize_recognition_languages=lambda values: values, USER_SETTINGS={})
    helper = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_vce_without_retired_visual_settings")
    exec(compile(ast.Module(body=[helper, fn], type_ignores=[]), str(SOURCE), "exec"), ns)
    return ns[fn.name]


class UISettingsChoiceTypes(unittest.TestCase):
    def test_save_uses_application_settings_instead_of_legacy_path(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            legacy = tmp / "videocontext_settings.json"
            legacy.write_bytes(b'{"keep": "legacy"}\n')
            selected = tmp / "settings.json"
            selected.write_text('{"keep": "application"}')
            result = asyncio.run(route(tmp, selected)({"whisper_model": "large"}))
            self.assertTrue(result["ok"])
            self.assertEqual(json.loads(selected.read_text()), {"keep": "application", "whisper_model": "large"})
            self.assertEqual(legacy.read_bytes(), b'{"keep": "legacy"}\n')

    def test_unhashable_choice_rejected_without_config_write(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            config = tmp / "videocontext_settings.json"
            raw = b'{"keep": "unchanged"}\n'
            config.write_bytes(raw)
            save = route(tmp)
            for key in ("analysis_mode","domain_profile","runtime_profile","inference_backend",
                        "llama_cpp_vlm_model","llama_cpp_vlm_mmproj","llama_cpp_text_llm_model","vlm_model","whisper_model"):
                for value in ([], {}, True, 1, None):
                    with self.subTest(key=key,value=value):
                        with self.assertRaises(HTTPException) as ctx:
                            asyncio.run(save({key: value}))
                        self.assertEqual(ctx.exception.status_code, 422)
                        self.assertEqual(config.read_bytes(), raw)

    def test_retired_memory_settings_inert_and_removed_on_ordinary_save(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            config = tmp / "videocontext_settings.json"
            raw = b'{"ram_mode":"ram+","ramplus_retention_policy":"old","keep":42,"whisper_model":"small"}'
            config.write_bytes(raw)
            save = route(tmp)
            for value in ("ram+", "ram-", None, {}, 1):
                out = asyncio.run(save({"ram_mode": value, "ramplus_retention_policy": value}))
                self.assertTrue(out["ok"])
                self.assertEqual(out["settings"], {})
                self.assertEqual(config.read_bytes(), raw)
            out = asyncio.run(save({"ram_mode": "ram+", "whisper_model": "large"}))
            self.assertEqual(out["settings"], {"whisper_model": "large"})
            self.assertEqual(json.loads(config.read_text()), {"keep": 42, "whisper_model": "large"})

    def test_user_settings_read_ignores_legacy_memory_fields_without_write(self):
        tree = ast.parse(SOURCE.read_text())
        fn = next(n for n in tree.body if getattr(n, "name", "") == "load_user_settings")
        helper = next(n for n in tree.body if getattr(n, "name", "") == "_vce_without_retired_visual_settings")
        with tempfile.TemporaryDirectory() as t:
            file = Path(t) / "settings.json"
            raw = b'{"ram_mode":"ram+","ramplus_retention_policy":"old","keep":42}'
            file.write_bytes(raw)
            env = dict(SETTINGS_FILE=file, Dict=Dict, Any=Any, json=json)
            exec(compile(ast.Module(body=[helper, fn], type_ignores=[]), str(SOURCE), "exec"), env)
            self.assertEqual(env["load_user_settings"](), {"keep": 42})
            self.assertEqual(file.read_bytes(), raw)

    def test_valid_values_and_language_list_still_save(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            config = tmp / "videocontext_settings.json"
            config.write_text('{"keep": "untouched"}')
            payload = {"analysis_mode": "full", "whisper_model": "large"}
            # Recognition languages exist in the deployed variant, not this standalone route.
            tree = ast.parse(SOURCE.read_text())
            handler = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "save_ui_settings")
            if any(isinstance(n, ast.Constant) and n.value == "recognition_languages" for n in ast.walk(handler)):
                payload["recognition_languages"] = ["ru", "en"]
            result = asyncio.run(route(tmp)(payload))
            self.assertTrue(result["ok"])
            self.assertEqual(json.loads(config.read_text()), dict(keep="untouched", **payload))
