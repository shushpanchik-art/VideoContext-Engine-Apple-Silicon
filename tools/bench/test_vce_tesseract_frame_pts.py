"""Run real tiny FFmpeg extractions, with image-digest OCR stubs and no models."""
import ast
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
from typing import Dict, List
import re
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest


FFMPEG, FFPROBE = shutil.which("ffmpeg"), shutil.which("ffprobe")
ENGINE = Path(__file__).resolve().parents[2] / "VideoContextEngine_v3.19.py"


def engine_functions(run, backend="tesseract-cli"):
    import math
    names = {
        "detect_scenes", "_vce_tesseract_timeline", "_vce_parse_ffmpeg_ocr_metadata",
        "_vce_ffmpeg_ocr_frame_map", "_vce_ffmpeg_ocr_filter", "_vce_run_ffmpeg_ocr",
        "_vce_ffmpeg_ocr_scene_text", "_vce_ffmpeg_ocr_frame_times",
        "_vce_tesseract_scene_contains", "_vce_verified_ffmpeg_scene_records",
    }
    tree = ast.parse(ENGINE.read_text())
    tree.body = [node for node in tree.body if getattr(node, "name", None) in names]
    env = dict(
        os=os, Path=Path, re=re, tempfile=tempfile, concurrent=concurrent, Dict=Dict, List=List,
        np=SimpleNamespace(isfinite=math.isfinite), json=json,
        subprocess=SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired),
        _vce_which_binary=lambda name: {"ffmpeg": FFMPEG, "ffprobe": FFPROBE, "tesseract": "ocr-stub"}[name],
        _vce_bounded_timeout_seconds=lambda *_: 15,
        _vce_detect_ffmpeg_ocr_backend=lambda *_: (backend, "eng", ""),
        _VCE_TESSERACT_CLOCK_TOLERANCE=2e-6,
        compute_hsv_histogram=lambda frame: frame,
    )
    exec(compile(tree, str(ENGINE), "exec"), env)
    return env


