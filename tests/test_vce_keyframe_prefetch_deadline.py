import ast,asyncio,os,queue,tempfile,threading,time,unittest
from pathlib import Path

SOURCE=Path(os.environ.get("VCE_TEST_ENGINE",Path(__file__).resolve().parents[1]/"VideoContextEngine_v3.19.py"))
class HTTPException(Exception):
    def __init__(self,status_code,detail):self.status_code,self.detail=status_code,detail
def methods():
    wanted={"_vce_prefetch_available","_vce_wait_for_prefetch","_vce_defer_prefetch_cleanup"}
    nodes=[n for n in ast.parse(SOURCE.read_text()).body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in wanted]
    g=dict(time=time,asyncio=asyncio,Path=Path,HTTPException=HTTPException,_VCE_QUARANTINED_PREFETCH=None)
    exec(compile(ast.Module(body=nodes,type_ignores=[]),str(SOURCE),"exec"),g)
    return g

class FramePrefetchTest(unittest.IsolatedAsyncioTestCase):
    async def test_existing_frame_not_delayed(self):
        q=queue.Queue();q.put((2,["frame"],None))
        actual=await methods()["_vce_wait_for_prefetch"](q,threading.Event(),threading.Event(),timeout=.05)
        self.assertEqual(actual,(2,["frame"],None))
    async def test_timeout_and_cancel_are_distinct(self):
        f=methods()["_vce_wait_for_prefetch"]
        for cancel, code in ((False,504),(True,409)):
            stop=threading.Event();c=threading.Event()
            if cancel:c.set()
            with self.assertRaises(HTTPException) as e:await f(queue.Queue(),c,stop,timeout=.02)
            self.assertEqual(e.exception.status_code,code)
            self.assertTrue(stop.is_set())
    async def test_stalled_decoder_keeps_source_and_prevents_new_speculation(self):
        g=methods(); release=threading.Event()
        with tempfile.TemporaryDirectory() as d:
            source=Path(d)/"temporary.mp4"; source.write_bytes(b"fixture")
            worker=threading.Thread(target=release.wait,daemon=True);worker.start()
            try:
                g["_vce_defer_prefetch_cleanup"](worker,None,str(source))
                self.assertTrue(source.is_file())
                self.assertFalse(g["_vce_prefetch_available"]())
            finally:release.set()
            for _ in range(20):
                if not source.exists():break
                await asyncio.sleep(.01)
            self.assertFalse(source.exists())
            self.assertTrue(g["_vce_prefetch_available"]())
