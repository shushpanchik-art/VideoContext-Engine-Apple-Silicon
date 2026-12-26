from pathlib import Path
import json
import os
import shlex
import signal
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts" / "install_video_context_engine.command"
APP_INSTALLER = ROOT / "macos" / "install_video_context_mac.command"
START_SERVER = ROOT / "macos" / "VideoContext Engine.app" / "Contents" / "Resources" / "start_server.command"
STOP_PATCHER = ROOT / "patches" / "patch_vce_stop_and_mps.py"
APP_REPAIR = ROOT / "macos" / "repair_installed_native_app.command"
APP_SWIFT = ROOT / "macos" / "VideoContext Engine.app" / "Contents" / "Resources" / "VideoContextStatusBar.swift"
README = ROOT / "README.md"
INSTALL_DOC = ROOT / "docs" / "INSTALL_FROM_PUBLIC_REPO.md"


class FullDistributionInstallerTests(unittest.TestCase):
    def test_release_sources_use_one_checkout_or_local_bundle(self):
        bootstrap = INSTALLER.read_text()
        self.assertIn("VideoContext-Engine-Apple-Silicon.git", bootstrap)
        self.assertIn('checkout --detach "$revision"', bootstrap)
        for script in (INSTALLER, APP_INSTALLER, ROOT / "scripts/install_vce_clean.command",
                       ROOT / "scripts/install_vce_recognition_languages_patch.command"):
            self.assertNotIn("raw.githubusercontent.com", script.read_text())
            self.assertNotIn("repair_installed_native_app", script.read_text())

    def test_stop_patcher_resolves_project_root_from_patches_directory(self):
        source = STOP_PATCHER.read_text(encoding="utf-8")
        self.assertIn('PATCHER_DIR.parent if PATCHER_DIR.name == "patches" else PATCHER_DIR', source)
        self.assertIn('ENGINE = PROJECT / "VideoContextEngine_v3.19.py"', source)

    def test_native_launcher_exposes_homebrew_ffmpeg_to_gui_started_python(self):
        script = START_SERVER.read_text(encoding="utf-8")
        self.assertIn("VCE_HOMEBREW_GUI_PATH_V1", script)
        self.assertIn('/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/local/sbin:', script)
        self.assertIn('command -v ffmpeg', script)
        self.assertIn('command -v ffprobe', script)
        self.assertLess(script.index("VCE_HOMEBREW_GUI_PATH_V1"), script.index('exec "$PYTHON" "$ENGINE"'))
        self.assertIn("VCE_MANAGED_ENGINE_PROCESS_LIFECYCLE_V1", script)

    def test_native_app_cleans_stale_engine_processes_on_open_and_close(self):
        source = APP_SWIFT.read_text(encoding="utf-8")
        for required in (
            "VCE_MANAGED_ENGINE_PROCESS_LIFECYCLE_V1",
            'terminateProjectEngineProcesses(reason: "application launch")',
            'terminateProjectEngineProcesses(reason: "application termination")',
            "applicationShouldTerminateAfterLastWindowClosed",
            "matchingProjectEnginePIDs",
            "SIGTERM",
            "SIGKILL",
            "VideoContextEngine_v3.19.py",
            "project_path",
        ):
            self.assertIn(required, source)
        self.assertIn("Закрыть приложение и остановить сервер", source)
        self.assertNotIn("сервер продолжит работать", source)

    def test_native_app_repair_refreshes_swift_and_exec_launcher(self):
        script = APP_REPAIR.read_text(encoding="utf-8")
        for required in (
            "VideoContextStatusBar.swift",
            "start_server.command",
            "START_SERVER_URL",
            'exec "$PYTHON" "$ENGINE"',
            "previous.app",
            "swiftc",
            "codesign",
        ):
            self.assertIn(required, script)
        self.assertIn("VCE_MANAGED_ENGINE_PROCESS_LIFECYCLE_V1", script)

    def test_native_launcher_uses_saved_project_path(self):
        script = START_SERVER.read_text(encoding="utf-8")
        self.assertIn("Application Support/VideoContext Engine/project_path", script)
        self.assertIn("VCE_PROJECT_DIR", script)
        self.assertIn("VideoContext-Engine", script)

    def test_native_repair_only_replaces_and_opens_a_verified_copy(self):
        for scenario in ("invalid_signature", "success", "replace_failed", "open_failed", "swap_interrupted",
                         "unrelated_alias", "alias_changed"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as scratch:
                root = Path(scratch)
                app = root / "VideoContext Engine.app"
                resources = app / "Contents/Resources"
                resources.mkdir(parents=True)
                binary = app / "Contents/MacOS/VideoContextStatusBar"
                binary.parent.mkdir()
                binary.write_text("old binary")
                (app / "Contents/Info.plist").write_text("old plist")
                (resources / "start_server.command").write_text("old launcher")
                alias = root / "Desktop/VideoContext Engine"
                alias.parent.mkdir()
                alias.write_text(str(root / "Unrelated.app" if scenario == "unrelated_alias" else app))
                original_alias = alias.read_text()
                shim_dir = root / "bin"
                shim_dir.mkdir()

                def shim(name, commands):
                    file = shim_dir / name
                    file.write_text("#!/bin/bash\nset -eu\n" + commands + "\n")
                    file.chmod(0o755)

                shim("sudo", 'exec "$@"')
                shim("quiet", "exit 0")
                shim("absent", "exit 1")
                shim("osascript", 'cat "${@: -1}"')
                shim("stat", 'cksum < "${@: -1}"')
                shim("ditto", 'cp -R "$1" "$2"')
                shim("curl", '''while [[ "$1" != "-o" ]]; do shift; done
case "$2" in
  *.swift) printf '// VCE_MANAGED_ENGINE_PROCESS_LIFECYCLE_V1\\n' > "$2" ;;
  *) printf 'exec "$PYTHON" "$ENGINE"\\n' > "$2" ;;
esac''')
                shim("xcrun", '''while [[ "$1" != "-o" ]]; do shift; done
printf 'new binary' > "$2"''')
                shim("codesign", '''for target; do :; done
if [[ "$1" == --verify ]]; then
  [[ "$target" == *"/.vce-repair."* ]] && [[ "$SIGN_VALID" == 1 ]]
else
  mkdir -p "$target/Contents/_CodeSignature"
  printf seal > "$target/Contents/_CodeSignature/CodeResources"
fi''')
                shim("open", '''[[ "$(cat "$1/Contents/MacOS/VideoContextStatusBar")" == "new binary" ]]
printf opened > "$OPEN_MARKER"
[[ "$SCENARIO" != open_failed ]]''')
                shim("mv", '''if [[ "$SCENARIO" == swap_interrupted && "$2" == */previous.app ]]; then
  /bin/mv "$@"
  kill -KILL "$PPID"
  exit 0
fi
if [[ "$SCENARIO" == alias_changed && "$2" == "$APP_FIXTURE" ]]; then
  printf 'changed during swap' > "$ALIAS_FIXTURE"
fi
if [[ "$SCENARIO" == replace_failed && "$1" == *"/.vce-repair."*/"VideoContext Engine.app" ]]; then
  exit 1
fi
exec /bin/mv "$@"''')
                source = APP_REPAIR.read_text(encoding="utf-8").replace(
                    '"/Applications/VideoContext Engine.app"', shlex.quote(str(app)))
                for command, replacement in {
                    "/usr/sbin/lsof": "absent", "/usr/bin/pgrep": "absent",
                    "/usr/bin/ditto": "ditto", "/usr/libexec/PlistBuddy": "quiet",
                    "/usr/bin/osascript": "osascript",
                    "/usr/bin/xattr": "quiet", "/usr/bin/codesign": "codesign",
                    "/bin/mv": "mv",
                    "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister":
                        "quiet",
                }.items():
                    source = source.replace(command, shlex.quote(str(shim_dir / replacement)))
                repair = root / "repair.command"
                repair.write_text(source)
                marker = root / "opened"
                env = {**os.environ, "PATH": str(shim_dir) + os.pathsep + os.environ["PATH"],
                       "HOME": str(root), "TMPDIR": str(root), "OPEN_MARKER": str(marker), "SCENARIO": scenario,
                       "SIGN_VALID": str(int(scenario != "invalid_signature")),
                       "APP_FIXTURE": str(app), "ALIAS_FIXTURE": str(alias)}
                result = subprocess.run(
                    ["bash", str(repair)], input="INSTALL\n", env=env,
                    capture_output=True, text=True, timeout=15,
                )
                if scenario == "swap_interrupted":
                    self.assertEqual(result.returncode, -signal.SIGKILL, result.stdout + result.stderr)
                    self.assertFalse(app.exists())
                    [previous] = root.glob(".vce-repair.*/previous.app")
                    rerun = subprocess.run(
                        ["bash", str(repair)], input="INSTALL\n", env=env,
                        capture_output=True, text=True, timeout=15,
                    )
                    self.assertNotEqual(rerun.returncode, 0)
                    self.assertIn(str(previous), rerun.stdout)
                    self.assertIn("Сначала восстанови исходный пакет", rerun.stdout)
                    self.assertFalse(app.exists())
                    self.assertFalse(marker.exists())
                    self.assertFalse(alias.is_symlink())
                    self.assertEqual(alias.read_text(), original_alias)
                    self.assertEqual((previous / "Contents/MacOS/VideoContextStatusBar").read_text(), "old binary")
                    self.assertEqual((previous / "Contents/Resources/start_server.command").read_text(), "old launcher")
                    continue
                if scenario in ("success", "open_failed", "unrelated_alias", "alias_changed"):
                    self.assertEqual(result.returncode, int(scenario == "open_failed"),
                                     result.stdout + result.stderr)
                    self.assertEqual(binary.read_text(), "new binary")
                    self.assertTrue(marker.exists())
                    [previous] = root.glob(".vce-repair.*/previous.app")
                    self.assertEqual((previous / "Contents/MacOS/VideoContextStatusBar").read_text(), "old binary")
                    if scenario in ("success", "open_failed"):
                        self.assertTrue(alias.is_symlink())
                        self.assertEqual(alias.readlink(), app)
                    else:
                        self.assertFalse(alias.is_symlink())
                        expected_alias = "changed during swap" if scenario == "alias_changed" else original_alias
                        self.assertEqual(alias.read_text(), expected_alias)
                    if scenario == "open_failed":
                        self.assertIn(str(previous), result.stdout)
                        self.assertNotIn("✅ Готово", result.stdout)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    message = ("Подпись копии не прошла проверку" if scenario == "invalid_signature"
                               else "Исходное приложение восстановлено")
                    self.assertIn(message, result.stdout)
                    self.assertEqual(binary.read_text(), "old binary")
                    self.assertEqual((resources / "start_server.command").read_text(), "old launcher")
                    self.assertFalse(marker.exists())
                    self.assertFalse(alias.is_symlink())
                    self.assertEqual(alias.read_text(), original_alias)

    def test_documentation_has_one_command_and_model_download_boundary(self):
        readme = README.read_text(encoding="utf-8")
        doc = INSTALL_DOC.read_text(encoding="utf-8")
        command = "scripts/install_video_context_engine.command"
        self.assertIn(command, readme)
        self.assertIn(command, doc)
        self.assertIn("модели", readme.lower())
        self.assertIn("не включены", readme.lower())
        self.assertIn("Скачать", readme)
        self.assertIn("Дополнительный OCR через Tesseract удалён", doc)

    def test_example_config_includes_recognition_languages(self):
        config = json.loads((ROOT / "config" / "videocontext_settings.apple_silicon.example.json").read_text(encoding="utf-8"))
        self.assertEqual(config["recognition_languages"], ["ru", "en"])
        self.assertEqual(config["vlm_resolution"], 1280)

    def test_apple_silicon_requirements_include_mlx_whisper(self):
        requirements = (ROOT / "requirements-apple-silicon.txt").read_text(encoding="utf-8")
        self.assertIn("mlx-whisper", requirements.splitlines())


if __name__ == "__main__":
    unittest.main(verbosity=2)
