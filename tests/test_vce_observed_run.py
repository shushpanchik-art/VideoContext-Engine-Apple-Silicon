import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.vce_observed_run import (
    encode_form_value,
    flatten_timing_metrics,
    get_form_schema,
    get_listener_pids,
    main,
    multipart_body,
    process_snapshot,
    resolve_form_fields,
    validate_prompt_limits,
)


class ObservedRunHelpersTests(unittest.TestCase):
    def test_http_200_is_not_enough_to_pass_the_run(self):
        good = {"meta": {"scene_count": 0}, "segments": []}
        for body, enabled, expected in (
            (b'{broken', False, 3),
            (b'', False, 3),
            (b'[]', False, 3),
            (b'{"meta": []}', False, 3),
            (json.dumps(good).encode(), False, 0),
            (json.dumps(good).encode(), True, 3),
            (json.dumps(dict(good, text_llm={"status": "failed", "error": "model error"})).encode(), True, 3),
            (json.dumps(dict(good, text_llm={"status": "success"})).encode(), True, 0),
        ):
            with self.subTest(body=body, enabled=enabled), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                settings, video = root / "settings.json", root / "test.mp4"
                settings.write_text("{}")
                video.write_bytes(b"fixture")
                argv = ["observed", "--settings", str(settings), "--video", str(video), "--out-root", str(root)]
                out = io.StringIO()
                response = io.BytesIO(body)
                response.status = 200
                with (
                    patch("sys.argv", argv),
                    patch("scripts.vce_observed_run.platform.system", return_value="Darwin"),
                    patch("scripts.vce_observed_run.request_json", side_effect=[(200, {}), (200, {})]),
                    patch("scripts.vce_observed_run.get_form_schema", return_value=({"text_llm_enabled": {"default": True}} if enabled else {}, "")),
                    patch("scripts.vce_observed_run.find_log", return_value=None),
                    patch("scripts.vce_observed_run.get_listener_pids", return_value=[]),
                    patch("scripts.vce_observed_run.ffprobe_duration", return_value=None),
                    patch("scripts.vce_observed_run.memory_pressure_snapshot", return_value=""),
                    patch("scripts.vce_observed_run.urllib.request.urlopen", return_value=response),
                    patch("scripts.vce_observed_run.threading.Thread", side_effect=lambda target, **_: SimpleNamespace(start=target, join=lambda **_: None)),
                    redirect_stdout(out),
                ):
                    rc = main()
                result = next(root.glob("run_*"))
                self.assertEqual((result / "response.json").read_bytes(), body)
                self.assertEqual(rc, expected, out.getvalue())
                self.assertEqual("PASS:" in out.getvalue(), expected == 0)
                outcome = json.loads((result / "response_summary.json").read_text())
                self.assertEqual(bool(outcome["result_error"]), expected != 0)

    @patch("scripts.vce_observed_run.subprocess.run")
    @patch("scripts.vce_observed_run.Path.exists", return_value=True)
    def test_process_metrics_follow_the_selected_local_port(self, _exists, run):
        def run_stub(command, **kwargs):
            if command[0] == "/usr/sbin/lsof":
                # The other listener is only a decoy. Never feed its PID to ps.
                run_stdout = "755\n" if "-tiTCP:7555" in command else "902\n902\n"
            else:
                self.assertEqual(command[:3], ["/bin/ps", "-p", "902"])
                run_stdout = "12.2 2048 00:09"
            return type("Result", (), {"stdout": run_stdout})()

        run.side_effect = run_stub
        pids = get_listener_pids("http://127.0.0.1:9020/test")
        self.assertEqual(run.call_args.args[0],
                         ["/usr/sbin/lsof", "-nP", "-tiTCP:9020", "-sTCP:LISTEN"])
        self.assertEqual(pids, [902])
        self.assertEqual(process_snapshot(pids),
                         [{"pid": 902, "cpu_percent": 12.2, "rss_kb": 2048,
                           "rss_mib": 2.0, "elapsed": "00:09"}])

    @patch("scripts.vce_observed_run.subprocess.run")
    @patch("scripts.vce_observed_run.Path.exists", return_value=True)
    def test_loopback_address_variants_and_http_default_ports(self, _exists, run):
        run.return_value.stdout = "101"
        for url, port in (
            ("http://127.0.0.1:7555", 7555),
            ("http://127.2.0.1:9080", 9080),
            ("http://localhost", 80),
            ("https://[::1]", 443),
            ("http://[::1]:8123", 8123),
        ):
            with self.subTest(url=url):
                self.assertEqual(get_listener_pids(url), [101])
                self.assertIn(f"-tiTCP:{port}", run.call_args.args[0])

    @patch("scripts.vce_observed_run.subprocess.run")
    @patch("scripts.vce_observed_run.Path.exists", return_value=True)
    def test_remote_or_invalid_endpoint_does_not_sample_local_processes(self, _exists, run):
        for url in ("https://example.invalid:7555", "http://192.0.2.25:7555",
                    "http://[2001:db8::1]:7555", "http://localhost.example.invalid:7555",
                    "http://localhost:not-a-port", "http://localhost:0",
                    "http://[::1", "file://localhost"):
            with self.subTest(url=url):
                self.assertEqual(process_snapshot(get_listener_pids(url)), [])
        run.assert_not_called()

    def test_form_value_encoding(self):
        self.assertEqual(encode_form_value(True), "true")
        self.assertEqual(encode_form_value(False), "false")
        self.assertEqual(encode_form_value(12), "12")
        self.assertEqual(encode_form_value(1.25), "1.25")
        self.assertEqual(encode_form_value({"a": 1}), '{"a":1}')
        self.assertEqual(encode_form_value(["ru", "en"]), '["ru","en"]')

    def test_flatten_only_numeric_timing_fields(self):
        data = {
            "total_process_time": 10.954,
            "scene_count": 3,
            "whisper": {"inference_time": 2.599, "model": "large"},
            "parallelism": {"whisper_vlm_overlap_seconds": 0.0},
        }
        flattened = dict(flatten_timing_metrics(data))
        self.assertEqual(flattened["total_process_time"], 10.954)
        self.assertEqual(flattened["whisper.inference_time"], 2.599)
        self.assertEqual(flattened["parallelism.whisper_vlm_overlap_seconds"], 0.0)
        self.assertNotIn("scene_count", flattened)

    def test_openapi_form_schema_and_request_overrides(self):
        spec = {
            "paths": {
                "/api/v1/analyze": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "multipart/form-data": {
                                    "schema": {"$ref": "#/components/schemas/Body"}
                                }
                            }
                        }
                    }
                },
                "/api/v1/progress/{job_id}": {"get": {}},
            },
            "components": {
                "schemas": {
                    "Body": {
                        "properties": {
                            "video_file": {"type": "string"},
                            "skip_audio": {"type": "boolean", "default": True},
                            "skip_visual": {"type": "boolean", "default": True},
                            "analysis_mode": {"type": "string", "default": "ocr_only"},
                            "generate_summary": {"type": "boolean", "default": False},
                            "generate_txt": {"type": "boolean", "default": True},
                            "generate_json": {"type": "boolean", "default": True},
                            "response_format": {"type": "string", "default": "text"},
                            "enable_stage_timing": {"type": "boolean", "default": False},
                            "enable_mlx_whisper": {"type": "boolean", "default": False},
                            "text_llm_enabled": {"type": "boolean", "default": False},
                            "visual_user_prompt": {"type": "string", "maxLength": 1000, "default": "short default"},
                            "summary_user_prompt": {"type": "string", "maxLength": 2000, "default": "short summary"},
                            "job_id": {"type": "string", "default": ""},
                        }
                    }
                }
            },
        }
        props, progress_path = get_form_schema(spec)
        self.assertIn("video_file", props)
        self.assertEqual(progress_path, "/api/v1/progress/{job_id}")
        long_prompts = {
            "visual_user_prompt": "v" * 1420,
            "summary_user_prompt": "s" * 2138,
        }
        fields, origins = resolve_form_fields(long_prompts, props)
        # Saved prompts exceed OpenAPI field limits, so the observed runner must omit
        # them and let the running VCE use its persisted values rather than truncate.
        self.assertNotIn("visual_user_prompt", fields)
        self.assertNotIn("summary_user_prompt", fields)
        self.assertIn("visual_user_prompt", origins)
        self.assertIn("omitted from multipart", origins["visual_user_prompt"])
        self.assertEqual(validate_prompt_limits(fields, props), [])
        self.assertEqual(fields["skip_audio"], False)
        self.assertEqual(fields["skip_visual"], False)
        self.assertEqual(fields["analysis_mode"], "full")
        self.assertEqual(fields["generate_summary"], True)
        self.assertEqual(fields["generate_txt"], False)
        self.assertEqual(fields["generate_json"], False)
        self.assertEqual(fields["response_format"], "json")
        self.assertEqual(fields["enable_stage_timing"], True)
        self.assertIs(fields["enable_mlx_whisper"], False)
        self.assertEqual(origins["enable_mlx_whisper"], "OpenAPI default")
        self.assertEqual(fields["text_llm_enabled"], True)
        self.assertIn("job_id", origins)

    def test_prompt_limits_are_checked_before_upload(self):
        fields = {"visual_user_prompt": "12345", "summary_user_prompt": "ok"}
        props = {
            "visual_user_prompt": {"maxLength": 4},
            "summary_user_prompt": {"maxLength": 10},
        }
        problems = validate_prompt_limits(fields, props)
        self.assertEqual(len(problems), 1)
        self.assertIn("visual_user_prompt", problems[0])

    def test_multipart_contains_fields_and_binary_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "sample.mp4"
            video.write_bytes(b"\x00MP4\xff")
            body = multipart_body({"skip_audio": False, "job_id": "obs_test"}, video, "boundary42", "obs_test")
            self.assertIn(b'name="skip_audio"\r\n\r\nfalse', body)
            self.assertIn(b'name="job_id"\r\n\r\nobs_test', body)
            self.assertIn(b"\x00MP4\xff", body)
            self.assertTrue(body.endswith(b"\r\n--boundary42--\r\n"))


if __name__ == "__main__":
    unittest.main()
