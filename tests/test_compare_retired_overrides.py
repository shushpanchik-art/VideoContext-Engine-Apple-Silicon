"""Source fixtures for retired comparison profiles. No server or video."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('vce_compare_retired', ROOT/'scripts/vce_compare_runs.py')
compare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compare)


class RetiredSceneOverrides(unittest.TestCase):
    def test_active_profiles_are_rejected_before_network(self):
        for field in sorted(compare.RETIRED_SCENE_FIELDS):
            for value in (True, 'true', '1', 'on'):
                with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as tmp:
                    profile = Path(tmp)/'profiles.json'
                    profile.write_text(json.dumps({'profiles':[{'name':'old', 'settings':{field:value}}]}))
                    with patch.object(compare.urllib.request, 'urlopen', side_effect=AssertionError('network')):
                        with self.assertRaisesRegex(ValueError, field):
                            compare.load_profiles(profile)
                        with self.assertRaisesRegex(ValueError, field):
                            compare.effective_settings({}, {field:value})

    def test_inactive_and_base_values_are_not_sent(self):
        for field in sorted(compare.RETIRED_SCENE_FIELDS):
            for value in (False, 'false', '0', None):
                with self.subTest(field=field, value=value):
                    form = compare.effective_settings({field:True}, {field:value})
                    self.assertNotIn(field, form)
            self.assertNotIn(field, compare.effective_settings({field:True}, {}))

    def test_unknown_values_are_rejected(self):
        for field in compare.RETIRED_SCENE_FIELDS:
            with self.assertRaisesRegex(ValueError, field):
                compare.effective_settings({}, {field:'maybe'})
