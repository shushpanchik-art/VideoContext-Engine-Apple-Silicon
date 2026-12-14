"""Exercise the current installer offline with fixture payloads and real blob hashing."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


INSTALLER = Path(__file__).with_name("vce_patch_test_run_nsrspec_json.command")
BASE = "https://raw.githubusercontent.com/shushpanchik-art/VideoContext-Engine-Apple-Silicon/"
SMOKE = "tools/bench/vce_llama_json_smoke_test.py"
ALTERNATE_REF = "a" * 40


class TestNSRInstallerCohort(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name)
        self.project = self.scratch / "project"
        self.project.mkdir()
        (self.project / "VideoContextEngine_v3.19.py").write_text("leave existing engine alone\n")
        self.home = self.scratch / "home"
        self.home.mkdir()
        self.stage_parent = self.scratch / "staging"
        self.stage_parent.mkdir()
        self.requests = self.scratch / "requests"
        self.payload = self.scratch / "payload"
        source = INSTALLER.read_text()
        self.default_ref = re.search(r'(?m)^DEFAULT_PATCH_REF="([0-9a-f]{40})"$', source).group(1)
        manifest = re.search(r'(?ms)^FILES="\n(.*?)\n"$', source)
        self.paths = [line.split()[0] for line in manifest.group(1).splitlines()]
        # Only data are replaced, never command logic. CI can run in a shallow
        # Git checkout, without the real cohort commit or external networking.
        self.paths.append(SMOKE)
        digests = {}
        for rel in self.paths:
            contents = f"synthetic remote bytes for {rel}\n".encode()
            path = self.payload / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
            header = f"blob {len(contents)}\0".encode()
            digests[rel] = hashlib.sha1(header + contents).hexdigest()
        rows = "\n".join(f"{rel} {digests[rel]}" for rel in self.paths[:-1])
        source = source[:manifest.start(1)] + rows + source[manifest.end(1):]
        source = re.sub(r'(?m)^SMOKE_SHA="[0-9a-f]{40}"$', f'SMOKE_SHA="{digests[SMOKE]}"', source)
        self.command = self.scratch / INSTALLER.name
        self.command.write_text(source)
        curl = self.scratch / "bin" / "curl"
        curl.parent.mkdir()
        curl.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "if sys.argv[-1] == 'http://127.0.0.1:7555/openapi.json':\n"
            "    raise SystemExit(1)  # simulate idle local API without contacting it\n"
            "flags, url, output_flag, output = sys.argv[1:]\n"
            f"assert url.startswith({BASE!r}) and flags == '-fsSL' and output_flag == '-o'\n"
            f"ref, rel = url[len({BASE!r}):].split('/', 1)\n"
            "with open(os.environ['FIXTURE_REQUESTS'], 'a') as log:\n"
            "    log.write(json.dumps([ref, rel]) + '\\n')\n"
            "data = (Path(os.environ['FIXTURE_PAYLOAD']) / rel).read_bytes()\n"
            "if rel == os.environ.get('FIXTURE_CORRUPT'):\n"
            "    data += b'not the reviewed blob'\n"
            "Path(output).write_bytes(data)\n"
        )
        curl.chmod(0o755)
        self.env = dict(
            os.environ, PATH=str(curl.parent) + os.pathsep + os.environ["PATH"],
            HOME=str(self.home), TMPDIR=str(self.stage_parent),
            FIXTURE_INSTALL_ATTEMPT=str(self.scratch / "install-attempt"),
            VCE_API_URL="http://127.0.0.1:7555",
            FIXTURE_REQUESTS=str(self.requests), FIXTURE_PAYLOAD=str(self.payload),
        )
        self.env.pop("VCE_PATCH_REF", None)
        self.env.pop("FIXTURE_CORRUPT", None)
        self.initial_project = self.snapshot(self.project)

    @staticmethod
    def snapshot(path):
        return {item.relative_to(path).as_posix(): item.read_bytes() if item.is_file() else None
                for item in path.rglob("*")}

    def verify(self, override=None, corrupt=None, normal=False):
        env = self.env.copy()
        if override is not None:
            env["VCE_PATCH_REF"] = override
        if corrupt is not None:
            env["FIXTURE_CORRUPT"] = corrupt
        args = ["/bin/bash", str(self.command)]
        if normal:
            # Retain fixture guards for the legacy non-verification invocation.
            # The entry point must reject it before any write in the checkout. Guard stubs exist only in the test shell, not the installer.
            for command in (("init", "-q"), ("add", "."), ("-c", "user.name=Fixture",
                            "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")):
                subprocess.run(["git", "-C", str(self.project), *command],
                               env=env, capture_output=True, check=True)
            python = self.project / ".venv/bin/python"
            python.parent.mkdir(parents=True)
            python.write_text("#!/bin/bash\nexit 99\n")
            python.chmod(0o755)
            self.initial_project = self.snapshot(self.project)
            stubs = """
                uname() { case "$1" in -s) echo Darwin;; -m) echo arm64;; esac; }
                function /usr/sbin/lsof() { return 1; }
                function /usr/bin/pgrep() { return 1; }
                function /usr/bin/install() { touch "$FIXTURE_INSTALL_ATTEMPT"; return 99; }
                source "$0" "$@"
            """
            args = ["/bin/bash", "-c", stubs, str(self.command)]
        args += ["--root", str(self.project), "--out-parent", str(self.scratch / "out"), "--skip-ab"]
        if not normal:
            args.append("--verify-only")
        return subprocess.run(args, env=env, capture_output=True, text=True, timeout=15, check=False)

    def assert_requests(self, ref):
        self.assertEqual(len(self.paths), 12)
        actual = [json.loads(line) for line in self.requests.read_text().splitlines()]
        self.assertEqual(actual, [[ref, rel] for rel in self.paths])

    def assert_untouched(self):
        self.assertEqual(self.snapshot(self.project), self.initial_project)
        self.assertEqual(self.snapshot(self.home), {})
        self.assertEqual(self.snapshot(self.stage_parent), {})
        self.assertFalse((self.scratch / "out").exists())
        self.assertFalse((self.scratch / "install-attempt").exists())

    def test_default_requests_all_twelve_members_from_one_full_ref(self):
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"PATCH_REF={self.default_ref}", result.stdout)
        self.assertIn("PATCH_COHORT=VERIFIED", result.stdout)
        self.assert_requests(self.default_ref)
        self.assert_untouched()

    def test_explicit_full_ref_must_supply_the_same_verified_members(self):
        result = self.verify(override=ALTERNATE_REF)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_requests(ALTERNATE_REF)
        self.assert_untouched()

    def test_moving_override_is_rejected_before_any_request(self):
        result = self.verify(override="main")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("VCE_PATCH_REF:", result.stderr)
        self.assertFalse(self.requests.exists())
        self.assert_untouched()

    def test_legacy_installation_is_refused_before_downloading_or_writing(self):
        result = self.verify(normal=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Historical patch installation is retired", result.stderr)
        self.assertFalse(self.requests.exists())
        self.assert_untouched()

    def test_mismatch_at_last_member_leaves_project_and_backup_paths_untouched(self):
        result = self.verify(override=ALTERNATE_REF, corrupt=SMOKE)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"SHA mismatch для {SMOKE}", result.stderr)
        self.assertNotIn("PATCH_COHORT=VERIFIED", result.stdout)
        self.assert_requests(ALTERNATE_REF)
        self.assert_untouched()


if __name__ == "__main__":
    unittest.main()
