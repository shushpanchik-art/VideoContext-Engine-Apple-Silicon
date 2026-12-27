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


class VideoTimelineError(ValueError):
    def __init__(self, reason, message, **measurements):
        super().__init__(message)
        self.reason = reason
        self.measurements = measurements


class Capture:
    """Synthetic decoder with explicit presentation timestamps, no seek."""
    def __init__(self, fps, pts, end=None):
        self.fps = fps
        self.pts = tuple(pts)
        self.end = end
        self.index = 0
        self.released = False
        self.scan_closed = False

    def isOpened(self):
        return True

    def get(self, prop):
        if prop == "fps":
            return self.fps
        if prop == "time":
            return self.pts[self.index - 1] * 1000.0
        raise AssertionError(f"unexpected decoder property: {prop}")

    def read(self):
        if self.index >= len(self.pts):
            return False, None
        self.index += 1
        return True, SimpleNamespace(shape=(2, 2))

    def release(self):
        self.released = True


def scene_detectors(capture):
    cv2 = SimpleNamespace(
        VideoCapture=lambda _: capture, CAP_PROP_FPS="fps",
        CAP_PROP_POS_MSEC="time", HISTCMP_CORREL=0, compareHist=lambda *_: 1.0,
    )
    snapshot = object()
    timeline = dict(offset=0.0, end=capture.end, origin=0.0,
                    source_snapshot=snapshot, single_video=True,
                    first_video_start_pts=0, time_base="1/1000")
    def scan(path, info, timeout):
        if path != "synthetic" or info["single_source_start_pts"] != 0:
            raise AssertionError("not the synthetic original source")
        return SimpleNamespace(index=SimpleNamespace(start=0, scale=.001),
                               first_tick=lambda: 0,
                               close=lambda: setattr(capture, "scan_closed", True))
    return definitions(
        "TimestampVideoReader",
        "detect_scenes",
        "_vce_detect_scenes_fast",
        cv2=cv2, Path=Path,
        np=SimpleNamespace(isfinite=math.isfinite),
        compute_hsv_histogram=lambda _: object(),
        _vce_video_timeline=lambda _: timeline,
        source_snapshot=lambda _: snapshot,
        SourceFrameScan=scan,
        _vce_bounded_timeout_seconds=lambda _name, default, *_: default,
        _VCE_FFPROBE_PTS_TOLERANCE_SECONDS=2e-6,
        VideoTimelineError=VideoTimelineError,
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
            VCE_VERIFY_INSTALL=True, VCE_EMBEDDED_LOCAL=True,
            _vce_cleanup_stale_temp_artifacts=unexpected, load_whisper_model=unexpected,
            setting=lambda *_: "ram+", gc=SimpleNamespace(collect=lambda: None),
            get_vlm_engine=lambda: SimpleNamespace(load_model=unexpected, unload_model=lambda: None),
            release_accelerator_memory=lambda _: None,
        )

        async def verify():
            async with ns["lifespan"](object()):
                self.assertNotIn("WHISPER_CACHE", ns)

        asyncio.run(verify())

    def test_ordinary_startup_never_preloads_legacy_ram_plus(self):
        events = []
        def unexpected(*_args, **_kwargs):
            self.fail("ordinary startup must not preload weights")
        ns = definitions(
            "lifespan", asynccontextmanager=asynccontextmanager, FastAPI=object,
            VCE_VERIFY_INSTALL=False, VCE_EMBEDDED_LOCAL=True, Path=Path,
            _vce_cleanup_stale_temp_artifacts=lambda **_: events.append("temp_cleanup"),
            load_whisper_model=unexpected, setting=lambda *_: "ram+",
            gc=SimpleNamespace(collect=lambda: events.append("gc")),
            get_vlm_engine=lambda: SimpleNamespace(load_model=unexpected,
                                                   unload_model=lambda: events.append("unload")),
            release_accelerator_memory=lambda _: events.append("release"),
        )
        async def verify():
            async with ns["lifespan"](object()):
                self.assertEqual(events, ["temp_cleanup"])
                self.assertNotIn("WHISPER_CACHE", ns)
        asyncio.run(verify())
        self.assertEqual(events, ["temp_cleanup", "unload", "release", "gc"])

    def test_both_detectors_close_adjacent_intervals_and_include_tail(self):
        expected = [
            {"start": 0.0, "end": 2.0},
            {"start": 2.0, "end": 4.0},
            {"start": 4.0, "end": 4.8},
        ]
        for name in ("detect_scenes", "_vce_detect_scenes_fast"):
            with self.subTest(detector=name):
                capture = Capture(25.0, (i / 25.0 for i in range(120)), end=4.8)
                result = scene_detectors(capture)[name]("synthetic", 0.15, 1.5, 2.0)
                self.assertEqual(result, expected)
                self.assertTrue(capture.released)

    def test_short_low_fps_and_invalid_fps_still_close_the_only_scene(self):
        for fps, pts, known_end, end in (
            (25.0, tuple(i / 25.0 for i in range(10)), None, 0.4),
            (0.5, (0.0,), None, 2.0),
            (float("nan"), (0.0,), 0.04, 0.04),
            (float("nan"), (0.0, 0.2), None, 0.4),
        ):
            for name in ("detect_scenes", "_vce_detect_scenes_fast"):
                with self.subTest(detector=name, fps=fps, pts=pts):
                    capture = Capture(fps, pts, end=known_end)
                    result = scene_detectors(capture)[name]("synthetic", 0.15, 1.5, 20)
                    self.assertEqual(len(result), 1)
                    self.assertEqual(result[0]["start"], 0.0)
                    self.assertAlmostEqual(result[0]["end"], end)
                    self.assertTrue(capture.released)
                    self.assertTrue(capture.scan_closed)

    def test_unknown_end_and_non_increasing_pts_not_fabricated(self):
        for fps, pts, reason in (
            (float("nan"), (0.0,), "packet_duration_unknown"),
            (25.0, (0.0, 0.04, 0.04), "non_monotonic_pts"),
            (25.0, (0.0, 0.08, 0.04), "non_monotonic_pts"),
        ):
            for name in ("detect_scenes", "_vce_detect_scenes_fast"):
                with self.subTest(detector=name, fps=fps, pts=pts):
                    capture = Capture(fps, pts)
                    with self.assertRaises(VideoTimelineError) as caught:
                        scene_detectors(capture)[name]("synthetic", 0.15, 1.5, 20)
                    self.assertEqual(caught.exception.reason, reason)
                    self.assertTrue(capture.released)
                    self.assertTrue(capture.scan_closed)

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
        self.assertEqual(ast.unparse(call.args[1]), "str(audio_wav)")
        # Bind the argument to the actual owned clocked-audio context,
        # not merely a variable with a matching name.
        assigns = [n for n in ast.walk(analyze) if isinstance(n, ast.Assign)]
        def values_for(target):
            return [ast.unparse(n.value) for n in assigns
                    if any(ast.unparse(t) == target for t in n.targets)]
        owner, = [v for v in values_for("audio_context") if v.startswith("clocked_audio(")]
        self.assertTrue(owner.startswith("clocked_audio(_vce_which_binary('ffmpeg'), original_input_path, presentation, ordinal=0,"))
        self.assertIn("asyncio.create_task(asyncio.to_thread(audio_context.__enter__))",
                      values_for("audio_prepare_task"))
        self.assertEqual(values_for("(audio_wav, observed_audio, audio_samples, audio_packet_end)"),
                         ["await asyncio.shield(audio_prepare_task)"])
        self.assertIn("audio_context", values_for("audio_holder"))
        accept, = [n for n in ast.walk(analyze) if isinstance(n, ast.Call)
                   and ast.unparse(n.func) == "accept_audio_segments"]
        self.assertEqual([ast.unparse(arg) for arg in accept.args[1:]],
                         ["observed_audio", "audio_samples", "audio_packet_end"])
        cleanup, = [n for n in ast.walk(analyze) if isinstance(n, ast.Call)
                    and ast.unparse(n.func) == "asyncio.to_thread" and n.args
                    and ast.unparse(n.args[0]) == "holder.__exit__"]
        self.assertEqual([ast.unparse(arg) for arg in cleanup.args[1:]], ["None"] * 3)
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
