import ast
from pathlib import Path
import re
from typing import Any, Dict, List
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"
FUNCTIONS = {
    "_inside_scene", "_join_timed_text", "_union_duration", "_vce_asr_interval",
    "_vce_asr_alignment", "_vce_asr_whole_in_scene", "_vce_asr_overlaps_scene",
    "_vce_asr_unassigned_timing", "transcript_for_scene", "compute_audio_features_for_scene",
    "generate_text_report",
}


class PartialASRTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse(SOURCE.read_text())
        cls.scope = dict(Any=Any, Dict=Dict, List=List, re=re)
        selected = [node for node in tree.body if getattr(node, "name", None) in FUNCTIONS]
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE), "exec"), cls.scope)

    def test_partial_segment_owned_by_one_scene_keeps_full_text(self):
        scene = {"start": 0, "end": 3}
        segment = {"start": 0.5, "end": 2.5, "text": "один два",
                   "words": [{"word": "один", "start": 0.5, "end": 1}, {"word": "два"}]}
        self.assertEqual(self.scope["transcript_for_scene"](scene, [segment]), "один два")
        self.assertEqual(self.scope["_vce_asr_unassigned_timing"]([scene], [segment]), [])
        self.assertEqual(self.scope["compute_audio_features_for_scene"](scene, [segment])["timing_basis"], "segment_estimate")

    def test_cross_scene_text_is_preserved_without_invented_timing(self):
        scenes = [{"start": 0, "end": 2}, {"start": 2, "end": 5}]
        segment = {"start": 1, "end": 4, "text": "один два три", "words": [
            {"word": "один", "start": 1, "end": 1.5}, {"word": "два", "start": "bad"},
            {"word": "три", "start": 2.5, "end": 3},
        ]}
        transcripts = [self.scope["transcript_for_scene"](x, [segment]) for x in scenes]
        self.assertEqual(transcripts, ["один", "три"])
        diagnostics = self.scope["_vce_asr_unassigned_timing"](scenes, [segment])
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0]["untimed_text"], "два")
        self.assertEqual(diagnostics[0]["affected_scene_indices"], [0, 1])
        for scene in scenes:
            result = self.scope["compute_audio_features_for_scene"](scene, [segment])
            self.assertIsNone(result["silence_ratio"])
            self.assertIsNone(result["speaking_rate_wpm"])
        params = dict(resolution=640, threshold=.15, min_duration=1, max_duration=10, keyframes_per_scene=1, ram_mode="ram-")
        row = dict(scenes[0], scene_id=1, audio_features=self.scope["compute_audio_features_for_scene"](scenes[0],[segment]))
        self.assertIn("не определены", self.scope["generate_text_report"]("test", 5, [row], 1, params))

    def test_timed_and_empty_scenes_keep_existing_metrics(self):
        scene = {"start": 0, "end": 3}
        segment = {"start": 0.5, "end": 2, "text": "один два", "words": [
            {"word": "один", "start": .5, "end": 1}, {"word": "два", "start": 1.5, "end": 2},
        ]}
        self.assertEqual(self.scope["transcript_for_scene"](scene, [segment]), "один два")
        self.assertEqual(self.scope["compute_audio_features_for_scene"](scene, [segment])["speaking_rate_wpm"], 120)
        self.assertEqual(self.scope["compute_audio_features_for_scene"](scene, [])["silence_ratio"], 1)

    def test_unaligned_whole_segment_crossing_boundary_is_retained_once(self):
        scenes = [{"start": 0, "end": 2}, {"start": 2, "end": 4}]
        segment = {"start": 1, "end": 3, "text": "без меток"}
        self.assertEqual([self.scope["transcript_for_scene"](x, [segment]) for x in scenes], ["", ""])
        rows = self.scope["_vce_asr_unassigned_timing"](scenes, [segment])
        self.assertEqual([(x["untimed_text"], x["affected_scene_indices"]) for x in rows], [("без меток", [0, 1])])
