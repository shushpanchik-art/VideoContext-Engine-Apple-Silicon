"""Model-free regression tests for local endpoint process/RSS attribution."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import vce_runtime_watchdog as watchdog


def row(pid, ppid, rss, command, started_at=None):
    return {"pid": pid, "ppid": ppid, "rss_mib": rss, "cpu_percent": 5.0,
            "command": command, "process_started_at": started_at}


class WatchdogListenerScopeTests(unittest.TestCase):
    def test_only_current_listener_and_all_depths_of_descendants_are_selected(self):
        rows = [
            row(12, 11, 75, "ffmpeg worker"),
            row(13, 1, 700, "unrelated uvicorn VideoContext"),
            row(14, 12, 35, "generic worker"),
            row(15, 1, 600, "unrelated mlx-whisper"),
            row(11, 1, 60, "actual API listener"),
        ]
        selected = watchdog.select_processes(rows, {11})
        self.assertEqual([proc["pid"] for proc in selected], [11, 12, 14])
        self.assertEqual(max(proc["rss_mib"] for proc in selected), 75)
        self.assertEqual(watchdog.select_processes(rows[0:1], {11}), [])

    def test_stale_listener_pid_and_its_new_child_never_return(self):
        endpoint = (7555, ("127.0.0.1",))
        snapshots = [
            [row(11, 1, 60, "api-1"), row(12, 11, 75, "worker")],
            [row(11, 1, 900, "unrelated uvicorn"), row(12, 11, 950, "other"),
             row(21, 1, 65, "api-2"), row(22, 21, 72, "worker")],
            [row(11, 1, 930, "unrelated VideoContext")],
        ]
        with (patch.object(watchdog, "pids_listening", side_effect=([11], [21], [])) as listeners,
              patch.object(watchdog, "process_table", side_effect=[(rows, {}) for rows in snapshots])):
            samples = [watchdog.current_process_sample(endpoint) for _ in snapshots]
        self.assertTrue(all(call.args == (endpoint,) for call in listeners.call_args_list))
        self.assertEqual([[p["pid"] for p in sample[1]] for sample in samples], [[11, 12], [21, 22], []])

    def test_socket_binding_and_family_must_match_the_configured_endpoint(self):
        output = (
            "p11\nf3\ntIPv4\nn127.0.0.1:7555\n"
            "p12\nf3\ntIPv4\nn192.0.2.1:7555\n"
            "p13\nf4\ntIPv6\nn[::1]:7555\n"
            "p14\nf4\ntIPv4\nn*:9999\n"
            "p15\nf4\ntIPv4\nn127.0.0.1:7555->127.0.0.1:49923\n"
        )
        self.assertEqual(watchdog.parse_listener_pids(output, 7555, ("127.0.0.1",)), [11])
        self.assertEqual(watchdog.parse_listener_pids(output, 7555, ("::1",)), [13])
        self.assertEqual(watchdog.parse_listener_pids(output, 7555, ("127.0.0.1", "::1")), [])
        self.assertEqual(watchdog.parse_listener_pids("p11\nf3\ntIPv4\nn*:7555\n", 7555, ("127.0.0.1",)), [11])
        self.assertEqual(watchdog.parse_listener_pids("p11\nf3\ntIPv6\nn*:7555\n", 7555, ("127.0.0.1",)), [])

    def test_same_endpoint_multiple_owners_never_contribute_rss(self):
        output = (
            "p11\nf3\ntIPv4\nn127.0.0.1:7555\n"
            "p13\nf3\ntIPv4\nn127.0.0.1:7555\n"
        )
        with self.subTest("live socket view"):
            self.assertEqual(watchdog.parse_listener_pids(output, 7555, ("127.0.0.1",)), [])
            shared_owner_two_families = (
                "p11\nf3\ntIPv4\nn127.0.0.1:7555\nf4\ntIPv6\nn[::1]:7555\n"
            )
            self.assertEqual(watchdog.parse_listener_pids(
                shared_owner_two_families, 7555, ("127.0.0.1", "::1")), [11])
        with self.subTest("older persisted sample"), tempfile.TemporaryDirectory() as work:
            log = Path(work) / "samples.jsonl"
            log.write_text(json.dumps({"listener_pids": [11, 13], "processes": [
                row(11, 1, 75, "candidate service"), row(13, 1, 700, "other owner"),
            ]}) + "\n")
            self.assertIsNone(watchdog.summarize_process_samples(log)["max_observed_rss_mib"])

    def test_remote_and_failed_listener_discovery_leave_no_process_peak(self):
        self.assertEqual(watchdog.local_listener_endpoint("https://localhost/"), (443, ("127.0.0.1", "::1")))
        self.assertEqual(watchdog.local_listener_endpoint("http://[::1]:7566/api"), (7566, ("::1",)))
        self.assertIsNone(watchdog.local_listener_endpoint("http://192.0.2.1:7555"))
        rows = [row(11, 1, 500, "unrelated uvicorn")]
        with (patch.object(watchdog, "pids_listening") as listeners,
              patch.object(watchdog, "process_table", return_value=(rows, {}))):
            self.assertEqual(watchdog.current_process_sample(None)[:2], ([], []))
            listeners.assert_not_called()
        with patch.object(watchdog, "capture", return_value=(None, "p11\nf3\ntIPv4\nn*:7555\n", "timeout")):
            self.assertEqual(watchdog.pids_listening((7555, ("127.0.0.1",))), [])

    def test_saved_sample_peak_ignores_old_name_matches_and_keeps_pid_generations(self):
        records = [
            {"listener_pids": [11], "processes": [
                row(11, 1, 75, "api-1", "first"), row(13, 1, 700, "unrelated uvicorn"),
            ]},
            {"listener_pids": [], "processes": [
                row(11, 1, 950, "unrelated using recycled pid", "second"),
            ]},
            {"listener_pids": [11], "processes": [row(11, 1, 65, "api-2", "third")]},
        ]
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "process_samples.jsonl"
            path.write_text("".join(json.dumps(record) + "\n" for record in records))
            summary = watchdog.summarize_process_samples(path)
            self.assertEqual(summary["max_observed_rss_mib"], 75)
            self.assertEqual(summary["max_observed_rss_process_started_at"], "first")
            self.assertEqual([p["command"] for p in summary["processes_ranked_by_max_rss"]], ["api-1", "api-2"])
            path.write_text(json.dumps(records[1]) + "\n")
            self.assertIsNone(watchdog.summarize_process_samples(path)["max_observed_rss_mib"])

    def test_ps_process_start_is_captured_separately_from_command(self):
        sample = "11 1 2,5 76800 00:10 Sat Dec  5 01:23:45 2026 /usr/local/bin/python server.py"
        process = watchdog.parse_process_table_output(sample, with_start=True)[0]
        self.assertEqual(process["process_started_at"], "Sat Dec 5 01:23:45 2026")
        self.assertEqual(process["command"], "/usr/local/bin/python server.py")
        self.assertEqual(process["rss_mib"], 75.0)


if __name__ == "__main__":
    unittest.main()
