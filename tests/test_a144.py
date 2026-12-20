"""A144: exercise the benchmark entry points without a live VCE."""
import gc
import http.server
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import weakref

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import vce_unattended_benchmark as bench


class UploadTests(unittest.TestCase):
    def test_real_multipart(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                boundary = self.headers["Content-Type"].split("boundary=")[1]
                seen.append((boundary, self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp, http.server.HTTPServer(("127.0.0.1", 0), Handler) as srv:
            thread = threading.Thread(target=srv.serve_forever)
            thread.start()
            try:
                path = Path(tmp) / "тест🔥.MP4"
                payload = bytes(range(256)) * 100
                path.write_bytes(payload)
                url = "http://127.0.0.1:%d/upload" % srv.server_port
                for file in (path, None):
                    fields = {"name": "два"}
                    if file:
                        fields["video_file"] = "ignore"
                    self.assertEqual(bench.post_form(url, fields, file_path=file), {"ok": True})
                    b, body = seen.pop()
                    expected = f'--{b}\r\nContent-Disposition: form-data; name="name"\r\n\r\nдва\r\n'.encode()
                    if file:
                        expected += (f'--{b}\r\nContent-Disposition: form-data; name="video_file"; '
                                     'filename="benchmark_video.mp4"\r\nContent-Type: video/mp4\r\n\r\n').encode()
                        expected += payload + b"\r\n"
                    self.assertEqual(body, expected + f"--{b}--\r\n".encode())
            finally:
                srv.shutdown()
                thread.join()

    def test_request_consumes_file_in_parts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "clip.mp4"
            size = 3 * io.DEFAULT_BUFFER_SIZE + 1
            path.write_bytes(b"x" * size)

            def consume(request, timeout):
                self.assertFalse(isinstance(request.data, bytes), "upload already buffered")
                parts = [len(chunk) for chunk in request.data]
                self.assertEqual(sum(parts), int(request.get_header("Content-length")))
                self.assertLess(max(parts), size)
                return io.BytesIO(b"{}")

            with patch.object(bench.urllib.request, "urlopen", consume):
                bench.post_form("http://example.invalid/", {}, file_path=path)

    def test_interrupted_read_keeps_unknown_outcome(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "clip.mp4"
            path.write_bytes(b"sample")

            def consume(request, timeout):
                path.write_bytes(b"")
                if not isinstance(request.data, bytes):
                    list(request.data)
                return io.BytesIO(b"{}")

            with patch.object(bench.urllib.request, "urlopen", consume):
                _, run = bench.run_one("base", {}, {}, {}, path, root, 1, 1, "demo", "http://example.invalid")
            self.assertEqual(run["status"], "error")
            self.assertEqual(run.get("request_outcome"), "unknown")

    def test_next_post_does_not_retain_previous_json(self):
        class Response(dict):
            pass

        refs, retained = [], []

        def post(*args, **kwargs):
            gc.collect()
            retained.append(sum(ref() is not None for ref in refs))
            obj = Response(meta={"scene_count": 1}, segments=[{"start": 0, "end": 1, "text": "ok"}])
            refs.append(weakref.ref(obj))
            return obj

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, out, video = root / "repo", root / "out", root / "test.mp4"
            project.mkdir()
            (project / "VideoContextEngine_v3.19.py").touch()
            video.write_bytes(b"sample")
            plan = [("base", {}), ("second", {}), ("third", {})]
            with (
                patch.object(sys, "argv", ["bench", "--video", str(video), "--project", str(project),
                                           "--results-dir", str(out)]),
                patch.object(Path, "home", return_value=root),
                patch.object(bench, "http_json", return_value={"skip_audio": True, "skip_visual": True}),
                patch.object(bench, "openapi_fields", return_value={"skip_audio": {}, "skip_visual": {}}),
                patch.object(bench, "make_plan", return_value=(plan, None)),
                patch.object(bench, "post_form", post),
            ):
                self.assertEqual(bench.main(), 0)
            self.assertEqual(json.loads((out / "summary.json").read_text())["completed"], 3)
            for i, (name, _) in enumerate(plan, 1):
                obj = json.loads((out / f"{i:03d}_{name}.json").read_text())
                self.assertEqual(obj["api_response"]["segments"][0]["text"], "ok")
            self.assertEqual(retained, [0, 0, 0])


if __name__ == "__main__":
    unittest.main()
