import ast
import asyncio
import json
import os
from pathlib import Path
import time
from typing import Any, Dict, Optional
import unittest

SOURCE = Path(os.environ.get("VCE_TEST_ENGINE", Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"))

def bind():
    names = ("set_job_progress","get_video_job_progress")
    tree = ast.parse(SOURCE.read_text())
    methods = [n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in names]
    for n in methods:n.decorator_list.clear()
    b = dict(starting=(0,1,1),validated=(1,5,1),scenes_detected=(12,16,1),
             whisper_done=(42,46,1),release_models=(80,85,1),compile_output=(95,96,1),
             completed=(100,100,1),whisper=(17.6,42,100),scene_analysis=(46,79,100))
    g=dict(Optional=Optional,Any=Any,Dict=Dict,JOB_PROGRESS={},JOB_PROGRESS_PHASE_BOUNDS=b,
           JOB_PROGRESS_PHASE_BOUNDS_COLD=b, time=time,json=json,VCE_WORKER_INSTANCE={})
    exec(compile(ast.Module(body=methods,type_ignores=[]),str(SOURCE),"exec"),g)
    return g

class ProgressHonesty(unittest.TestCase):
    def test_unknown_does_not_become_clock_driven_percentage(self):
        g=bind()
        g["set_job_progress"]("job","whisper",None,indeterminate=True)
        g["JOB_PROGRESS"]["job"]["phase_started_at"]-=65
        out=asyncio.run(g["get_video_job_progress"]("job"))
        self.assertTrue(out["indeterminate"])
        self.assertEqual(out["progress_kind"],"indeterminate")
        self.assertEqual(out["percent"],17.6)
        self.assertNotIn("stage_percent",out)

    def test_growth_or_terminal_status_preserved(self):
        g=bind()
        g["set_job_progress"]("job","whisper",None,indeterminate=True)
        if 'def set_job_work(' in SOURCE.read_text():
            g["JOB_PROGRESS"]["job"]["work"]={"percent":40.0,"expected_at":time.monotonic()+60}
            out=asyncio.run(g["get_video_job_progress"]("job"))
            self.assertEqual(out["stage_percent"],40.0)
            self.assertFalse(out["indeterminate"])
            self.assertGreater(out["stage_remaining_seconds"],0)
        g["set_job_progress"]("job","completed",100,indeterminate=True,status="done")
        out=asyncio.run(g["get_video_job_progress"]("job"))
        self.assertEqual((out["indeterminate"],out["percent"],out["status"]),(False,100,"done"))
