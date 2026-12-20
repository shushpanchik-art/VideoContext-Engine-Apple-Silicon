"""Offline CLI with disposable settings and synthetic listener snapshots only."""
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.bench import vce_observed_llama_cpp_run as observer, vce_runtime_watchdog as watchdog


def record(pid, address="127.0.0.1", port=49871, family="IPv4"):
    return f"p{pid}\nf3\nt{family}\nn{address}:{port}\n"


class OfflineRestore(unittest.TestCase):
    def invoke(self, snapshot, expected, host="127.0.0.1"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live, saved = root / "live.json", root / "saved.json"
            original = b'{"domain_profile":"old", "other": 7}'
            live.write_bytes(original)
            saved.write_text('{"domain_profile":"new"}')
            argv = ["observer", "--api-url", f"http://{host}:49871", "--settings", str(live),
                    "--restore-settings-offline", "--restore-from", str(saved)]
            output = io.StringIO()
            with (patch.object(sys, "argv", argv), patch.object(watchdog, "capture", return_value=snapshot),
                  patch.object(observer, "capture", return_value=snapshot),
                  patch.object(observer, "restore_settings_file", wraps=observer.restore_settings_file) as restore,
                  redirect_stdout(output)):
                rc = observer.main()
            self.assertEqual(rc, expected, output.getvalue())
            if expected:
                restore.assert_not_called()
                self.assertEqual(live.read_bytes(), original)
            else:
                restore.assert_called_once()
                self.assertEqual(json.loads(live.read_text()), {"domain_profile": "new", "other": 7})
            return output.getvalue()

    def test_successful_inventory_without_requested_socket(self):
        self.invoke((0, record(20, port=49872) + record(30, "127.0.0.2"), ""), 0)

    def test_listener_present(self):
        self.invoke((0, record(20), ""), 2)
        self.invoke((0, record(20, "*"), ""), 2)

    def test_multiple_owners_are_not_absence(self):
        self.invoke((0, record(20) + record(21), ""), 2)

    def test_localhost_both_families(self):
        self.invoke((0, record(20) + record(21, "[::1]", family="IPv6"), ""), 2, "localhost")

    def test_unreliable_inventory_does_not_restore(self):
        for result in [(None, "", "timeout"), (1, "", ""), (1, "", "permission denied"),
                       (0, record(20, port=49872), "partial"), (0, "p20\nf3\ntIPv4\n", ""),
                       (0, "unexpected", ""), (0, "", "")]:
            with self.subTest(result=result):
                self.invoke(result, 2)

    def test_validate_unrelated_listener_before_excluding_its_port(self):
        for address, port, family in [
            ("not-an-address", 49872, "IPv4"), ("[::1]", 49872, "IPv4"),
            ("127.0.0.1", 49872, "IPv6"), ("[::1", 49872, "IPv6"),
            ("127.0.0.1]", 49872, "IPv4"), ("*", 65536, "IPv4"),
            ("*", 0, "IPv6"), ("*", "unknown", "IPv4"),
        ]:
            with self.subTest(address=address, port=port, family=family):
                listing = record(20, port=49873) + record(21, address, port, family)
                output = self.invoke((0, listing, ""), 2)
                self.assertIn("Не удалось подтвердить", output)

    def test_valid_unrelated_wildcard_and_ipv6(self):
        listing = record(20, "*", 49872) + record(21, "[::1]", 49873, "IPv6")
        self.invoke((0, listing, ""), 0)

    def test_nonlocal_scope_is_unchanged(self):
        self.invoke((0, record(20, port=49872), ""), 2, "example.invalid")

    def test_ambiguous_owner_still_has_no_rss_attribution(self):
        with patch.object(watchdog, "capture", return_value=(0, record(20) + record(21), "")):
            self.assertEqual(observer.get_listener_pids("http://127.0.0.1:49871"), [])


if __name__ == "__main__":
    unittest.main()
