"""Exercise the profile CLI with deterministic simulated POST completion."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import vce_full_profile_benchmark as bench


class ProfileErrors(unittest.TestCase):
    def simulate(self, outcome):
        posts = []
        payload = {"meta": {"scene_count": 1}, "segments": [{"text": "example"}]}

        class Worker:
            def __init__(self, *, target, args, name, daemon):
                self.state = args[-1]
                self.job = args[1]["job_id"]
                self.second = name == "vce-upload-second"

            def finish(self):
                self.state.update(done=True, http_status=200, body=json.dumps(payload).encode())

            def start(self):
                posts.append(self.job)
                if not self.second or outcome == "after":
                    self.finish()

            def join(self, timeout):
                if self.second:
                    if outcome == "complete":
                        self.finish()
                    if outcome == "lost":
                        self.state.update(done=True, transport_error="response lost")

        def broken_log(*args, **kwargs):
            raise OSError("telemetry unavailable")

        write_json = bench.json_write

        def write(path, value):
            if path.parent.name == "02_second":
                if (outcome == "before" and path.name == "run_metadata.json" or
                        outcome == "after" and path.name == "errors.json"):
                    broken_log()
            write_json(path, value)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            video, settings, out = root / "test.mp4", root / "settings.json", root / "out"
            video.write_bytes(b"fixture")
            settings.write_text("{}")
            (root / "stage_rows.json").write_text('[{"stage":"unrelated"}]')
            plan = [(key, key, {}) for key in ("base", "second", "third")]
            argv = ["profile", "--video", str(video), "--settings", str(settings), "--out-root", str(out),
                    "--project", str(root / "repo"), "--no-powermetrics"]
            with (
                contextlib.chdir(root), contextlib.redirect_stdout(io.StringIO()),
                patch.object(sys, "argv", argv),
                patch.object(bench.platform, "system", return_value="Darwin"),
                patch.object(bench.platform, "machine", return_value="arm64"),
                patch.object(bench, "maybe_start_app", return_value=True),
                patch.object(bench, "load_api_schema", return_value=({"runtime_profile": {}, "job_id": {}}, "", {})),
                patch.object(bench, "http_json", return_value=(200, {}, "")),
                patch.object(bench, "get_memory_bytes", return_value=None),
                patch.object(bench, "ffprobe_duration", return_value=None),
                patch.object(bench, "build_base_fields", return_value=({"skip_audio": True, "skip_visual": True}, [])),
                patch.object(bench, "build_plan", return_value=plan),
                patch.object(bench, "get_listener_pids", return_value=[]),
                patch.object(bench, "process_snapshot", return_value=[]),
                patch.object(bench, "jsonl_append", broken_log),
                patch.object(bench, "json_write", write),
                patch.object(bench.threading, "Thread", Worker),
            ):
                self.assertEqual(bench.main(), 1)
            result, = out.iterdir()
            summary = json.loads((result / "summary.json").read_text())
            error = json.loads((result / "02_second_runner_error.json").read_text())
            self.assertIn("telemetry unavailable", error["error"])
            return posts, summary, error, (result / "stage_comparison.csv").read_text()

    def test_pending_and_lost_do_not_dispatch_another_profile(self):
        for case in ("pending", "lost"):
            with self.subTest(case=case):
                posts, summary, error, _ = self.simulate(case)
                self.assertEqual(len(posts), 2)
                self.assertEqual(summary["profiles_not_run"], 1)
                for row in (summary["results"][1], error):
                    self.assertEqual(row["request_outcome"], "unknown")
                    self.assertEqual(row["job_id"], posts[1])
                    self.assertTrue(row["transport_error"])
                    if case == "lost":
                        self.assertEqual(row["transport_error"], "response lost")

    def test_missing_directory_must_not_import_cwd_rows(self):
        self.assertNotIn("unrelated", self.simulate("before")[3])

    def test_other_local_errors_preserve_sequence(self):
        for case, count in (("before", 2), ("complete", 3), ("after", 3)):
            with self.subTest(case=case):
                posts, summary, error, _ = self.simulate(case)
                self.assertEqual(len(posts), count)
                self.assertEqual(summary["profiles_not_run"], 0)
                self.assertEqual(summary["results"][-1]["status"], "completed")
                self.assertNotIn("request_outcome", error)


if __name__ == "__main__":
    unittest.main()
