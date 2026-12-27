"""Test minimal table records and opt-in timing without starting Apple Vision."""
from contextlib import redirect_stderr
import copy
import io
import json
import os
import threading
import unittest

from vce_core.ocr_s import _read_json
from vce_core.ocr_s_text import combine


class NativeWireTests(unittest.TestCase):
    def test_table_cell_materialization_does_not_affect_any_features(self):
        rich = {
            "old": [{"text": "voltage 12.5", "confidence": 0.8}],
            "document": [{
                "text": "voltage 12.5",
                "table": [
                    [[{"text": "voltage", "row": [0, 1], "col": [0, 1]},
                      {"text": "12.5", "row": [0, 1], "col": [1, 2]}], []],
                    [[{"text": "notes", "row": [0, 1], "col": [0, 2]}]],
                ],
                "lists": [["first", "second"]],
                "barcodes": ["123"],
            }, {"text": "summary", "table": [], "lists": [], "barcodes": []}],
        }
        minimal = copy.deepcopy(rich)
        minimal["document"][0]["table"] = [[[{}, {}], []], [[{}]]]
        full = combine(rich)
        self.assertEqual(full, combine(minimal))
        minimal["document"][0]["table"][0][0].pop()
        self.assertNotEqual(full, combine(minimal))

    def test_reader_output_and_content_free_diagnostics(self):
        payload = {"old": [], "document": [{"text": "input-only"}], "visual": ""}
        for frame in (None, 7):
            with self.subTest(frame=frame):
                reader, writer = os.pipe()
                with os.fdopen(writer, "wb") as output:
                    output.write(json.dumps(payload).encode() + b"\n")
                with os.fdopen(reader, "rb") as stream, redirect_stderr(io.StringIO()) as stderr:
                    received = _read_json(stream, threading.Event(), timing_frame=frame)
                self.assertEqual(received, payload)
                if frame is None:
                    self.assertEqual(stderr.getvalue(), "")
                else:
                    self.assertNotIn("input-only", stderr.getvalue())
                    receipt = json.loads(stderr.getvalue())["ocr_s_reader_timing"]
                    self.assertEqual(receipt["frame"], frame)
                    self.assertEqual(set(receipt["stage_ns"]), {"pipe_read", "json_parse"})
                    self.assertTrue(all(value >= 0 for value in receipt["stage_ns"].values()))
