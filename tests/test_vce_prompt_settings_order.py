from pathlib import Path
import shutil
import subprocess
import unittest

BASE = Path(__file__).resolve().parents[1]

class NamePromptEditorOrder(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"),"requires Node to exercise JS")
    def test_pending_settings_responses_preserve_new_input(self):
        result = subprocess.run([shutil.which("node"),str(BASE/"tests/browser/prompt-settings-order.cjs")],
                                cwd=BASE, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn("4 checks pass",result.stdout)
