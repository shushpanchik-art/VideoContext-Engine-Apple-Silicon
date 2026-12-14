"""The analysis response and the registered JSON file must expose the same timing."""
import ast
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict


ENGINE = Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"


class TextLlmOutputTimingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse(ENGINE.read_text(encoding="utf-8"))
        endpoints = {node.name: node for node in tree.body if isinstance(
            node, (ast.AsyncFunctionDef, ast.FunctionDef)
        )}
        endpoint = endpoints["analyze_video"]
        # Run the real final assembly in its original order without media or model setup.
        block = next(
            node.body for node in ast.walk(endpoint) if isinstance(node, ast.Try)
            and any(isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name)
                    and stmt.targets[0].id == "json_payload" for stmt in node.body)
        )
        start = next(i for i, stmt in enumerate(block) if isinstance(stmt, ast.Assign)
                     and isinstance(stmt.targets[0], ast.Name) and stmt.targets[0].id == "timings")
        end = next(i for i in range(start, len(block)) if isinstance(block[i], ast.Expr)
                   and isinstance(block[i].value, ast.Call)
                   and any(isinstance(v, ast.Constant) and v.value == "completed"
                           for v in block[i].value.args))
        cls.assembly = compile(ast.Module(body=block[start:end], type_ignores=[]), str(ENGINE), "exec")
        loader = endpoints["download_registered_output"]
        loader.decorator_list = []
        cls.loader = compile(ast.Module(
            body=[loader, endpoints["_vce_public_runtime_summary"], endpoints["_vce_ffmpeg_ocr_frame_times"]],
            type_ignores=[]
        ), str(ENGINE), "exec")

    def run_assembly(self, directory, *, enabled=True, generate_json=True, failed=False):
        from types import SimpleNamespace
        state = dict.fromkeys(
            """audio_duration global_summary_text residency_policy target_vlm target_whisper
            vlm_resolution scene_threshold min_scene_duration max_scene_duration analysis_mode
            run_vlm keyframes_per_scene enable_audio_features word_timestamps generate_summary
            vlm_max_tokens_scene vlm_max_tokens_summary txt_output_name txt_download_id
            apple_ocr_first_failure_code ffmpeg_ocr_reason _vce_whisper_finished_at""".split()
        )
        state.update(dict.fromkeys(
            """whisper_load_time whisper_infer_time vlm_load_time vlm_infer_time
            apple_ocr_completed_frames apple_ocr_resumed_frames apple_ocr_failed_frames
            ocr_infer_time ffmpeg_ocr_infer_time""".split(), 0.0
        ))
        state.update(
            Any=Any, Dict=Dict, Path=Path, json=json,
            FileResponse=lambda path, *, filename: (Path(path).read_bytes(), filename),
            secrets=SimpleNamespace(token_urlsafe=lambda _: "fixture-output"),
            OUTPUT_FILE_REGISTRY={},
            VCE_BACKEND_DIAGNOSTICS="backend", VCE_MLX_RUNTIME_DIAGNOSTICS="mlx",
            VCE_RUNTIME_PROFILE_MLX_PARALLEL="parallel", VCE_INFERENCE_BACKEND_LLAMA_CPP="llama",
            _vce_request_diagnostics=lambda kind: {"text_llm": {"device": "fixture", "secret": "not-public"}} if enabled and kind == "backend" else {},
            _vce_detect_ffmpeg_ocr_backend=lambda *_: ("fixture-disabled",),
            enable_stage_timing=False, runtime_profile="fixture", process_duration=10.0,
            total_request_time=12.0, whisper_backend=None, whisper_device=None,
            whisper_acceleration=False, enable_apple_ocr=False, enable_ffmpeg_ocr=False,
            recognition_languages=["ru"], ffmpeg_ocr_available=False, ffmpeg_ocr_interval=0,
            ffmpeg_ocr_workers=0, ffmpeg_ocr_records=[], ffmpeg_scene_records=[], unassigned_asr=[],
            ram_mode="fixture", stage_warnings=[],
            source_name="fixture.mp4", video_duration=11.0, skip_audio=False, skip_visual=False,
            audio_track_available=False, audio_auto_skipped=False, audio_probe_message=None,
            generate_json=generate_json, inference_backend="llama", text_llm_result=None,
            text_llm_enabled=enabled, text_llm_model="fixture-model",
            text_llm_status=("failed" if failed else "completed") if enabled else "disabled",
            text_llm_infer_time=7.125 if enabled else 0.0,
            text_llm_max_tokens=96, TEXT_LLM_DEFAULT_MAX_TOKENS=128,
            text_llm_error="synthetic failure" if failed else None, final_segments=[],
            output_directory=Path(directory), sanitize_filename=Path,
        )
        exec(self.loader, state)
        exec(self.assembly, state)
        payload = state["json_payload"]
        if not generate_json:
            self.assertEqual(state["OUTPUT_FILE_REGISTRY"], {})
            return payload, None
        body, filename = asyncio.run(state["download_registered_output"](payload["json_download_id"]))
        self.assertEqual(filename, "fixture.mp4_context.json")
        return payload, json.loads(body)

    def test_real_registered_file_matches_response_when_model_completes_or_fails(self):
        for failed in (False, True):
            with self.subTest(failed=failed), tempfile.TemporaryDirectory() as directory:
                payload, downloaded = self.run_assembly(directory, failed=failed)
                timing = payload["meta"]["timings"]["text_llm"]
                self.assertEqual(timing["inference_time"], 7.125)
                self.assertEqual(timing["error"], "synthetic failure" if failed else None)
                self.assertEqual(timing["runtime"], {"device": "fixture"})
                self.assertEqual(downloaded["meta"]["timings"].get("text_llm"), timing)
                self.assertEqual(downloaded, payload)

    def test_model_disabled_keeps_null_backend_and_zero_duration(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, downloaded = self.run_assembly(directory, enabled=False)
        timing = payload["meta"]["timings"]["text_llm"]
        self.assertFalse(timing["enabled"])
        self.assertIsNone(timing["backend"])
        self.assertEqual(timing["inference_time"], 0.0)
        self.assertEqual(downloaded, payload)

    def test_no_artifact_path_leaves_timing_in_response_only(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, downloaded = self.run_assembly(directory, generate_json=False)
        self.assertIsNone(downloaded)
        self.assertIsNone(payload["json_download_id"])
        self.assertEqual(payload["meta"]["timings"]["text_llm"]["inference_time"], 7.125)


if __name__ == "__main__":
    unittest.main()
