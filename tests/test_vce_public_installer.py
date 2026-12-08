from pathlib import Path
import json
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
            "start_server.command.old",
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

    def test_native_repair_checks_readable_signature_before_opening_app(self):
        script = APP_REPAIR.read_text(encoding="utf-8")
        signing = script.index('/usr/bin/codesign --force --deep --sign - "$APP_TARGET"')
        directory = script.index('chmod 755 "$APP_TARGET/Contents/_CodeSignature"')
        resources = script.index('chmod 644 "$APP_TARGET/Contents/_CodeSignature/CodeResources"')
        verification = script.index('/usr/bin/codesign --verify --deep --strict "$APP_TARGET" || fail')
        launch = script.index('open "$APP_TARGET"')
        self.assertLess(signing, directory)
        self.assertLess(directory, resources)
        self.assertLess(resources, verification)
        self.assertLess(verification, launch)

    def test_documentation_has_one_command_and_model_download_boundary(self):
        readme = README.read_text(encoding="utf-8")
        doc = INSTALL_DOC.read_text(encoding="utf-8")
        command = "scripts/install_video_context_engine.command"
        self.assertIn(command, readme)
        self.assertIn(command, doc)
        self.assertIn("модели", readme.lower())
        self.assertIn("не включены", readme.lower())
        self.assertIn("Скачать", readme)
        self.assertIn("Tesseract", doc)

    def test_example_config_includes_recognition_languages(self):
        config = json.loads((ROOT / "config" / "videocontext_settings.apple_silicon.example.json").read_text(encoding="utf-8"))
        self.assertEqual(config["recognition_languages"], ["ru", "en"])
        self.assertEqual(config["vlm_resolution"], 1280)

    def test_apple_silicon_requirements_include_mlx_whisper(self):
        requirements = (ROOT / "requirements-apple-silicon.txt").read_text(encoding="utf-8")
        self.assertIn("mlx-whisper", requirements.splitlines())


if __name__ == "__main__":
    unittest.main(verbosity=2)
