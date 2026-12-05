import ast,gc,os,sys,time,types,unittest
from pathlib import Path
from unittest.mock import patch
from typing import List

SOURCE=Path(os.environ.get("VCE_TEST_ENGINE",Path(__file__).resolve().parents[1]/"VideoContextEngine_v3.19.py"))

def fixture():
    tree=ast.parse(SOURCE.read_text())
    names={"VLMProvider","MLXEngine"}
    nodes=[n for n in tree.body if isinstance(n,ast.ClassDef) and n.name in names]
    g=dict(os=os,time=time,gc=gc,List=List,Image=types.SimpleNamespace(Image=object),
           setting=lambda key,default:default,_vce_configure_mlx_metal=lambda *a:None,
           _vce_prepare_mlx_vlm_runtime=lambda:None)
    exec(compile(ast.Module(body=nodes,type_ignores=[]),str(SOURCE),"exec"),g)
    return g["MLXEngine"]()

class AtomicMLXLoad(unittest.TestCase):
    def test_failed_new_config_never_looks_like_old_cache(self):
        engine=fixture(); calls=[]
        vlm=types.ModuleType("mlx_vlm"); util=types.ModuleType("mlx_vlm.utils")
        vlm.load=lambda path,**kw: (calls.append(path) or "model_"+path,"proc_"+path)
        vlm.generate=lambda **kw:None
        def config(path):
            if path=="B": raise ValueError("bad config")
            return "config_"+path
        util.load_config=config
        with patch.dict(sys.modules,{"mlx_vlm":vlm,"mlx_vlm.utils":util}):
            engine.load_model("A")
            with self.assertRaisesRegex(ValueError,"bad config"):engine.load_model("B")
            self.assertIsNone(engine.current_model_path)
            self.assertIsNone(engine.model)
            self.assertIsNone(engine._generate_fn)
            engine.load_model("A"); engine.load_model("A")
        self.assertEqual(calls,["A","B","A"])
        self.assertEqual((engine.current_model_path,engine.model,engine.config),("A","model_A","config_A"))
