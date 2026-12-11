"""Timestamp synthesis fixtures do not import model runtimes or start VCE."""
import ast
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]


def load_entries(cv, hist, runner=subprocess, input_path=None):
    import math
    source = input_path or ROOT / "VideoContextEngine_v3.19.py"
    wanted = {"detect_scenes", "_vce_verified_single_scene_end"}
    nodes = [n for n in ast.parse(source.read_text()).body if getattr(n, "name", "") in wanted]
    env = {
        "np": SimpleNamespace(isfinite=math.isfinite), "cv2": cv,
        "compute_hsv_histogram": hist, "subprocess": runner, "json": json,
        "List": list, "Dict": dict, "_vce_which_binary": shutil.which,
        "_VCE_TESSERACT_CLOCK_TOLERANCE": 2e-6,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "scene_pts", "exec"), env)
    return env


def fake_cv(pts, similarity=1.0):
    cap = Mock()
    cap.isOpened.return_value = True
    cap.read.side_effect = [(True, object()) for _ in pts] + [(False, None)]
    cap.get.side_effect = [10] + [v * 1000 for v in pts]
    return SimpleNamespace(VideoCapture=lambda _: cap, CAP_PROP_FPS=1,
                           CAP_PROP_POS_MSEC=2, HISTCMP_CORREL=0,
                           compareHist=lambda *_: similarity), cap


class SingleSceneTail(unittest.TestCase):
    def test_normal_scene_does_not_spawn_probe(self):
        cv, cap = fake_cv([i / 10 for i in range(20)])
        env = load_entries(cv, lambda x: x)
        check = env["_vce_verified_single_scene_end"] = Mock()
        self.assertEqual(env["detect_scenes"]("clip", .2, .5, 4), [{"start": 0.0, "end": 1.0}])
        check.assert_not_called()
        cap.release.assert_called_once()

    def test_long_gap_uses_verified_absolute_endpoint_when_no_cuts(self):
        cv, _ = fake_cv([0, .1, .2, .3, .4, 2.5, 2.6, 2.7, 2.8, 2.9])
        env = load_entries(cv, lambda x: x)
        verify = env["_vce_verified_single_scene_end"] = Mock(return_value=3.0)
        clock = {}
        self.assertEqual(env["detect_scenes"]("clip", .2, .5, 4, tesseract_scene_clock=clock),
                         [{"start": 0.0, "end": 3.0}])
        verify.assert_called_once_with("clip", 2.9, 10)
        self.assertFalse(clock["aligned"])

    def test_unverified_or_overlong_tail_never_invents_a_boundary(self):
        for end in (None, 4.1):
            with self.subTest(end=end):
                cv, _ = fake_cv([0, .1, .2, .3, .4, 2.5, 2.6, 2.7, 2.8, 2.9])
                env = load_entries(cv, lambda x: x)
                env["_vce_verified_single_scene_end"] = Mock(return_value=end)
                self.assertEqual(env["detect_scenes"]("clip", .2, .5, 4), [])

    def test_no_mixed_timebase_after_a_cut(self):
        cv, _ = fake_cv([i / 10 for i in range(21)], similarity=0)
        env = load_entries(cv, lambda x: x)
        check = env["_vce_verified_single_scene_end"] = Mock()
        env["detect_scenes"]("clip", .2, .5, 4)
        check.assert_not_called()

    def test_packet_validation_for_order_discard_and_missing_or_ambiguous_span(self):
        runner = SimpleNamespace(TimeoutExpired=subprocess.TimeoutExpired, run=Mock())
        env = load_entries(None, None, runner)
        env["_vce_which_binary"] = lambda _: "ffprobe"
        verify = env["_vce_verified_single_scene_end"]
        packet = lambda pts, span, flags="___": {"pts_time": str(pts), "duration_time": span, "flags": flags}
        reordered = [packet(2.9, ".1"), packet(2.7, "4"), packet(5, "10", "_D_")]
        for packets, end in [
            (reordered, 3.0),
            (reordered + [packet(2.9, ".15")], None),
            (reordered + [packet(3.2, ".1")], None),
            ([packet(2.7, "4"), packet(2.9, "N/A")], None),
        ]:
            with self.subTest(packets=packets):
                runner.run.return_value = SimpleNamespace(
                    returncode=0, stdout=json.dumps({"streams": [{"start_time": "0"}], "packets": packets}))
                self.assertEqual(verify("clip", 2.9, 10), end)
        self.assertEqual(runner.run.call_args.kwargs["timeout"], 2.0)
        runner.run.side_effect = subprocess.TimeoutExpired("ffprobe", 2.0)
        self.assertIsNone(verify("clip", 2.9, 10))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg suite unavailable")
    def test_real_stream_copy_fixture_excludes_longer_audio(self):
        try:
            import cv2
        except ImportError:
            self.skipTest("OpenCV unavailable")
        ffmpeg = shutil.which("ffmpeg")
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.mkv"
            copy = Path(directory) / "copy.mkv"
            prefix = [ffmpeg, "-nostdin", "-v", "error"]
            subprocess.run(
                prefix + ["-f", "lavfi", "-i", "testsrc2=size=64x64:rate=10:duration=1",
                          "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono:d=5",
                          "-vf", r"setpts=PTS+gte(N\,5)*2/TB", "-fps_mode", "passthrough",
                          "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p",
                          "-c:a", "pcm_s16le", str(source)], check=True, timeout=8)
            subprocess.run(prefix + ["-i", str(source), "-map", "0", "-c", "copy", str(copy)],
                           check=True, timeout=8)
            env = load_entries(cv2, lambda x: x)
            result = env["detect_scenes"](str(copy), .2, .5, 4)
            self.assertEqual(result, [{"start": 0.0, "end": 3.0}])


if __name__ == "__main__":
    unittest.main()
