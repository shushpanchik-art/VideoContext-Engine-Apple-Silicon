from __future__ import annotations

import importlib.util
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "bench" / "bench_text_llm_summary.py"
SPEC = importlib.util.spec_from_file_location("bench_text_llm_summary", SCRIPT)
BENCH = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(BENCH)


class TextLLMBenchmarkProvenanceTests(unittest.TestCase):
    @staticmethod
    def _source_snapshot(postprocess_call):
        return f'''def _text_llm_parse_json(raw):
    return raw

def run_text_llm_postprocess():
    from mlx_vlm import load, generate
    try:
        from mlx_vlm.generate import stream_generate
    except Exception:
        stream_generate = None
    from mlx_vlm.prompt_utils import apply_chat_template
    from mlx_vlm.utils import load_config
    try:
        limits = (600, 650, 650)
        instruction = "test prompt"
        try:
            # For this constrained extraction task, avoid spending time on long reasoning output.
            pass
        except TypeError:
            pass
        try:
            parsed = _text_llm_parse_json(raw)
        except Exception:
            repaired_payload = None
            try:
                from json_repair import repair_json
                repaired_payload = repair_json(raw, return_objects=True)
            except Exception:
                repaired_payload = None
{postprocess_call}
        return parsed
    except Exception:
        return None

def format_text_llm_report():
    pass
'''

    def test_load_source_instruments_both_pinned_and_shared_pipeline_without_network(self):
        calls = (
            "        parsed = _vce_v4_finalize_analysis_payload(parsed, segments, existing_summary)",
            "        parsed = postprocess_text_llm_payload(parsed, segments, existing_summary)",
        )
        for call in calls:
            with self.subTest(call=call):
                with tempfile.TemporaryDirectory() as temp_dir:
                    with mock.patch.object(
                        BENCH, "get_url", return_value=self._source_snapshot(call).encode("utf-8")
                    ):
                        module = BENCH.load_source(Path(temp_dir))
                    import inspect

                    body = inspect.getsource(module.run_text_llm_postprocess)
                self.assertEqual(body.count("parsed = BENCH_quality_guard(parsed, segments)"), 1)
                self.assertLess(body.index(call.strip()), body.index("parsed = BENCH_quality_guard"))

    def test_current_engine_snapshot_can_be_instrumented(self):
        source = (ROOT / "VideoContextEngine_v3.19.py").read_text(encoding="utf-8")
        instrumented = BENCH.instrument_source(source)
        compile(instrumented, "vce_snapshot.py", "exec")
        self.assertIn("            stream_generate = BENCH_stream", instrumented)
        self.assertEqual(instrumented.count("BENCH.prompt_text = instruction"), 1)

    def test_quality_guard_instruments_after_shared_pipeline_and_legacy_snapshot(self):
        for call in (
            "        parsed = postprocess_text_llm_payload(parsed, segments, existing_summary)",
            "        parsed = _vce_v4_finalize_analysis_payload(parsed, segments, existing_summary)",
        ):
            with self.subTest(call=call):
                instrumented = BENCH.instrument_quality_guard("def run():\n" + call + "\n")
                self.assertEqual(instrumented.count("BENCH_quality_guard(parsed, segments)"), 1)
                self.assertLess(
                    instrumented.index(call),
                    instrumented.index("parsed = BENCH_quality_guard(parsed, segments)"),
                )

    def test_quality_guard_rejects_unknown_or_ambiguous_pipeline_anchor(self):
        with self.assertRaisesRegex(RuntimeError, "exactly one post-processing"):
            BENCH.instrument_quality_guard("def run():\n    return parsed\n")
        ambiguous = (
            "        parsed = postprocess_text_llm_payload(parsed, segments, existing_summary)\n"
            "        parsed = _vce_v4_finalize_analysis_payload(parsed, segments, existing_summary)\n"
        )
        with self.assertRaisesRegex(RuntimeError, "exactly one post-processing"):
            BENCH.instrument_quality_guard(ambiguous)

    def test_parser_strips_think_block_and_keeps_only_model_json(self):
        raw = (
            "<think>private reasoning that must not be published</think>\n"
            '{"executive_summary":"A cat appears on screen.","scene_enrichment":[]}'
        )
        parsed = BENCH.parse_primary_model_output(raw)
        self.assertEqual(
            parsed,
            {"executive_summary": "A cat appears on screen.", "scene_enrichment": []},
        )
        self.assertNotIn("private reasoning", str(parsed))

    def test_parser_returns_none_for_non_json_or_non_object(self):
        self.assertIsNone(BENCH.parse_primary_model_output(""))
        self.assertIsNone(BENCH.parse_primary_model_output("not json"))
        self.assertIsNone(BENCH.parse_primary_model_output('["not", "an", "object"]'))

    def test_invalid_primary_text_is_retained_without_private_think_blocks(self):
        raw = (
            '<think>private reasoning that must not be serialized</think>\n'
            '{"executive_summary":"A claim", "scene_enrichment":[}'
        )
        sanitized = BENCH.sanitize_primary_model_output_text(raw)
        parsed, status, diagnostic = BENCH.parse_primary_model_output_details(sanitized)

        self.assertIsNone(parsed)
        self.assertEqual(status, "invalid_json")
        self.assertIn("JSONDecodeError", diagnostic)
        self.assertIn('"executive_summary"', sanitized)
        self.assertNotIn("private reasoning", sanitized)

    def test_unclosed_think_block_discards_the_unfinished_tail(self):
        raw = '{"executive_summary":"safe"}\n<think>unfinished private reasoning'
        sanitized = BENCH.sanitize_primary_model_output_text(raw)
        self.assertEqual(sanitized, '{"executive_summary":"safe"}')
        self.assertNotIn("unfinished private reasoning", sanitized)

    def test_output_record_keeps_raw_model_and_final_payload_distinct(self):
        raw = {
            "executive_summary": "A cat appears on screen.",
            "scene_enrichment": [],
        }
        finalized = {
            "executive_summary": "A cat appears on screen.",
            "scene_enrichment": [{
                "scene_id": 1,
                "topic": "Visual content",
                "improved_description": "A cat appears on screen.",
                "key_points": [],
            }],
        }
        metrics = {
            "total_seconds": 12.5,
            "output_tokens": 200,
            "decode_tokens_per_second": 16.0,
            "prompt_rewrite_ok": True,
            "generated_scene_enrichment_count": 0,
            "generated_scene_enrichment_empty": True,
        }
        record = BENCH.build_output_record(1, finalized, raw, metrics, '{"executive_summary":"A cat appears on screen."}')
        self.assertEqual(record["output"], finalized)
        self.assertEqual(record["raw_model_output"], raw)
        self.assertEqual(record["raw_model_output_text"], '{"executive_summary":"A cat appears on screen."}')
        self.assertEqual(record["raw_model_output_parse_status"], "not_recorded")
        self.assertNotEqual(
            record["raw_model_output"]["scene_enrichment"],
            record["output"]["scene_enrichment"],
        )
        self.assertEqual(
            record["output_provenance"]["raw_model_output"],
            "parsed_primary_model_json_before_vce_finalize",
        )
        self.assertTrue(record["output_provenance"]["prompt_rewrite_applied"])
        self.assertEqual(record["output_provenance"]["raw_scene_enrichment_count"], 0)


    def test_focused_quality_uses_full_output_baseline_for_4b(self):
        variants = BENCH.benchmark_variants(focused_quality=True)
        chosen = BENCH.comparison_reference_variant("B_fast_summary", focused_quality=True)
        flags = BENCH.flags_for_variant(variants, chosen)

        self.assertEqual(chosen, "baseline")
        self.assertEqual(flags, {})
        self.assertNotIn("fast", flags)

    def test_nonfocused_benchmark_retains_selected_variant_flags(self):
        variants = BENCH.benchmark_variants(focused_quality=False)
        chosen = BENCH.comparison_reference_variant("B_fast_summary", focused_quality=False)
        flags = BENCH.flags_for_variant(variants, chosen)

        self.assertEqual(chosen, "B_fast_summary")
        self.assertTrue(flags.get("fast"))


    def test_comparison_selection_rejects_unapplied_profiles_and_failed_repeats(self):
        row = dict(runs=3, successful_runs=3, all_json_valid=True, all_scene_ids_valid=True,
                   source_preserved_all=True, total_seconds_median=1)
        scenarios = (
            ("A_thinking_off", {"thinking_off_applied_all": False}),
            ("B_fast_summary", {"prompt_rewrite_ok_all": False, "generated_enrichment_empty_all": True}),
            ("B_fast_summary", {"prompt_rewrite_ok_all": True, "generated_enrichment_empty_all": False}),
            ("C_compact_context", {"successful_runs": 1}),
        )
        for profile, variant_fields in scenarios:
            with self.subTest(profile=profile, fields=variant_fields):
                self.assertEqual(BENCH.select_comparison_profile({profile: dict(row, **variant_fields)}), "baseline")

    def test_comparison_selection_keeps_fastest_fully_verified_profile(self):
        row = dict(runs=3, successful_runs=3, all_json_valid=True, all_scene_ids_valid=True,
                   source_preserved_all=True)
        matrix = {
            "A_thinking_off": dict(row, total_seconds_median=1, thinking_off_applied_all=False),
            "B_fast_summary": dict(row, total_seconds_median=2, prompt_rewrite_ok_all=True,
                                   generated_enrichment_empty_all=True),
            "C_compact_context": dict(row, total_seconds_median=3),
        }
        self.assertEqual(BENCH.select_comparison_profile(matrix), "B_fast_summary")

    def test_public_aggregate_csv_has_no_per_run_data_or_non_numeric_values(self):
        csv_bytes = BENCH.aggregate_csv_bytes({
            "baseline": {"runs": 3, "successful_runs": 2, "total_seconds_median": 12.5,
                         "output_tokens_median": "private",
                         "error": "private error", "video_basename": "private input"},
        })
        self.assertIn(b"baseline,3,2,12.5", csv_bytes)
        self.assertNotIn(b"private", csv_bytes)
        self.assertNotIn(b"video_basename", csv_bytes)
        self.assertNotIn(b"error", csv_bytes)

    def test_github_auth_is_not_in_process_arguments(self):
        import json
        import os
        import subprocess

        def fake_run(argv, *, input, capture_output, timeout, pass_fds=()):
            self.assertNotIn("test-token", " ".join(argv))
            self.assertNotIn("--location", argv)
            self.assertEqual(input, b"Authorization: Bearer test-token\n")
            if pass_fds:
                self.assertIn(f"@/dev/fd/{pass_fds[0]}", argv)
                self.assertEqual(json.loads(os.read(pass_fds[0], 1024)), {"text": "тест"})
            return subprocess.CompletedProcess(argv, 0, b'{}\n__HTTP_STATUS__200', b"")

        with mock.patch.object(BENCH.subprocess, "run", side_effect=fake_run) as run:
            self.assertEqual(BENCH.gh_request("GET", "https://api.github.com/", "test-token"), (200, {}))
            self.assertEqual(BENCH.gh_request("PUT", "https://api.github.com/", "test-token", {"text": "тест"}), (200, {}))
        self.assertEqual(run.call_count, 2)

    def test_benchmark_requires_explicit_inputs_and_upload_is_opt_in(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("/Users/", source)
        self.assertNotIn("VIDEO_DEFAULT = Path(", source)
        self.assertIn("if not args.input_json and args.video is None:", source)
        self.assertIn("args.input_json.name", source)
        self.assertIn('ap.add_argument("--upload", action="store_true"', source)
        self.assertIn('ap.add_argument("--upload-outputs", action="store_true"', source)
        self.assertIn("if args.upload:", source)
        self.assertIn("if args.upload_outputs:", source)


if __name__ == "__main__":
    unittest.main()
