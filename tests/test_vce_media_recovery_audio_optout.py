import ast
import os
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(os.environ.get("VCE_TEST_ENGINE", Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"))
TREE = ast.parse(SOURCE.read_text())


class HTTPException(Exception):
    def __init__(self, status_code, detail):
        self.status_code, self.detail = status_code, detail


def actual_prepare(calls, source, compat):
    def ensure(path):
        if path == str(source):
            raise ValueError("recoverable visual decoder failure")
        return path

    def audio(path, prior_error):
        calls.append(path)
        compat.write_bytes(b"synthetic")
        return str(compat), "audio-only"

    env = {
        "HTTPException": HTTPException, "ensure_opencv_compatible_video": ensure,
        "validate_video_file": lambda path: None,
        "_vce_is_recoverable_container_error": lambda exc: True,
        "_vce_validate_video_with_remux": lambda *args, **kwargs: (0, None, None),
        "_vce_build_audio_only_video": audio,
    }
    fn = next(n for n in TREE.body if isinstance(n, ast.FunctionDef)
              and n.name == "_vce_ensure_opencv_compatible_with_recovery")
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(SOURCE), "exec"), env)
    return env[fn.name]


class MediaRecoveryAudioOption(unittest.TestCase):
    def test_opt_out_fails_before_audio_extraction_and_keeps_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, compatible = [Path(tmp) / x for x in ("source.mp4", "synthetic.mp4")]
            source.write_bytes(b"original")
            calls = []
            fn = actual_prepare(calls, source, compatible)
            with self.assertRaises(HTTPException) as raised:
                fn(str(source), allow_audio_only_fallback=False)
            self.assertEqual(raised.exception.status_code, 400)
            self.assertIn("отключено", raised.exception.detail)
            self.assertEqual(calls, [])
            self.assertEqual(source.read_bytes(), b"original")
            self.assertFalse(compatible.exists())

    def test_allowed_fallback_behaves_as_before(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, compatible = [Path(tmp) / x for x in ("source.mp4", "synthetic.mp4")]
            source.write_bytes(b"original")
            calls = []
            fn = actual_prepare(calls, source, compatible)
            self.assertEqual(fn(str(source)), (str(compatible), True, "audio-only"))
            self.assertEqual(calls, [str(source)])
            self.assertEqual(source.read_bytes(), b"original")

    def test_request_passes_policy_and_fallback_does_not_override_it(self):
        call = [n for n in ast.walk(TREE) if isinstance(n, ast.Call) and n.args
                and isinstance(n.args[0], ast.Name) and n.args[0].id == "_vce_ensure_opencv_compatible_with_recovery"]
        self.assertEqual(len(call), 1)
        arg = next((k.value for k in call[0].keywords if k.arg == "allow_audio_only_fallback"), None)
        self.assertIsNotNone(arg)
        self.assertEqual(ast.unparse(arg), "not skip_audio")
        branches = [n for n in ast.walk(TREE) if isinstance(n, ast.If)
                    and isinstance(n.test, ast.Name) and n.test.id == "_vce_audio_only_fallback"]
        self.assertEqual(len(branches), 1)
        self.assertFalse(any(isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id == "skip_audio"
                             for n in ast.walk(branches[0])))