class TesseractTimingContractTest(unittest.TestCase):
    def test_actual_public_timing_payload_keeps_withheld_frame_proof_and_warning(self):
        env = engine_functions(subprocess.run)
        clock_metadata = {
            "time": .9, "sampling_grid_seconds": 1.0, "source_pts": 4900,
            "source_time_base": "1/1000", "source_frame_index": 1, "text": "not exposed",
        }
        env.update(enable_ffmpeg_ocr=True, ffmpeg_ocr_available=True, ffmpeg_ocr_interval=1,
                   ffmpeg_ocr_workers=2, ffmpeg_ocr_records=[clock_metadata], ffmpeg_scene_records=[],
                   ffmpeg_ocr_infer_time=.4, ffmpeg_ocr_reason="unverified scene clock")
        analysis = next(node for node in ast.parse(ENGINE.read_text()).body
                        if isinstance(node, ast.AsyncFunctionDef) and node.name == "analyze_video")
        timing_payload = next(value for node in ast.walk(analysis) if isinstance(node, ast.Dict)
                              for key, value in zip(node.keys, node.values) if isinstance(key, ast.Constant)
                              and key.value == "ffmpeg_ocr" and isinstance(value, ast.Dict))
        payload = eval(compile(ast.Expression(timing_payload), str(ENGINE), "eval"), env)
        self.assertEqual(payload["sample_count"], 1)
        self.assertEqual(payload["scene_eligible_sample_count"], 0)
        self.assertEqual(payload["message"], "unverified scene clock")
        self.assertEqual(payload["frame_times"], [{
            "source_pts": 4900, "source_time_base": "1/1000", "source_frame_index": 1,
            "sampling_grid_seconds_from_container_start": 1.0,
            "actual_frame_seconds_from_video_start": .9,
        }])


    def test_native_ocr_route_has_no_new_probe_or_scene_gate(self):
        calls = []
        def run(args, **kwargs):
            calls.append(args)
            vf = args[args.index("-vf") + 1]
            path = Path(vf.split("metadata=mode=print:file=", 1)[1].strip("'"))
            path.write_text("frame:0 pts:0 pts_time:0.0\nlavfi.ocr.text=Native test\n")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        env = engine_functions(run, backend="ffmpeg-filter")
        env["_vce_which_binary"] = {"ffmpeg": "/fake/ffmpeg"}.get
        records, reason = env["_vce_run_ffmpeg_ocr"]("/synthetic-source.mkv", 1, 1)
        self.assertEqual(reason, "")
        self.assertEqual(calls[0][0], "/fake/ffmpeg")
        self.assertNotIn("-stats_mux_pre", calls[0])
        self.assertEqual(len(calls), 1)
        self.assertEqual(env["_vce_verified_ffmpeg_scene_records"](records, None, [], True), (records, ""))
        self.assertEqual(records, [{"time": 0.0, "text": "Native test", "confidence": None}])

    def test_missing_ffprobe_warns_and_does_not_run_unverified_ocr(self):
        def no_process(*args, **kwargs):
            self.fail("no subprocess should run without the FFprobe prerequisite")
        env = engine_functions(no_process)
        env["_vce_which_binary"] = {"ffmpeg": "/fake/ffmpeg", "ffprobe": None, "tesseract": "ocr-stub"}.get
        records, warning = env["_vce_run_ffmpeg_ocr"]("/synthetic-source.mkv", 1)
        self.assertEqual(records, [])
        self.assertIn("не удалось подтвердить шкалу исходных кадров", warning)
        self.assertIn("FFprobe не найден", warning)

    def test_scene_gate_allows_exact_ordinary_range_but_not_fast_or_clock_mismatch(self):
        env = engine_functions(subprocess.run)
        row = {"time": 1.4, "source_pts": 1400, "source_time_base": "1/1000", "source_frame_index": 7}
        clock = {"fps": 5.0, "aligned": True, "decoded_frames": 15, "max_drift": 0.0}
        scenes = [{"start": 0.0, "end": 1.4}, {"start": 1.4, "end": 2.4}]
        gate = env["_vce_verified_ffmpeg_scene_records"]
        self.assertEqual(gate([row], clock, scenes, False), ([row], ""))
        self.assertEqual(gate([row], clock, scenes, True)[0], [])
        self.assertEqual(gate([dict(row, time=.9)], clock, scenes, False)[0], [])
        self.assertEqual(gate([row], clock, [{"start": 0.0, "end": 1.4}], False)[0], [])


