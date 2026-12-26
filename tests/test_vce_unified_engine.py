"""CPU-only regression checks for the unified engine's media contracts."""

import ast
import asyncio
from contextlib import asynccontextmanager
import math
import re
import sys
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List


SOURCE = Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"
TREE = ast.parse(SOURCE.read_text())


def definitions(*names, **stubs):
    selected = [node for node in TREE.body if getattr(node, "name", None) in names]
    namespace = dict(Dict=Dict, List=List, Any=Any, re=re, **stubs)
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace


class Capture:
    def __init__(self, fps, count):
        self.fps = fps
        self.count = count
        self.index = 0
        self.released = False

    def isOpened(self):
        return True

    def get(self, prop):
        if prop == "count":
            return self.count
        if prop == "fps":
            return self.fps
        return self.index * 1000 / self.fps

    def set(self, _prop, milliseconds):
        self.index = round(milliseconds * self.fps / 1000)

    def read(self):
        if self.index >= self.count:
            return False, None
        self.index += 1
        return True, SimpleNamespace(shape=(2, 2))

    def release(self):
        self.released = True


def scene_detectors(capture):
    cv2 = SimpleNamespace(
        VideoCapture=lambda _: capture, CAP_PROP_FPS="fps", CAP_PROP_FRAME_COUNT="count",
        CAP_PROP_POS_MSEC="time", HISTCMP_CORREL=0, compareHist=lambda *_: 1.0,
    )
    return definitions(
        "detect_scenes",
        "_vce_detect_scenes_fast",
        cv2=cv2,
        np=SimpleNamespace(isfinite=math.isfinite),
        compute_hsv_histogram=lambda _: object(),
    )


class UnifiedEngineTests(unittest.TestCase):
    def test_embedded_install_verification_uses_fixed_loopback_port(self):
        names = {"VCE_EMBEDDED_LOCAL", "VCE_VERIFY_INSTALL", "PORT_SERVEUR"}
        module = ast.Module(body=[node for node in TREE.body if isinstance(node, ast.Assign)
                                 and any(isinstance(target, ast.Name) and target.id in names
                                         for target in node.targets)], type_ignores=[])
        entry = TREE.body[-1]
        start = ast.Module(body=[entry.body[-1]], type_ignores=[])
        for embedded, verify, address in (
            ("1", "1", ("127.0.0.1", 48973)),
            ("1", "0", ("127.0.0.1", 7555)),
            ("0", "1", ("0.0.0.0", 7555)),
        ):
            with self.subTest(embedded=embedded, verify=verify):
                calls = []
                ns = dict(os=SimpleNamespace(environ={"VCE_EMBEDDED_LOCAL": embedded, "VCE_VERIFY_INSTALL": verify}),
                          uvicorn=SimpleNamespace(run=lambda _app, host, port: calls.append((host, port))),
                          app=object())
                exec(compile(module, str(SOURCE), "exec"), ns)
                exec(compile(start, str(SOURCE), "exec"), ns)
                self.assertEqual(calls, [address])

    def test_install_verification_skips_background_cleanup_and_weights(self):
        def unexpected(*_args, **_kwargs):
            self.fail("install verification must not clean files or preload weights")

        ns = definitions(
            "lifespan", asynccontextmanager=asynccontextmanager, FastAPI=object,
            VCE_VERIFY_INSTALL=True, VCE_EMBEDDED_LOCAL=True, WHISPER_CACHE={},
            _vce_cleanup_stale_temp_artifacts=unexpected, load_whisper_model=unexpected,
            setting=lambda *_: "ram+", gc=SimpleNamespace(collect=lambda: None),
            get_vlm_engine=lambda: SimpleNamespace(load_model=unexpected, unload_model=lambda: None),
            release_accelerator_memory=lambda _: None,
        )

        async def verify():
            async with ns["lifespan"](object()):
                self.assertEqual(ns["WHISPER_CACHE"], {})

        asyncio.run(verify())

    def test_both_detectors_close_adjacent_intervals_and_include_tail(self):
        expected = [
            {"start": 0.0, "end": 2.0},
            {"start": 2.0, "end": 4.0},
            {"start": 4.0, "end": 4.8},
        ]
        for name in ("detect_scenes", "_vce_detect_scenes_fast"):
            with self.subTest(detector=name):
                capture = Capture(25.0, 120)
                result = scene_detectors(capture)[name]("synthetic", 0.15, 1.5, 2.0)
                self.assertEqual(result, expected)
                self.assertTrue(capture.released)

    def test_short_low_fps_and_invalid_fps_still_close_the_only_scene(self):
        for fps, count, end in ((25.0, 10, 0.4), (0.5, 1, 2.0), (float("nan"), 1, 0.04)):
            with self.subTest(fps=fps):
                capture = Capture(fps, count)
                result = scene_detectors(capture)["detect_scenes"]("synthetic", 0.15, 1.5, 20)
                self.assertEqual(result, [{"start": 0.0, "end": end}])
                self.assertTrue(capture.released)

    def test_apple_ocr_dedup_keeps_changed_sign_and_ratio_delimiter(self):
        plus, minus = "Температура: +5 °C", "Температура: -5 °C"
        ratio, range_ = "Шкала: 1:20", "Шкала: 1-20"
        rows = [(value, .99) for value in (plus, ratio, plus, minus, range_, minus)]
        fake = SimpleNamespace(ocrmac=SimpleNamespace(OCR=lambda *a, **kw: SimpleNamespace(recognize=lambda: rows)))
        namespace = definitions("apple_vision_ocr", Image=SimpleNamespace(Image=object),
                                _vce_effective_vision_locales=lambda _: ["ru-RU"],
                                setting=lambda _key, fallback: fallback)
        with patch.dict(sys.modules, {"ocrmac": fake}):
            text = namespace["apple_vision_ocr"](object())
        self.assertEqual(text, "\n".join((plus, ratio, minus, range_)))

    def test_asr_whole_file_retains_git_arguments(self):
        analyze = next(node for node in TREE.body if getattr(node, "name", None) == "analyze_video")
        calls = [
            call for call in ast.walk(analyze)
            if isinstance(call, ast.Call) and len(call.args) >= 2
            and ast.unparse(call.func) == "asyncio.to_thread"
            and ast.unparse(call.args[0]) == "w_model.transcribe"
        ]
        call, = calls
        self.assertEqual(ast.unparse(call.args[1]), "temp_path")
        self.assertEqual(
            {kw.arg: ast.unparse(kw.value) for kw in call.keywords},
            {
                "word_timestamps": "word_timestamps",
                "condition_on_previous_text": "False",
                "temperature": "0.0",
                "compression_ratio_threshold": "1.8",
            },
        )

    def test_vlm_normal_and_retry_leave_sampling_to_the_checkpoint(self):
        engine = next(node for node in TREE.body if getattr(node, "name", None) == "MLXEngine")
        describe = next(node for node in engine.body if getattr(node, "name", None) == "describe_scene")
        calls = [
            call for call in ast.walk(describe)
            if isinstance(call, ast.Call) and ast.unparse(call.func) == "self._generate_fn"
        ]
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertTrue({"temp", "temperature"}.isdisjoint(kw.arg for kw in call.keywords))


if __name__ == "__main__":
    unittest.main()
