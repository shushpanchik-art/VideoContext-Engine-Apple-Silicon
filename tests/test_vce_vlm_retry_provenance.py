import ast
import json
import os
from pathlib import Path
import unittest

SOURCE=Path(os.environ.get("VCE_TEST_ENGINE",Path(__file__).resolve().parents[1]/"VideoContextEngine_v3.19.py"))

class MiniImage:
    def __init__(self,size):self.size=size

def get_wrapper():
    tree=ast.parse(SOURCE.read_text())
    desired={"_vce_report_vlm_retry","_vce_describe_scene_with_memory_fallback"}
    methods=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in desired]
    env=dict(json=json,_vce_is_metal_memory_error=lambda e:True,_vce_exception_chain_text=str,
             _vce_is_metal_command_timeout=lambda e:False,_vce_clear_metal_memory_caches=lambda:None,
             _vce_resize_image_max_edge=lambda img,n:MiniImage((n,n//2)))
    exec(compile(ast.Module(body=methods,type_ignores=[]),str(SOURCE),"exec"),env)
    return env["_vce_describe_scene_with_memory_fallback"]

class VisualRetryEvidence(unittest.TestCase):
    def test_oom_recovery_reports_actual_reduced_frame(self):
        class Backend:
            def describe_scene(self,images,prompt,max_tokens):
                if images[0].size==(900,450):raise RuntimeError("fake OOM")
                return '{"description":"verified"}'
        receipt={}
        self.assertEqual(get_wrapper()(Backend(),[MiniImage((900,450))],"prompt",200,
                                      retry_metadata=receipt),'{"description":"verified"}')
        self.assertEqual(receipt,dict(reason="metal_oom_retry",requested_image_sizes=[[900,450]],
                                      effective_image_sizes=[[384,192]]))

    def test_normal_result_not_relabelled(self):
        class Backend:
            def describe_scene(self,*a,**k):return "ordinary"
        m={}
        self.assertEqual(get_wrapper()(Backend(),[MiniImage((900,450))],"prompt",200,retry_metadata=m),"ordinary")
        self.assertFalse(m)
