"""Exercise exact model routing without importing the server or ML runtimes."""
import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict
import unittest
from unittest.mock import Mock


ENGINE = Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"
REPO = "fixture-org/compatible-whisper"
ALIAS = "custom_alias"


def router(env=None, existing=()):
    tree = ast.parse(ENGINE.read_text())
    names = {"_vce_mlx_whisper_model_id", "_VCEWhisperMLXCPU"}
    nodes = [node for node in tree.body if getattr(node, "name", None) in names]
    if len(nodes) != len(names) or {node.name for node in nodes} != names:
        raise RuntimeError("missing or duplicate engine declarations")
    ns = dict(Any=Any, Dict=Dict, print=Mock(),
              os=SimpleNamespace(environ=env or {}, path=SimpleNamespace(exists=lambda p: p in existing)))
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(ENGINE), "exec"), ns)
    return ns["_VCEWhisperMLXCPU"]


class CustomMLXWhisperRepo(unittest.TestCase):
    def test_custom_alias_uses_the_configured_repository(self):
        model = router({"VCE_MLX_WHISPER_REPO": f" {REPO} "})(ALIAS)
        self.assertEqual((model.model_name, model.model_path, model.device), (ALIAS, REPO, "cpu"))

    def test_preset_direct_and_local_paths_keep_existing_priority(self):
        adapter = router({"VCE_MLX_WHISPER_REPO": REPO}, existing={"local-snapshot"})
        for selected, expected in (
            ("large", "mlx-community/whisper-large-v3-mlx"),
            ("Large_V3_Turbo", "mlx-community/whisper-large-v3-turbo"),
            ("small", "mlx-community/whisper-small"),
            ("fixture-org/direct", "fixture-org/direct"),
            ("local-snapshot", "local-snapshot"),
        ):
            with self.subTest(selected=selected):
                self.assertEqual(adapter(selected).model_path, expected)

    def test_explicit_adapter_override_retains_priority_and_failure(self):
        env = {"VCE_MLX_WHISPER_REPO": REPO, "VIDEOCONTEXT_MLX_WHISPER_MODEL": "fixture-org/explicit"}
        self.assertEqual(router(env)(ALIAS).model_path, "fixture-org/explicit")
        env["VIDEOCONTEXT_MLX_WHISPER_MODEL"] = "invalid-explicit-alias"
        with self.assertRaisesRegex(ValueError, "invalid-explicit-alias"):
            router(env)(ALIAS)

    def test_missing_blank_qualified_and_invalid_fallbacks(self):
        for env in (None, {"VCE_MLX_WHISPER_REPO": " "}, {"VCE_MLX_WHISPER_REPO": "unresolved-alias"}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                router(env)(ALIAS)
        with self.assertRaisesRegex(ValueError, "cannot be empty"):
            router({"VCE_MLX_WHISPER_REPO": REPO})(" ")
        adapter = router({"VCE_MLX_WHISPER_REPO": REPO, "VIDEOCONTEXT_MLX_WHISPER_MODEL": " "})
        self.assertEqual(adapter(ALIAS).model_path, REPO)
