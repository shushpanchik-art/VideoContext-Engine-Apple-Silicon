import importlib.util
from pathlib import Path
import unittest

script = Path(__file__).resolve().parents[1] / "scripts/vce_observed_run.py"
spec = importlib.util.spec_from_file_location("observer_whisper_settings_fixture", script)
observer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(observer)


class ObservedWhisperSettingsTests(unittest.TestCase):
    def test_explicitly_disabled_experiment_stays_disabled(self):
        fields, origins = observer.resolve_form_fields(
            {"enable_mlx_whisper": False}, {"enable_mlx_whisper": {"default": True}}
        )
        self.assertIs(fields["enable_mlx_whisper"], False)
        self.assertEqual(origins["enable_mlx_whisper"], "active VCE settings from /api/v1/ui-settings")

    def test_disabled_api_default_is_not_overwritten(self):
        fields, origins = observer.resolve_form_fields({}, {"enable_mlx_whisper": {"default": False}})
        self.assertIs(fields["enable_mlx_whisper"], False)
        self.assertEqual(origins["enable_mlx_whisper"], "OpenAPI default")
