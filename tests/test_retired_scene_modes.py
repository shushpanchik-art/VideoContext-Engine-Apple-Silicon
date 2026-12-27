"""Model-free ordinary scene retirement contract; no app import or media execution."""
import ast
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "VideoContextEngine_v3.19.py"
RETIRED = {"enable_fast_scene_detection", "enable_adaptive_keyframes"}

class HTTPError(Exception):
    def __init__(self, code, detail):
        self.code = code
        super().__init__(detail)

class RetiredVisualModes(unittest.TestCase):
    def test_public_surface_and_ordinary_wiring(self):
        tree = ast.parse(ENGINE.read_text())
        defs = {n.name:n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))}
        for name in ("_vce_adaptive_keyframe_limit", "_vce_detect_scenes_fast"):
            self.assertNotIn(name, defs)
        caller = defs["analyze_video"]
        args = {n.arg for n in caller.args.args + caller.args.kwonlyargs}
        self.assertFalse(RETIRED & args)
        self.assertIn("keyframes_per_scene", args)
        self.assertIn("scene_threshold", args)
        self.assertFalse(RETIRED & {n.id for n in ast.walk(caller) if isinstance(n,ast.Name)})
        self.assertNotIn("histogram_max_side", ast.unparse(defs["detect_scenes"]))
        self.assertNotIn("max_frames_by_scene", ast.unparse(defs["_vce_start_bounded_keyframe_prefetch"]))
        self.assertTrue(any(isinstance(n,ast.Call) and any(isinstance(a,ast.Name) and a.id=="detect_scenes" for a in n.args)
                            for n in ast.walk(caller)))
        self.assertIn("compute_hsv_histogram(frame)", ast.unparse(defs["detect_scenes"]))
        ui = ENGINE.with_name("videocontext_web_ui.html").read_text()
        for key in RETIRED | {"cfg-fast-scene-detection", "cfg-adaptive-keyframes"}:
            self.assertNotIn(key, ui)
        self.assertIn("cfg-keyframes",ui)
        # Cross-removal: keep the ordinary sampler, not the deleted OCR-S selection path.
        caller_source = ast.unparse(caller)
        self.assertNotIn("ocr_s.select_video", caller_source)
        self.assertNotIn("unified.select(", caller_source)
        self.assertNotIn("selection_key", caller_source)
        self.assertNotIn("ocr-s", caller_source)
        self.assertIn("sample_keyframes_for_scene", caller_source)
        self.assertFalse(ENGINE.with_name("vce_core").joinpath("ocr_s.py").exists())

    def test_old_true_false_keys_inert_and_ordinary_save_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"settings.json"
            start={"enable_fast_scene_detection":True, "enable_adaptive_keyframes":True,
                    "ram_mode":"ram+", "ramplus_retention_policy":"old",
                    "scene_threshold":.172, "keyframes_per_scene":1, "unrelated":"keep"}
            raw=json.dumps(start); path.write_text(raw)
            names={'_vce_without_retired_visual_settings',"load_user_settings","save_ui_settings"}
            nodes=[n for n in ast.parse(ENGINE.read_text()).body if getattr(n,"name",None) in names]
            for node in nodes: node.decorator_list=[]
            env=dict(Any=Any,Dict=Dict,SETTINGS_FILE=path,json=json,HTTPException=HTTPError,
                     USER_SETTINGS={},VCE_INFERENCE_BACKEND_LLAMA_CPP="llama")
            exec(compile(ast.Module(nodes,[]),str(ENGINE),"exec"),env)
            self.assertEqual(env["load_user_settings"](),{"scene_threshold":.172,"keyframes_per_scene":1,"unrelated":"keep"})
            self.assertEqual(path.read_text(),raw)
            result=asyncio.run(env["save_ui_settings"]({"enable_fast_scene_detection":True,
                                       "enable_adaptive_keyframes":False,
                                       "ram_mode":"ram+", "ramplus_retention_policy":"old",
                                       "keyframes_per_scene":3}))
            self.assertTrue(result["ok"])
            self.assertEqual(json.loads(path.read_text()),{"scene_threshold":.172,"keyframes_per_scene":3,"unrelated":"keep"})
            self.assertEqual(env["USER_SETTINGS"],json.loads(path.read_text()))
            unchanged=path.read_bytes()
            with self.assertRaises(HTTPError) as caught:
                asyncio.run(env["save_ui_settings"]({"unrelated_unknown":True}))
            self.assertEqual(caught.exception.code,422)
            self.assertEqual(path.read_bytes(),unchanged)

if __name__=="__main__": unittest.main()
