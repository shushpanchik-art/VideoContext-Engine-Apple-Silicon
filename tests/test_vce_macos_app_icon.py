from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts" / "install_vce_macos_icon.command"
DOC = ROOT / "docs" / "MACOS_APP_ICON.md"


class VceMacOSIconRecoveryTests(unittest.TestCase):
    def test_icon_installer_signs_and_verifies_a_separate_bundle(self):
        script = INSTALLER.read_text(encoding="utf-8")
        for required in (
            'ditto "$SOURCE_APP" "$CANDIDATE"',
            "iconutil -c icns",
            "CFBundleIconFile",
            "VideoContextEngine.icns",
            "codesign --verify --deep --strict",
            "RENAME_EXCL",
        ):
            self.assertIn(required, script)

    def test_existing_bundle_is_rejected_before_any_writes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = root / "Existing.app"
            plist = app / "Contents/Info.plist"
            plist.parent.mkdir(parents=True)
            plist.write_bytes(b"original plist")
            icon = root / "custom.png"
            icon.write_bytes(b"placeholder")
            result = subprocess.run(
                ["/bin/bash", str(INSTALLER), str(icon), str(app), str(app)],
                text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("новый путь .app", result.stderr)
            self.assertEqual(plist.read_bytes(), b"original plist")
            self.assertCountEqual(root.iterdir(), [app, icon])

    def test_documentation_describes_the_new_output_argument(self):
        doc = DOC.read_text(encoding="utf-8")
        self.assertIn("ICON.png NEW.app", doc)
        self.assertIn("1024×1024", doc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
