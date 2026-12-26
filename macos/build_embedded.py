"""Build a local macOS app from an independently pinned runtime and tracked sources."""
import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile

SOURCE = Path(__file__).resolve().parent.parent
TEMPLATE = "macos/VideoContext Engine.app/Contents"
ENGINE_FILES = (
    "VideoContextEngine_v3.19.py",
    "videocontext_web_ui.html",
    "vce_core/__init__.py",
    "vce_core/text_reconcile.py",
    "vce_core/settings_location.py",
    "vce_core/observed_audio.py",
    "vce_core/presentation_pcm.py",
    "vce_core/source_frame_clock.py",
    "vce_core/standalone_timeline.py",
    "vce_core/video_timeline_error.py",
    "vce_core/ocr_s.py",
    "vce_core/ocr_s_text.py",
    "vce_core/ocr_s_visual.py",
    "vce_core/ocr_s_model.json",
)
SETTINGS = "config/videocontext_settings.apple_silicon.example.json"
LAUNCHER = f"{TEMPLATE}/Resources/start_server.command"
PLIST = f"{TEMPLATE}/Info.plist"
SWIFT = "macos/EmbeddedStatusBar.swift"
NATIVE_OCR_S = "macos/OCRSFeatures.swift"
BOOTSTRAP = "macos/embedded_runtime.py"


def committed_sources():
    git = ("/usr/bin/git", "-C", str(SOURCE))
    revision = subprocess.check_output([*git, "rev-parse", "--verify", "HEAD^{commit}"]).decode().strip()
    sources = {}
    for name in (*ENGINE_FILES, SETTINGS, LAUNCHER, PLIST, SWIFT, NATIVE_OCR_S, BOOTSTRAP, "macos/build_embedded.py"):
        data = subprocess.check_output([*git, "show", f"{revision}:{name}"])
        if (SOURCE / name).read_bytes() != data:
            raise ValueError(f"Build input differs from {revision}: {name}")
        sources[name] = data
    return revision, sources


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_payload(resources, files):
    actual = {}
    for name in ("runtime", "media"):
        root = resources / name
        if root.is_symlink() or not root.is_dir():
            raise ValueError(name)
        for path in root.rglob("*"):
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise ValueError(path)
            if path.is_file():
                actual["Contents/Resources/" + path.relative_to(resources).as_posix()] = digest(path)
    allowed = {k: v for k, v in files.items()
               if k.startswith(("Contents/Resources/runtime/", "Contents/Resources/media/"))}
    if actual != allowed:
        raise ValueError("Runtime manifest mismatch")
    for name in ("runtime/bin/python3.11", "media/ffmpeg", "media/ffprobe"):
        if not (resources / name).stat().st_mode & 0o111:
            raise ValueError(name)


def run(*args):
    subprocess.run(args, check=True)


def build(runtime_app, receipt, sha256, destination, icon):
    raw = receipt.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError("Untrusted runtime receipt")
    revision, sources = committed_sources()
    files = json.loads(raw)["files"]
    verify = ("/usr/bin/codesign", "--verify", "--deep", "--strict")
    run(*verify, runtime_app)
    source = runtime_app / "Contents/Resources"
    check_payload(source, files)
    destination.mkdir(mode=0o700, parents=False, exist_ok=False)
    app = destination / "VideoContext Engine.app"
    contents = app / "Contents"
    resources = contents / "Resources"
    engine = resources / "Engine"
    engine.mkdir(parents=True)
    for name in ("runtime", "media"):
        run("/bin/cp", "-cR", source / name, resources / name)
    check_payload(resources, files)
    (engine / "vce_core").mkdir()
    for name in ENGINE_FILES:
        (engine / name).write_bytes(sources[name])
    main = engine / "VideoContextEngine_v3.19.py"
    # Fresh users get only public defaults. Existing settings take precedence.
    (engine / "videocontext_settings.json").write_bytes(sources[SETTINGS])
    shutil.copyfile(icon, resources / "VideoContextEngine.icns")
    (resources / "embedded_runtime.py").write_bytes(sources[BOOTSTRAP])
    launcher = resources / "start_server.command"
    launcher.write_bytes(sources[LAUNCHER])
    launcher.chmod(0o755)
    binary = contents / "MacOS/VideoContextStatusBar"
    binary.parent.mkdir()
    with tempfile.TemporaryDirectory(dir=destination) as build_dir:
        swift_source = Path(build_dir) / "EmbeddedStatusBar.swift"
        swift_source.write_bytes(sources[SWIFT])
        run("/usr/bin/xcrun", "swiftc", "-O", swift_source,
            "-framework", "AppKit", "-framework", "WebKit", "-o", binary)
        native = Path(build_dir) / "OCRSFeatures.swift"
        native.write_bytes(sources[NATIVE_OCR_S])
        helper = engine / "bin" / "ocr-s-features"
        helper.parent.mkdir()
        run("/usr/bin/xcrun", "swiftc", "-O", native, "-o", helper)
        run("/usr/bin/codesign", "--force", "--sign", "-", helper)
    info = plistlib.loads(sources[PLIST])
    info.update(VCEEngineSHA256=digest(main), VCESourceCommit=revision,
                VCERuntimeReceiptSHA256=sha256, CFBundleExecutable=binary.name)
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    run("/usr/bin/codesign", "--force", "--sign", "-", app)
    run(*verify, app)
    check_payload(resources, files)
    print(app)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("runtime_app", "receipt", "destination", "icon"):
        parser.add_argument("--" + field.replace("_", "-"), type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    build(**vars(parser.parse_args()))
