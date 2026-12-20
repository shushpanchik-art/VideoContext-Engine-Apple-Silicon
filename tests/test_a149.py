"""Separate the observer interval from HTTP, including slow response reads."""
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import vce_observed_run as direct
from tools.bench import vce_observed_llama_cpp_run as bench


class Timing(unittest.TestCase):
    def run_cli(self, runner, outcome):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            settings, video = root / "settings.json", root / "test.mp4"
            settings.write_text("{}")
            video.write_bytes(b"fixture")
            active = {"inference_backend": "mlx_metal"}
            data = {"meta": {"scene_count": 1, "params": active, "process_time": 0.75},
                    "segments": [{"scene_id": 1}]}
            argv = ["observe", "--settings", str(settings), "--video", str(video), "--out-root", tmp]
            if runner is bench:
                argv.extend(["--inference-backend", "mlx_metal"])
                for key, value in [("active_ui_settings", active), ("begin_backend_change", active),
                                   ("finish_backend_change", True)]:
                    stack.enter_context(patch.object(runner, key, return_value=value))
            clock = [0.0]

            def delay(dt):
                clock[0] += dt
                return []

            def stamp():
                return (datetime(2020, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=clock[0])).isoformat()

            class Stream(io.BytesIO):
                status = 200

                def read(self, *args):
                    delay(2)
                    return super().read(*args)

            def receive(request, **kwargs):
                delay(1)
                if outcome == "disconnect":
                    raise OSError("transport failure")
                if outcome == "http_error":
                    raise urllib.error.HTTPError(request.full_url, 503, "error", {}, Stream(b'{}'))
                return Stream(json.dumps(data).encode())

            stack.enter_context(patch("sys.argv", argv))
            stack.enter_context(patch.object(runner.platform, "system", return_value="Darwin"))
            stack.enter_context(patch.object(runner, "time", SimpleNamespace(monotonic=lambda: clock[0])))
            stack.enter_context(patch.object(runner, "now_iso", side_effect=stamp))
            stack.enter_context(patch.object(runner, "request_json", return_value=(200, {})))
            stack.enter_context(patch.object(runner, "get_form_schema", return_value=({}, "")))
            for fn, val in [("find_log", None), ("get_listener_pids", []), ("ffprobe_duration", 9),
                            ("memory_pressure_snapshot", "")]:
                stack.enter_context(patch.object(runner, fn, return_value=val))
            stack.enter_context(patch.object(runner, "process_snapshot", side_effect=lambda *_: delay(4)))
            stack.enter_context(patch.object(runner, "drain_server_log", side_effect=lambda *_: delay(5)))
            post = stack.enter_context(patch.object(runner.urllib.request, "urlopen", side_effect=receive))
            stack.enter_context(patch.object(runner.threading, "Thread", side_effect=lambda target, **kw:
                                             SimpleNamespace(start=target, join=lambda **args: None)))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = runner.main()
            post.assert_called_once()
            self.assertEqual(rc, 0 if outcome == "ok" else 3, out.getvalue())
            folder = next(root.glob("run_*"))
            summary = json.loads((folder / "response_summary.json").read_text())
            meta = json.loads((folder / "run_metadata.json").read_text())
            return summary, meta, out.getvalue()

    def test_http_and_observer_intervals(self):
        for runner in (direct, bench):
            with self.subTest(runner=runner.__name__):
                summary, meta, out = self.run_cli(runner, "ok")
                start, end = [datetime.fromisoformat(summary[k]) for k in ("request_start", "request_end")]
                self.assertEqual((end - start).total_seconds(), 3)
                self.assertEqual(summary["video_process_time"], .75)
                for result in (summary, meta):
                    self.assertEqual(result["client_wall_seconds"], 12)
                    self.assertEqual(result.get("http_wall_seconds"), 3)
                self.assertIn("HTTP-запроса клиента: 3.000", out)
                self.assertIn("наблюдателя: 12.000", out)

    def test_http_error_body_included(self):
        for runner in (direct, bench):
            with self.subTest(runner=runner.__name__):
                summary, meta, out = self.run_cli(runner, "http_error")
                self.assertEqual(summary["http_status"], 503)
                self.assertEqual(meta.get("http_wall_seconds"), 3)
                self.assertIn("HTTP-запроса клиента: 3.000", out)

    def test_no_completed_response_on_transport_failure(self):
        for runner in (direct, bench):
            with self.subTest(runner=runner.__name__):
                summary, meta, out = self.run_cli(runner, "disconnect")
                self.assertTrue(summary["transport_error"])
                self.assertEqual(meta["client_wall_seconds"], 10)
                self.assertNotIn("HTTP-запроса клиента:", out)
                self.assertIsNone(summary["http_wall_seconds"])


if __name__ == "__main__":
    unittest.main()
