"""Check ordinary packaged Python source completeness without building/importing VCE."""
import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
CORE = "vce_core"
ROOTS = {"source_frame_clock", "standalone_timeline", "video_timeline_error"}

def tree(path):
    return ast.parse(path.read_bytes(), filename=str(path))

def core_imports(syntax, *, in_core=False):
    for node in ast.walk(syntax):
        if isinstance(node, ast.Import):
            for name in node.names:
                if name.name.startswith(CORE + "."):
                    yield name.name.split(".")[1]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 1 and in_core:
                if module:
                    yield module.split(".")[0]
                else:
                    for name in node.names:
                        yield name.name.split(".")[0]
            elif node.level == 0 and module.startswith(CORE + "."):
                yield module.split(".")[1]
            elif node.level == 0 and module == CORE:
                for name in node.names:
                    yield name.name.split(".")[0]

class EmbeddedTimelinePayload(unittest.TestCase):
    def test_timeline_import_closure_is_packaged(self):
        syntax = tree(ROOT / "macos/build_embedded.py")
        assignments = [
            n for n in syntax.body if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "ENGINE_FILES" for t in n.targets)
        ]
        self.assertEqual(len(assignments), 1)
        files = ast.literal_eval(assignments[0].value)
        self.assertEqual(len(files), len(set(files)))
        self.assertIn(CORE + "/__init__.py", files)

        actual_roots = set(core_imports(tree(ROOT / "VideoContextEngine_v3.19.py")))
        self.assertTrue(ROOTS <= actual_roots)
        todo = list(sorted(ROOTS))
        required = set()
        while todo:
            name = todo.pop()
            if name in required:
                continue
            required.add(name)
            relative = f"{CORE}/{name}.py"
            path = ROOT / relative
            self.assertTrue(path.is_file(), f"missing tracked dependency {relative}")
            self.assertIn(relative, files, f"missing embedded engine dependency {relative}")
            todo.extend(core_imports(tree(path), in_core=True))
        self.assertTrue({"observed_audio", "presentation_pcm"} <= required)

if __name__ == "__main__":
    unittest.main()
