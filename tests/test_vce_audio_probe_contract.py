"""Exercise the active audio probe without importing the models or starting a server."""
import ast
import json
import re
import unittest
from pathlib import Path
from types import SimpleNamespace

ENGINE = Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"
AUDIO = "  Stream #0:1: Audio: opus"
VIDEO = "  Stream #0:0: Video: h264"


class AudioProbeContract(unittest.TestCase):
    def test_probe_outcomes(self):
        function = next(
            node for node in ast.parse(ENGINE.read_text(encoding="utf-8")).body
            if isinstance(node, ast.FunctionDef) and node.name == "_vce_probe_audio_stream"
        )
        compiled = compile(ast.Module(body=[function], type_ignores=[]), str(ENGINE), "exec")
        scenarios = (
            ("audio", '{"streams":[{"codec_type":"audio","codec_name":"opus"}]}', None, True, 1),
            ("silent", '{"streams":[]}', None, False, 1),
            ("missing list", '{}', AUDIO, True, 2),
            ("empty reply", '', None, None, 1),
            ("wrong list type", '{"streams":"unknown"}', VIDEO, False, 2),
            ("non-audio stream", '{"streams":[{"codec_type":"video"}]}', None, None, 1),
            ("invalid JSON", '{', AUDIO, True, 2),
            ("null list", '{"streams":null}', AUDIO, True, 2),
        )
        for label, payload, fallback, expected, count in scenarios:
            with self.subTest(label=label):
                calls = []

                def run(argv, **kwargs):
                    calls.append(argv[0])
                    if argv[0] == "ffprobe":
                        return SimpleNamespace(returncode=0, stdout=payload, stderr="")
                    return SimpleNamespace(returncode=1, stdout="", stderr=fallback)

                ns = {
                    "json": json, "re": re, "subprocess": SimpleNamespace(run=run),
                    "_vce_which_binary": lambda name: name if name == "ffprobe" or fallback else None,
                    "_vce_bounded_timeout_seconds": lambda *args: 20,
                }
                exec(compiled, ns)
                actual, _ = ns["_vce_probe_audio_stream"]("fixture-placeholder")
                self.assertIs(actual, expected)
                self.assertEqual(len(calls), count)


if __name__ == "__main__":
    unittest.main()
