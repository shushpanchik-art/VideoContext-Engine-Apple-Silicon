"""Mac installer entry points with private homes, a local Git remote and fake OS writes.

External commands with hard-coded macOS paths are rebound only in the temporary
fixture copy. PID ownership, HTTP, git, file replacement and rollback are real.
"""
import hashlib
import json
import io
import runpy
import os
from pathlib import Path
import plistlib
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
APP = "VideoContext Engine.app"
BIN = "Contents/MacOS/VideoContextStatusBar"
ENGINE = "VideoContextEngine_v3.19.py"
UI = "videocontext_web_ui.html"
BUNDLE = "patches/vce-recognition-languages-patcher.tar.gz"
REPO = "https://github.com/shushpanchik-art/VideoContext-Engine-Apple-Silicon.git"


def write(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class EmbeddedUpdateTests(unittest.TestCase):
    def test_legacy_activation_leaves_embedded_bundle_untouched(self):
        activate = runpy.run_path(str(ROOT / "macos/installer.py"))["activate_locked"]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = root / APP
            (app / "Contents/Resources/runtime").mkdir(parents=True)
            info = app / "Contents/Info.plist"
            info.write_bytes(plistlib.dumps({"CFBundleIdentifier": "local.videocontext.engine.launcher"}))
            before = info.read_bytes()
            with patch.dict(activate.__globals__, {"APP": app}):
                with patch("subprocess.run") as run:
                    with self.assertRaisesRegex(ValueError, "автономным пакетом"):
                        activate(root / "project", root / "staged", "update", root)
                    run.assert_not_called()
            self.assertEqual(info.read_bytes(), before)
            self.assertTrue((app / "Contents/Resources/runtime").is_dir())


class OverlayProvenanceTests(unittest.TestCase):
    OVERLAY = ".vce-language-overlay.tar.gz"
    STOP_RECIPE = "patches/patch_vce_stop_and_mps.py"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.old = self.root / "old"
        self.project = self.root / "staged"
        self.old.mkdir()
        self.project.mkdir()
        self.git("init", "-q")
        for name in (ENGINE, UI):
            (self.old / name).write_text("base")
        self.archive(self.old / BUNDLE, "-bundled")
        self.recipe(self.old / self.STOP_RECIPE, "-old-stop")
        self.git("add", ".")
        self.git("-c", "user.email=fixture@example.invalid", "-c", "user.name=Fixture",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        self.archive(self.old / self.OVERLAY, "-old-language")
        shutil.copyfile(self.old / self.OVERLAY, self.old / BUNDLE)
        self.carry = runpy.run_path(str(ROOT / "macos/installer.py"))["carry_overlay"]
        self.env = patch.dict(os.environ)
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("VCE_LANGUAGE_BUNDLE", None)

    def git(self, *args):
        subprocess.run(["git", "-C", self.old, *args], check=True, capture_output=True)

    @staticmethod
    def transformations(suffix):
        return (f"def patch_engine(text): return text + {suffix!r}\n"
                f"def patch_ui(text): return text + {suffix!r}\n")

    def archive(self, path, suffix):
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.transformations(suffix).encode()
        with tarfile.open(path, "w:gz") as tar:
            member = tarfile.TarInfo("patch_vce_recognition_languages.py")
            member.size = len(payload)
            tar.addfile(member, io.BytesIO(payload))

    def recipe(self, path, suffix):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.transformations(suffix))

    def old_generated_files(self, text):
        for name in (ENGINE, UI):
            (self.old / name).write_text(text)

    def assert_carry(self, source, rejected=False):
        tracked = (ENGINE, UI, BUNDLE, self.OVERLAY, self.STOP_RECIPE)
        before = {name: (self.old / name).read_bytes() for name in tracked}
        if rejected:
            with self.assertRaisesRegex(ValueError, "отличается от языкового патча"):
                self.carry(self.old, self.project)
        else:
            self.carry(self.old, self.project)
        self.assertEqual((self.project / self.OVERLAY).read_bytes(), source.read_bytes())
        self.assertEqual({name: (self.old / name).read_bytes() for name in tracked}, before)

    def test_carries_same_archive_without_rewriting_old_bytes(self):
        self.old_generated_files("base-old-language")
        self.recipe(self.project / self.STOP_RECIPE, "-old-stop")
        self.assert_carry(self.old / self.OVERLAY)

    def test_validates_with_old_archive_and_stages_the_explicit_new_archive(self):
        self.old_generated_files("base-old-language")
        self.recipe(self.project / self.STOP_RECIPE, "-old-stop")
        next_overlay = self.root / "new.tar.gz"
        self.archive(next_overlay, "-new-language")
        os.environ["VCE_LANGUAGE_BUNDLE"] = str(next_overlay)
        # Exercise old generated engine/UI independently of the tracked bundle difference.
        self.git("restore", "--", BUNDLE)
        self.assert_carry(next_overlay)
        # A previous installer may also have rewritten the tracked bundle with the old overlay.
        shutil.copyfile(self.old / self.OVERLAY, self.old / BUNDLE)
        self.assert_carry(next_overlay)

    def test_validates_against_the_historical_stop_recipe_not_the_candidate(self):
        self.old_generated_files("base-old-language-old-stop")
        self.recipe(self.project / self.STOP_RECIPE, "-new-stop")
        self.assert_carry(self.old / self.OVERLAY)

    def test_manual_edit_is_refused_without_rewriting_the_old_project(self):
        self.old_generated_files("base-old-language")
        (self.old / UI).write_text("base-old-language-manual")
        self.recipe(self.project / self.STOP_RECIPE, "-old-stop")
        self.assert_carry(self.old / self.OVERLAY, rejected=True)


@unittest.skipUnless(sys.platform == "darwin", "Mac filesystem and native lsof contract")
class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.src = self.root / "source"
        self.bin = self.root / "bin"
        self.apps = self.root / "Applications"
        self.app = self.apps / APP
        self.old = self.home / "VideoContext-Engine"
        self.pointer = self.home / "Library/Application Support/VideoContext Engine/project_path"
        self.trace = self.root / "events"
        self.settings = json.dumps({"recognition_languages": ["de"], "custom": 17}, indent=2) + "\n"
        self.env = {**os.environ, "HOME": str(self.home), "TMPDIR": str(self.root),
                    "GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"),
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "file",
                    "PATH": str(self.bin) + ":/usr/bin:/bin:/usr/sbin:/sbin",
                    "PYTHONDONTWRITEBYTECODE": "1"}
        for key in ("VCE_LANGUAGE_BUNDLE", "VCE_PROJECT_DIR", "VCE_PYTHON", "PYTHONPATH"):
            self.env.pop(key, None)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.env["TEST_PORT"] = str(self.port)
        self.git("init", "-q", "-b", "main", self.src)
        for name in (ENGINE, UI, BUNDLE, "requirements.txt", "requirements-apple-silicon.txt",
                     "patches/patch_vce_stop_and_mps.py", "config/videocontext_settings.apple_silicon.example.json",
                     "macos/install_video_context_mac.command", "scripts/install_vce_clean.command",
                     "scripts/install_video_context_engine.command", "scripts/install_vce_recognition_languages_patch.command",
                     "tests/test_vce_recognition_languages_patch.py", "macos/installer.py"):
            if name == "macos/installer.py" and not (ROOT / name).exists():
                continue  # The same test can be run against the pre-fix installer.
            (self.src / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, self.src / name)
        shutil.copytree(ROOT / "macos" / APP, self.src / "macos" / APP)
        # The lightweight child serves the candidate's real patched HTML. No imports from VCE.
        self.http = self.root / "serve.py"
        write(self.http, """import http.server,os,pathlib,socketserver,subprocess
root=pathlib.Path(os.environ["SANDBOX"])
(root/("test-pid-"+str(os.getpid()))).write_text(str(os.getsid(0)))
if os.environ.get("FAULT") == "probe-ps":
    (root/"probe-live").touch()
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        body = (pathlib.Path(os.environ['VCE_PROJECT_DIR'])/'videocontext_web_ui.html').read_bytes()
        self.wfile.write(b"other UI" if os.environ.get("FAULT") == "wrong-ui" else body)
    def log_message(self,*args): pass
# Avoid HTTPServer.server_bind doing an external reverse DNS lookup on macOS.
class LocalServer(socketserver.TCPServer):
    allow_reuse_address = True
server = LocalServer(('127.0.0.1',int(os.environ['TEST_PORT'])),Handler)
probe = subprocess.run(["/usr/sbin/lsof","-nP","-t","-iTCP:"+os.environ["TEST_PORT"],"-sTCP:LISTEN"],capture_output=True,text=True)
with (root/"listener.log").open("a") as log:
    print("pid",os.getpid(),"ppid",os.getppid(),"sid",os.getsid(0),"lsof",probe.returncode,probe.stdout.strip(),file=log)
server.serve_forever()
""")
        for name in ("uname", "codesign", "xattr", "pgrep", "lsof", "xcode-select", "brew", "sudo",
                     "open", "osascript", "xcrun", "curl", "python3.11"):
            script = {
                "uname": 'if [[ "$1" == -m ]]; then echo arm64; else /usr/bin/uname "$@"; fi',
                "codesign": '''set -e
[[ "$FAULT" != sign ]] || exit 1
seal="${!#}/Contents/_CodeSignature"
if [[ "$1" == --verify ]]; then
  [[ "$(/usr/bin/stat -f '%Lp' "$seal")" == 755 ]] || exit 1
  [[ "$(/usr/bin/stat -f '%Lp' "$seal/CodeResources")" == 644 ]]
else
  umask 077
  mkdir -p "$seal"
  chmod 700 "$seal"
  printf seal > "$seal/CodeResources"
  chmod 600 "$seal/CodeResources"
fi''',
                "pgrep": 'exit 1', "lsof": 'exit 1', "curl": 'exit 70',
                "brew": '[[ "$1" != --prefix ]] || echo "$SANDBOX"',
                "sudo": '[[ "$1" != -v ]] || exit 0\n'
                        'if [[ "$FAULT" == rollback && "$1" == /bin/mv && "$2" == "$SANDBOX/Applications/VideoContext Engine.app" && "$3" == *".vce-install."*"/VideoContext Engine.app" ]]; then exit 78; fi\n'
                        'if [[ "$1" == /usr/bin/ditto && "$FAULT" == copy ]]; then exit 42; fi\nexec "$@"',
                "open": '[[ "$FAULT" != open ]]',
                "xcrun": '[[ "$1" != --find ]] || exit 0\ncp "$SANDBOX/native" "${!#}"',
                "python3.11": '[[ "$1 $2" == "-m venv" ]] || exit 8\n'
                              'set -e\n"$TEST_PYTHON" -m venv --without-pip "$3"\n'
                              'site=$("$3/bin/python" -c "import site; print(site.getsitepackages()[0])")\n'
                              'cp -R "$SANDBOX/deps/." "$site/"',
            }.get(name, "exit 0")
            write(self.bin / name, '#!/bin/bash\necho "' + name + '" >> "$SANDBOX/events"\n' + script + '\n')
        write(self.bin / "git", """#!/bin/bash
if [[ "$3 $4 $5" == "remote get-url origin" ]]; then
  exec /usr/bin/git -C "$2" config --get remote.origin.url
fi
if [[ "$3 $4" == "checkout --detach" && "$ADVANCE_FIXTURE_MAIN" == 1 ]]; then
  echo '// later main' >> "$SANDBOX/source/macos/VideoContext Engine.app/Contents/Resources/VideoContextStatusBar.swift"
  /usr/bin/git -C "$SANDBOX/source" -c user.name=Test -c user.email=test@example.invalid commit -qam later
fi
exec /usr/bin/git "$@"
""")
        self.env["SANDBOX"] = str(self.root)
        self.env["TEST_PYTHON"] = sys.executable
        write(self.root / "deps/pip.py", """import os,signal,sys
fault = os.environ.get("FAULT")
if fault == "interrupt":
    os.kill(os.getppid(), signal.SIGTERM)
sys.exit(1 if fault == "prepare" else 0)
""")
        self.timing = self.root / "deps/whisper/timing.py"
        write(self.timing.parent / "__init__.py", "")
        self.before = "def dtw(x):\n    return dtw_cpu(x.double().cpu().numpy())\n"
        write(self.timing, self.before)

        write(self.root / "native", "#!" + sys.executable + """
import os,pathlib,subprocess,sys,time
r=pathlib.Path(os.environ["SANDBOX"])
(r/("test-pid-"+str(os.getpid()))).write_text(str(os.getsid(0)))
(r/"events").open("a").write("native\\n")
if os.environ.get("FAULT") in ("open","rollback"): sys.exit(8)
if os.environ.get("FAULT") in ("unready","foreign","recovery-ps"):
    (r/"waiting").touch()
    child = subprocess.Popen([sys.executable,"-c","import time;time.sleep(50)"],preexec_fn=os.setpgrp)
    (r/"owned-child").write_text(str(child.pid))
    (r/("test-pid-"+str(child.pid))).write_text(str(os.getsid(0)))
else:
    subprocess.Popen([sys.executable,str(r/"serve.py")],preexec_fn=os.setpgrp)
time.sleep(60)
""")
        self.bin.mkdir(exist_ok=True)
        write(self.src / "macos" / APP / "Contents/Resources/start_server.command",
              '#!/bin/bash\nprintf "%s\\n" "$0" > "$SANDBOX/probe-launcher"\nexec "' +
              sys.executable + '" "$SANDBOX/serve.py"\n')
        patched = ["scripts/install_video_context_engine.command", "scripts/install_vce_clean.command",
                   "macos/install_video_context_mac.command"]
        for file in patched:
            p = self.src / file
            code = p.read_text().replace("</dev/tty", "").replace("/Applications", str(self.apps))
            code = code.replace('/opt/homebrew/bin:/opt/homebrew/sbin:', '')
            for name in ("xcrun", "codesign", "xattr", "pgrep", "lsof", "osascript", "open"):
                code = code.replace("/usr/bin/" + name, str(self.bin / name))
                code = code.replace("/usr/sbin/" + name, str(self.bin / name))
            code = code.replace("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister", "/usr/bin/true")
            p.write_text(code)
        p = self.src / "macos/installer.py"
        if p.is_file():
            p.write_text(p.read_text().replace('Path("/Applications', 'Path("' + str(self.apps))
                         .replace('PORT = 7555', 'PORT = ' + str(self.port)).replace('deadline = time.monotonic() + timeout',
                             'deadline = time.monotonic() + (3 if (native and os.environ.get("FAULT") in ("unready","foreign","recovery-ps")) or os.environ.get("FAULT") == "wrong-ui" else 20)')
                         .replace('def output(*args):\n', '''def output(*args):
    if args == ("/bin/ps", "-axo", "pid="):
        root = Path(os.environ["SANDBOX"])
        fault = os.environ.get("FAULT")
        if (fault == "recovery-ps" and (root / "waiting").exists() or
                fault == "probe-ps" and (root / "probe-live").exists()):
            raise PermissionError("isolated recovery-only ps fault")
''')
                         .replace('"/usr/bin/pgrep"', repr(str(self.bin / "pgrep")))
                         .replace('"/usr/bin/codesign"', repr(str(self.bin / "codesign"))))
        self.git("-C", self.src, "add", ".")
        self.git("-C", self.src, "-c", "user.email=test@example.invalid", "-c", "user.name=Test",
                 "commit", "-qm", "test source")
        self.git("config", "--global", "url." + self.src.as_uri() + ".insteadOf", REPO)
        self.git("clone", "-q", REPO, self.old)
        write(self.old / "videocontext_settings.json", self.settings)
        subprocess.run([self.bin / "python3.11", "-m", "venv", self.old / ".venv"], env=self.env, check=True)
        self.trace.unlink()
        self.relative_timing, = (self.old / ".venv").glob("lib/python*/site-packages/whisper/timing.py")
        self.relative_timing = self.relative_timing.relative_to(self.old)
        self.timing = self.old / self.relative_timing
        write(self.pointer, str(self.old) + "\n")
        write(self.app / "Contents/Info.plist", plistlib.dumps(
            {"CFBundleIdentifier": "local.videocontext.engine.launcher"}).decode())
        write(self.app / BIN, "previous app")
        (self.home / "Desktop").mkdir()
        self.foreign = None
        self.addCleanup(self.stop_processes)

    def git(self, *args):
        return subprocess.check_output(["git", *args], env=self.env, text=True).strip()

    def stop_processes(self):
        if self.foreign:
            self.foreign.terminate()
            self.foreign.wait(timeout=3)
        # Success leaves the synthetic native app open. Only reap our receipt PIDs.
        for pidfile in self.root.glob("test-pid-*"):
            try:
                pid = int(pidfile.name.split("-")[-1])
                if os.getsid(pid) == int(pidfile.read_text()):
                    os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def run_entry(self, entry, answers, fault=""):
        path = self.src / entry
        if entry.endswith("clean.command"):
            dist = self.root / "zip"
            shutil.copytree(self.src, dist, ignore=shutil.ignore_patterns(".git"))
            write(dist / ".vce-distribution", self.git("-C", self.src, "rev-parse", "HEAD"))
            path = dist / entry
        if fault == "foreign":
            # Starts only after the first successful candidate probe; the final native child never binds.
            self.foreign = subprocess.Popen([sys.executable, "-c",
                    'import pathlib,time,os; p=pathlib.Path(os.environ["SANDBOX"]); '
                    'exec("while not (p/\'waiting\').exists(): time.sleep(.02)"); '
                    'exec((p/"serve.py").read_text())'], env={**self.env, "VCE_PROJECT_DIR": str(self.old)})
        result = subprocess.run(["bash", path], input=answers, text=True, capture_output=True, timeout=45,
                              env={**self.env, "FAULT": fault, "VCE_PROJECT_DIR": str(self.old)})

        if (self.root / "listener.log").is_file():
            result.stderr += (self.root / "listener.log").read_text()
        return result

    def previous(self):
        self.assertTrue(self.pointer.is_file(), "old project_path disappeared")
        self.assertEqual(self.pointer.read_text(), str(self.old) + "\n")
        self.assertTrue((self.app / BIN).is_file(), "old app disappeared")
        self.assertEqual((self.app / BIN).read_text(), "previous app")
        self.assertEqual((self.old / "videocontext_settings.json").read_text(), self.settings)
        self.assertEqual(self.timing.read_text(), self.before)

    def test_cancel(self):
        r = self.run_entry("scripts/install_video_context_engine.command", "NO\n")
        self.previous()
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual(set(self.trace.read_text().splitlines()), {"uname"})

    def test_prepare(self):
        r = self.run_entry("scripts/install_vce_clean.command", "CLEAN\n", "prepare")
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("python3.11", self.trace.read_text())
        self.previous()

    def test_interrupted_preparation(self):
        r = self.run_entry("scripts/install_vce_clean.command", "CLEAN\n", "interrupt")
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(self.trace.is_file())
        self.previous()

    def check_fault(self, fault):
        r = self.run_entry("macos/install_video_context_mac.command", "STOP\n", fault)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.previous()
        self.assertIn("codesign", self.trace.read_text())
        if fault in ("open", "unready", "foreign"):
            self.assertTrue("native" in self.trace.read_text() or "open" in self.trace.read_text(), r.stderr)
        if fault in ("unready", "foreign"):
            with self.assertRaises(ProcessLookupError):
                os.kill(int((self.root / "owned-child").read_text()), 0)
            self.assertFalse((self.pointer.parent / ".vce-install-recovery").exists())
            self.assertEqual(list(self.pointer.parent.glob(".vce-install-state.*")), [])
        if fault == "foreign":
            self.assertIsNone(self.foreign.poll())
            self.assertTrue((self.root / "waiting").exists())

    def test_copy(self): self.check_fault("copy")
    def test_sign(self): self.check_fault("sign")
    def test_open(self): self.check_fault("open")
    def test_unready(self): self.check_fault("unready")
    def test_foreign(self): self.check_fault("foreign")
    def test_wrong_ui(self): self.check_fault("wrong-ui")

    def check_success(self, clean):
        # A previously explicitly supplied overlay survives an update with no new CLI override.
        with tarfile.open(self.old / BUNDLE) as tar:
            member = tar.getmember("patch_vce_recognition_languages.py")
            payload = tar.extractfile(member).read()
        marker = "<!-- synthetic local language overlay -->"
        before, entry = payload.rsplit(b'if __name__ == "__main__":', 1)
        payload = before + f"""
bundled_ui = patch_ui
def patch_ui(text):
    result = bundled_ui(text)
    marker = {marker!r}
    return result if marker in result else result + marker
""".encode() + b'if __name__ == "__main__":' + entry
        member.size = len(payload)
        with tarfile.open(self.old / ".vce-language-overlay.tar.gz", "w:gz") as tar:
            tar.addfile(member, io.BytesIO(payload))
        selected = self.git("-C", self.src, "rev-parse", "HEAD")
        if not clean:
            self.env["ADVANCE_FIXTURE_MAIN"] = "1"
        r = self.run_entry("scripts/install_vce_clean.command" if clean else "scripts/install_video_context_engine.command",
                           "CLEAN\n" if clean else "STOP\nn\n")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        project = Path(self.pointer.read_text().strip())
        self.assertNotEqual(project, self.old)
        self.assertEqual(list(self.home.glob("*.release.*")), [project])
        prefix = subprocess.check_output([project / ".venv/bin/python", "-c", "import sys; print(sys.prefix)"], text=True)
        self.assertEqual(Path(prefix.strip()), project / ".venv")
        self.assertEqual((project / "videocontext_settings.json").read_text(), self.settings)
        for path in (BUNDLE, ".vce-language-overlay.tar.gz",
                     "macos/" + APP + "/Contents/Resources/VideoContextStatusBar.swift",
                     "macos/" + APP + "/Contents/Resources/start_server.command",
                     "patches/patch_vce_stop_and_mps.py"):
            self.assertEqual(sha(project / path), sha(self.old / path), path)
        self.assertIn(marker, (project / UI).read_text())
        # Build an independent expected result from the immutable fixture inputs.
        with tarfile.open(self.src / BUNDLE) as tar:
            lang = {}
            exec(tar.extractfile("patch_vce_recognition_languages.py").read(), lang)
        stop = runpy.run_path(str(self.src / "patches/patch_vce_stop_and_mps.py"))
        for name, transform in ((ENGINE, "patch_engine"), (UI, "patch_ui")):
            content = lang[transform]((self.src / name).read_text())
            if name == UI:
                content += marker
            self.assertEqual(sha(project / name), hashlib.sha256(stop[transform](content).encode()).hexdigest())
        if not clean:
            self.assertEqual(self.git("-C", project, "rev-parse", "HEAD"), selected)
            self.assertNotEqual(self.git("-C", self.src, "rev-parse", "HEAD"), selected)
            self.assertEqual((self.home / "Desktop" / APP).readlink(), self.app)
        self.assertEqual(sha(self.app / BIN), sha(self.root / "native"))
        self.assertEqual(self.timing.read_text(), self.before)
        self.assertEqual((project / self.relative_timing).read_text(), self.before.replace("double().cpu()", "cpu().double()"))
        self.assertNotIn("curl", self.trace.read_text())

    def test_other_changes_in_language_patched_file_stay_private(self):
        with (self.old / UI).open("a") as file:
            file.write("<!-- local edit -->")
        original = sha(self.old / UI)
        r = self.run_entry("scripts/install_video_context_engine.command", "STOP\nn\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(sha(self.old / UI), original)
        self.previous()

    def test_first_install(self):
        # Empty selected path, no registered app or prior pointer.
        self.pointer.unlink()
        shutil.rmtree(self.app)
        shutil.rmtree(self.old)
        r = self.run_entry("scripts/install_video_context_engine.command", "STOP\nn\n")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.pointer.read_text(), str(self.old) + "\n")
        self.assertEqual(sha(self.app / BIN), sha(self.root / "native"))

    def check_release_cleanup(self, entry, fault, answer):
        r = self.run_entry(entry, answer, fault)
        self.assertNotEqual(r.returncode, 0)
        self.previous()
        self.assertEqual(list(self.home.glob("*.release.*")), [])
        self.assertFalse((self.home / "VideoContext-Engine-Apple-Silicon").exists())
        self.assertFalse((self.pointer.parent / ".vce-install-recovery").exists())
        self.assertEqual(list(self.pointer.parent.glob(".vce-install-state.*")), [])

    def test_updater_prepare_cleanup(self):
        self.check_release_cleanup("scripts/install_video_context_engine.command", "prepare", "STOP\nn\n")

    def test_updater_launch_cleanup(self):
        self.check_release_cleanup("scripts/install_video_context_engine.command", "open", "STOP\nn\n")

    def test_zip_launch_cleanup(self):
        self.check_release_cleanup("scripts/install_vce_clean.command", "open", "CLEAN\n")

    def test_uncertain_rollback_keeps_release(self):
        r = self.run_entry("scripts/install_video_context_engine.command", "STOP\nn\n", "rollback")
        self.assertNotEqual(r.returncode, 0)
        candidate, = self.home.glob("*.release.*")
        backup = Path((candidate / ".vce-install-recovery").read_text().strip())
        self.assertEqual((backup / "previous.app" / BIN).read_text(), "previous app")
        self.assertEqual(self.pointer.read_text(), str(self.old) + "\n")
        self.assertTrue((candidate / ".venv/bin/python").is_file())

    def check_uncertain_stop(self, entry, answer, *, first=False, probe=False):
        if first:
            self.pointer.unlink()
            shutil.rmtree(self.app)
        else:
            previous_pointer = self.pointer.read_bytes()
        r = self.run_entry(entry, answer, "probe-ps" if probe else "recovery-ps")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("isolated recovery-only ps fault", r.stderr)
        self.assertIn("RecoveryError", r.stderr)
        record = self.pointer.parent / ".vce-install-recovery"
        self.assertTrue(record.is_file(), "uncertain stop must retain a recovery record")
        recovery = json.loads(record.read_bytes())
        project = Path(recovery["project"])
        stage = Path(recovery["application_stage"])
        scratch = Path(recovery["scratch"])
        self.assertEqual(Path((project / ".vce-install-recovery").read_text().strip()), stage)
        self.assertTrue((project / ".venv/bin/python").is_file())
        self.assertTrue(stage.is_dir())
        self.assertEqual(scratch.parent, self.pointer.parent)
        probe_launcher = Path((self.root / "probe-launcher").read_text().strip())
        self.assertTrue(probe_launcher.is_relative_to(scratch))
        self.assertTrue(probe_launcher.is_file())
        self.assertEqual(list(self.root.glob("vce-app-build.*")), [])
        self.assertEqual(list(self.root.glob("vce-checkout.*")), [])
        if first:
            self.assertFalse(self.pointer.exists())
            self.assertIsNone(recovery["previous_project_path"])
            self.assertFalse((stage / "previous.app").exists())
        else:
            self.assertEqual(self.pointer.read_bytes(), previous_pointer)
            self.assertEqual(Path(recovery["previous_project_path"]).read_bytes(), previous_pointer)
            prior_bundle = self.app if probe else stage / "previous.app"
            self.assertEqual((prior_bundle / BIN).read_text(), "previous app")
        if probe:
            self.assertTrue((scratch / "project" / UI).is_file())
            self.assertTrue((stage / APP / BIN).is_file())
        else:
            self.assertEqual(sha(self.app / BIN), sha(self.root / "native"))
            self.assertEqual((scratch / "timing.py.previous").read_text(), self.before)
            for name in (ENGINE, UI):
                if (scratch / name).is_file():
                    self.assertTrue((scratch / (name + ".previous")).is_file())
                    self.assertEqual(sha(project / name), sha(scratch / name))
            self.assertEqual((project / self.relative_timing).read_text(),
                             self.before.replace("double().cpu()", "cpu().double()"))
            child = int((self.root / "owned-child").read_text())
            self.assertEqual(os.getsid(child), int((self.root / f"test-pid-{child}").read_text()))

    def test_uncertain_stop_keeps_upgrade(self):
        self.check_uncertain_stop("scripts/install_video_context_engine.command", "STOP\nn\n")

    def test_uncertain_stop_keeps_first_zip_install(self):
        self.check_uncertain_stop("scripts/install_vce_clean.command", "CLEAN\n", first=True)

    def test_uncertain_stop_keeps_direct_install(self):
        self.check_uncertain_stop("macos/install_video_context_mac.command", "STOP\n")

    def test_uncertain_stop_keeps_direct_probe(self):
        self.check_uncertain_stop("macos/install_video_context_mac.command", "STOP\n", probe=True)

    def test_optional_desktop_failure_after_commit(self):
        alias = self.home / "Desktop/VideoContext Engine"
        write(alias, "existing alias")
        write(self.bin / "osascript", '#!/bin/bash\necho "$SANDBOX/Applications/VideoContext Engine.app"\n')
        write(self.bin / "mktemp", '#!/bin/bash\n[[ "$*" != *".vce-alias."* ]] || exit 78\nexec /usr/bin/mktemp "$@"\n')
        r = self.run_entry("scripts/install_video_context_engine.command", "STOP\nn\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Не удалось обновить ярлык", r.stderr)
        self.assertEqual(alias.read_text(), "existing alias")
        active = Path(self.pointer.read_text().strip())
        self.assertTrue(active.is_dir())
        self.assertNotEqual(active, self.old)

    def test_update(self): self.check_success(False)
    def test_zip(self): self.check_success(True)
