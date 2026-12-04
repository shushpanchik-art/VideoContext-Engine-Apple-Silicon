import ast
from pathlib import Path
import unittest
from typing import Any, Dict

ENGINE = Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"
TREE = ast.parse(ENGINE.read_text())
ENV = {"Dict": Dict, "Any": Any}
NAMES = {"VCE_INFERENCE_BACKEND_MLX", "VCE_INFERENCE_BACKEND_LLAMA_CPP"}
NODES = [n for n in TREE.body if (isinstance(n, ast.Assign) and any(
    isinstance(t, ast.Name) and t.id in NAMES for t in n.targets)) or
    (isinstance(n, ast.FunctionDef) and n.name == "format_text_llm_report")]
exec(compile(ast.Module(NODES, type_ignores=[]), str(ENGINE), "exec"), ENV)
render = ENV["format_text_llm_report"]

class TextBackendLabelTest(unittest.TestCase):
    def test_llama_uses_configured_model_without_local_directory(self):
        txt = render({"executive_summary": "test"}, backend=ENV["VCE_INFERENCE_BACKEND_LLAMA_CPP"],
                     model="/private/models/local-test.gguf")
        self.assertIn("llama.cpp · local-test.gguf", txt)
        self.assertNotIn("MLX", txt)
        self.assertNotIn("/private/models", txt)

    def test_mlx_different_model_and_unknown_no_invented_label(self):
        txt = render({}, backend=ENV["VCE_INFERENCE_BACKEND_MLX"], model="user/custom-mlx-model")
        self.assertIn("MLX · custom-mlx-model", txt)
        self.assertNotIn("Qwen3.5-9B", txt)
        self.assertNotIn("MLX", render({"topics": ["x"]}))
        self.assertNotIn("llama.cpp", render({}, backend="unknown"))

    def test_export_caller_passes_actual_runtime_values(self):
        calls = [n for n in ast.walk(TREE) if isinstance(n, ast.Call) and
                 isinstance(n.func, ast.Name) and n.func.id == "format_text_llm_report"]
        self.assertEqual(len(calls), 1)
        self.assertEqual({k.arg: ast.unparse(k.value) for k in calls[0].keywords},
                         {"backend": "inference_backend", "model": "text_llm_model"})

if __name__ == "__main__":
    unittest.main()