@unittest.skipUnless(FFMPEG and FFPROBE, "local FFmpeg and FFprobe required")
class TesseractFramePtsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        capabilities = subprocess.run([FFMPEG, "-h", "full"], capture_output=True, text=True, timeout=15)
        if "-stats_mux_pre" not in (capabilities.stdout + capabilities.stderr):
            raise unittest.SkipTest("installed FFmpeg does not expose packet-to-source mapping")
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        cls.root = Path(work.name)
        cls.media = {}
        for name, start, tail in (("vfr", 0, 2400), ("shifted", 4000, 2400),
                                  ("fractional", 4450, 2400), ("sparse", 0, 3400),
                                  ("identical", 0, 2400)):
            cls.media[name] = cls.root / f"{name}.mkv"
            source = "color=gray:" if name == "identical" else "testsrc2="
            cls.ffmpeg(
                "-f", "lavfi", "-i", f"{source}size=64x48:rate=10:duration=0.3",
                "-vf", f"settb=1/1000,setpts='{start}+if(eq(N,0),0,if(eq(N,1),900,{tail}))'",
                "-enc_time_base", "1/1000", "-fps_mode", "passthrough", "-c:v", "ffv1", cls.media[name],
            )
        cls.media["cfr"] = cls.root / "cfr.mkv"
        cls.ffmpeg("-f", "lavfi", "-i", "testsrc2=size=64x48:rate=5:duration=3", "-c:v", "ffv1", cls.media["cfr"])

    @staticmethod
    def ffmpeg(*args):
        return subprocess.run(
            [FFMPEG, "-nostdin", "-v", "error", *map(str, args)],
            capture_output=True, check=True, timeout=15,
        )

    def run_ocr(self, media, tamper=None):
        self.ocr_hashes = []

        def run(args, **kwargs):
            if args[0] == "ocr-stub":
                digest = hashlib.sha256(Path(args[1]).read_bytes()).hexdigest()
                self.ocr_hashes.append(digest)
                return subprocess.CompletedProcess(args, 0, stdout=digest, stderr="")
            result = subprocess.run(args, **kwargs)
            if tamper and args[0] == FFMPEG and "-q:v" in args:
                tamper(Path(args[-1]).parent)
            return result

        env = engine_functions(run)
        return env["_vce_run_ffmpeg_ocr"](str(self.media[media]), 1, 1), env

    def reference(self, media, legacy=False):
        with tempfile.TemporaryDirectory() as work:
            work = Path(work)
            scale = "scale=w='min(1600,iw)':h=-2"
            if legacy:
                input_flags, vf, output_flags = [], f"fps=1/1,{scale}", ["-fps_mode", "vfr", "-start_number", 0]
            else:
                input_flags, vf = ["-copyts"], scale
                output_flags = ["-fps_mode", "passthrough", "-enc_time_base", "1/1000",
                                "-avoid_negative_ts", "disabled", "-frame_pts", 1]
            self.ffmpeg(*input_flags, "-i", self.media[media], "-map", "0:v:0", "-vf", vf,
                        "-an", "-sn", "-dn", "-q:v", 3, *output_flags, work / "frame_%d.jpg")
            return {int(path.stem.split("_")[1]): hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in work.glob("frame_*.jpg")}

    def witness_public_clock(self, media, env, nominal_fps):
        probe = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=start_pts:frame=pts", "-of", "json", str(self.media[media])],
            capture_output=True, text=True, timeout=15, check=True,
        )
        payload = json.loads(probe.stdout)
        origin = int(payload["streams"][0]["start_pts"])
        timestamps = [(int(frame["pts"]) - origin) for frame in payload["frames"]]
        class Reader:
            index = -1
            def isOpened(self): return True
            def read(self):
                self.index += 1
                return self.index < len(timestamps), object()
            def get(self, key):
                return nominal_fps if key == 1 else timestamps[self.index]
            def release(self): pass

        env["cv2"] = SimpleNamespace(VideoCapture=lambda *_: Reader(), CAP_PROP_FPS=1,
                                     CAP_PROP_POS_MSEC=2, compareHist=lambda *_: 1,
                                     HISTCMP_CORREL=3)
        clock = {}
        scenes = env["detect_scenes"](str(self.media[media]), .1, .1, 3600, tesseract_scene_clock=clock)
        return clock, scenes

    def assert_mapping(self, media, expected_pts, expected_seconds):
        (records, warning), env = self.run_ocr(media)
        self.assertEqual(warning, "")
        self.assertEqual([row["time"] for row in records], expected_seconds)
        self.assertEqual([row.get("source_pts") for row in records], expected_pts)
        self.assertEqual([row.get("source_time_base") for row in records], ["1/1000"] * len(records))
        self.assertEqual([row.get("sampling_grid_seconds") for row in records], list(range(len(records))) if media != "sparse" else [0, 1, 3])
        # All emitted JPEGs match the old sampler; independently verify the bytes
        # given to OCR correspond to the exact physical input image at each PTS.
        legacy = self.reference(media, legacy=True)
        self.assertEqual(self.ocr_hashes, [legacy[key] for key in sorted(legacy)])
        originals = self.reference(media)
        for row in records:
            self.assertEqual(row["text"], originals[row["source_pts"]])
        return records, env

    def test_cfr_accepts_verified_clock_but_leaves_uncovered_last_frame_unassigned(self):
        records, env = self.assert_mapping("cfr", [400, 1400, 2400], [0.4, 1.4, 2.4])
        clock, scenes = self.witness_public_clock("cfr", env, 5.0)
        self.assertTrue(clock["aligned"])
        self.assertEqual(scenes, [{"start": 0.0, "end": 2.0}])
        allowed, warning = env["_vce_verified_ffmpeg_scene_records"](records, clock, scenes, False)
        self.assertEqual(allowed, records[:2])
        self.assertIn("1 кадр(ов) без", warning)

    def test_vfr_and_shifted_vfr_keep_precise_records_but_refuse_nominal_scenes(self):
        for name, pts in (("vfr", [0, 900, 2400]), ("shifted", [4000, 4900, 6400]),
                          ("fractional", [4450, 5350, 6850])):
            with self.subTest(name=name):
                records, env = self.assert_mapping(name, pts, [0.0, 0.9, 2.4])
                self.assertEqual([row["source_frame_index"] for row in records], [0, 1, 2])
                display = env["_vce_ffmpeg_ocr_frame_times"](records)
                self.assertEqual([row["source_pts"] for row in display], pts)
                self.assertEqual([row["actual_frame_seconds_from_video_start"] for row in display], [0.0, 0.9, 2.4])
                self.assertEqual([row["sampling_grid_seconds_from_container_start"] for row in display], [0, 1, 2])
                self.assertFalse(any("text" in row for row in display))
                clock, _ = self.witness_public_clock(name, env, 10.0)
                self.assertFalse(clock["aligned"])
                for fast in (False, True):
                    allowed, warning = env["_vce_verified_ffmpeg_scene_records"](
                        records, clock, [{"start": 0, "end": 3}], fast)
                    self.assertEqual(allowed, [])
                    self.assertIn("не привязан", warning)

    def test_cfr_half_open_shared_boundary_and_nominal_gap_without_guessing(self):
        records, env = self.assert_mapping("cfr", [400, 1400, 2400], [0.4, 1.4, 2.4])
        clock, _ = self.witness_public_clock("cfr", env, 5.0)
        gate = env["_vce_verified_ffmpeg_scene_records"]
        boundary = 1.4000000000000001
        scenes = [{"start": 0.0, "end": boundary}, {"start": boundary, "end": 2.4}]
        allowed, warning = gate(records, clock, scenes, False)
        self.assertEqual(allowed, records[:2])
        self.assertIn("1 кадр(ов) без", warning)
        scene_text = env["_vce_ffmpeg_ocr_scene_text"]
        self.assertEqual(scene_text(allowed, 0.0, boundary), records[0]["text"])
        self.assertEqual(scene_text(allowed, boundary, 2.4), records[1]["text"])
        allowed, warning = gate(records, clock, [{"start": 0.0, "end": 0.3}, scenes[1]], False)
        self.assertEqual(allowed, records[1:2])
        self.assertIn("2 кадр(ов) без", warning)
        self.assertEqual(gate(records, clock, scenes, True)[0], [])
        # A genuine FFmpeg PTS/ordinal contradiction must not pass even when
        # OpenCV independently witnessed its own ordinary CFR clock.
        shifted_record = dict(records[0], time=0.41)
        self.assertEqual(gate([shifted_record], clock, scenes, False)[0], [])

    def test_sparse_fps_repetition_and_distinct_identical_images(self):
        records, _ = self.assert_mapping("sparse", [0, 900, 3400], [0.0, 0.9, 3.4])
        self.assertGreater(len(self.ocr_hashes), len(records))
        self.assert_mapping("identical", [0, 900, 2400], [0.0, 0.9, 2.4])
        self.assertEqual(len(set(self.ocr_hashes)), 1)

    def test_mismatched_images_or_input_pts_fail_before_tesseract(self):
        def delete_image(work):
            next(work.glob("frame_*.jpg")).unlink()

        def invalidate_pts(work):
            path = work / "frame_map.txt"
            if path.exists():
                rows = [line.split() for line in path.read_text().splitlines()]
                rows[0][1] = "9223372036854775807"
                path.write_text("\n".join(" ".join(fields) for fields in rows) + "\n")

        for tamper in (delete_image, invalidate_pts):
            with self.subTest(tamper=tamper.__name__):
                (records, warning), _ = self.run_ocr("shifted", tamper=tamper)
                self.assertEqual(records, [])
                self.assertEqual(self.ocr_hashes, [])
                self.assertIn("не удалось подтвердить метки", warning)


if __name__ == "__main__":
    unittest.main()
