"""Model-free tests of the recovery path's owned temporary-file cleanup."""
import ast
from pathlib import Path
import tempfile
import unittest


class HTTPException(Exception):
    def __init__(self,status_code,detail): super().__init__(detail);self.detail=detail
def run(src,case):
    def create(p):p.write_bytes(b'fixture');return str(p)
    with tempfile.TemporaryDirectory() as p:
        d=Path(p)
        source,prepared,recovered,compatible,synthetic,foreign=[create(d/k) for k in ('source','prepared','remux','converted','audio','foreign')]
        calls={}
        def ensure(f):
            return {source:prepared,recovered:source if case=='source_alias' else compatible,synthetic:synthetic}[f]
        def validate(f):
            if f==synthetic or (f==compatible and case=='success'): return 1
            raise ValueError('recoverable mock')
        env={'HTTPException':HTTPException,'ensure_opencv_compatible_video':ensure,'validate_video_file':validate,'_vce_validate_video_with_remux':lambda *a,**k:(1,recovered,'remux'),'_vce_build_audio_only_video':lambda *a,**k:(synthetic,'fallback'),'_vce_is_recoverable_container_error':lambda e:True}
        fn=next(n for n in ast.parse(src).body if isinstance(n,ast.FunctionDef) and n.name=='_vce_ensure_opencv_compatible_with_recovery')
        exec(compile(ast.Module(body=[fn],type_ignores=[]),'fixture','exec'),env)
        result=env[fn.name](source)
        return result[0]==(compatible if case=='success' else synthetic) and Path(source).is_file() and Path(foreign).is_file() and not Path(recovered).exists() and not Path(prepared).exists(),Path(compatible).exists()

class RecoveryConversionCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py").read_text()

    def test_rejected_conversion_is_removed_before_fallback(self):
        self.assertEqual(run(self.source, "rejected"), (True, False))

    def test_keeps_the_successful_conversion(self):
        self.assertEqual(run(self.source, "success"), (True, True))

    def test_protects_the_original_and_unrelated_files(self):
        self.assertEqual(run(self.source, "source_alias"), (True, True))
