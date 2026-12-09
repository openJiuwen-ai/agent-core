"""Dependency-free behavioral checks for bounded provider diagnostics."""
import copy
import importlib.util
import logging
from pathlib import Path
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "diagnostic_candidate", Path(__file__).resolve().parents[5]
    / "openjiuwen/core/foundation/llm/utils/request_sanitizer.py")
candidate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(candidate)


class EmptyContentDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        candidate._SEEN.clear()
        self.identity = patch.object(candidate, "_execution_identity", return_value=("session", "member"))
        self.identity.start()
        self.addCleanup(self.identity.stop)

    def test_request_summary_tool_ids_and_immutable_history(self):
        source = {"messages": [{"role": "tool", "tool_call_id": f"call{i}", "content": None}
                               for i in range(15)]}
        original = copy.deepcopy(source)
        with self.assertLogs(candidate._logger, logging.WARNING) as logs:
            candidate.sanitize_message_content(source)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("new_count=15", logs.output[0])
        self.assertIn('"tool_call_id": "call0"', logs.output[0])
        self.assertIn("details_truncated=True", logs.output[0])
        self.assertEqual(source, original)

    def test_replay_suppressed_context_isolation_and_periodic_counts(self):
        source = {"messages": [{"role": "tool", "tool_call_id": "call1", "content": None}]}
        with patch.object(candidate.time, "monotonic", return_value=0):
            candidate.sanitize_message_content(source)
        with self.assertNoLogs(candidate._logger, logging.WARNING):
            with patch.object(candidate.time, "monotonic", return_value=1):
                candidate.sanitize_message_content(source)
        with self.assertLogs(candidate._logger, logging.INFO) as logs:
            with patch.object(candidate.time, "monotonic", return_value=61):
                candidate.sanitize_message_content(source)
        self.assertIn("repeated_count=2", logs.output[0])
        with patch.object(candidate, "_execution_identity", return_value=("other", "member")):
            with self.assertLogs(candidate._logger, logging.WARNING):
                candidate.sanitize_message_content(source)

    def test_debug_block_position_nested_id_and_no_body(self):
        source = {"messages": [{"role": "user", "content": [{"type": "tool_result",
            "tool_use_id": "nested_call", "content": [{"type": "text", "text": ""},
            {"type": "text", "text": "PRIVATE_SENTINEL"}]}]}]}
        with self.assertLogs(candidate._logger, logging.DEBUG) as logs:
            candidate.sanitize_message_content(source)
        text = "\n".join(logs.output)
        self.assertIn("nested_call", text)
        self.assertIn("tool_result.content[0]", text)
        self.assertNotIn("PRIVATE_SENTINEL", text)
        self.assertFalse(any("WARNING" in line for line in logs.output))

    def test_cache_bound_expiry_and_no_shared_default_scope(self):
        with patch.object(candidate, "_MAX_SEEN", 2):
            with patch.object(candidate.time, "monotonic", return_value=0):
                for i in range(3):
                    candidate.sanitize_message_content({"messages": [{"role": "tool", "tool_call_id": str(i)}]})
            self.assertEqual(len(candidate._SEEN), 2)
            with patch.object(candidate.time, "monotonic", return_value=301):
                candidate.sanitize_message_content({"messages": [{"role": "tool", "tool_call_id": "new"}]})
            self.assertEqual(len(candidate._SEEN), 1)
        with patch.object(candidate, "_execution_identity", return_value=None):
            with self.assertLogs(candidate._logger, logging.WARNING) as logs:
                for _ in range(2):
                    candidate.sanitize_message_content({"messages": [{"role": "assistant"}]})
            self.assertEqual(len(logs.output), 2)

    def test_tool_id_survives_history_shift_and_is_log_safe(self):
        item = {"role": "tool", "tool_call_id": "call\nforged", "content": None}
        with self.assertLogs(candidate._logger, logging.WARNING) as logs:
            candidate.sanitize_message_content({"messages": [item]})
        self.assertIn("call\\nforged", logs.output[0])
        self.assertNotIn("call\nforged", logs.output[0])
        with self.assertNoLogs(candidate._logger, logging.WARNING):
            candidate.sanitize_message_content({"messages": [{"role": "user", "content": "ok"}, item]})

    def test_nested_passes_produce_one_warning_and_success_is_debug(self):
        @candidate.diagnostic_request
        def request():
            candidate.normalize_model_messages([{"role": "assistant"}])
            return candidate.sanitize_message_content({"input": [
                {"type": "function_call_output", "call_id": "response_call", "output": None}]})
        with self.assertLogs(candidate._logger, logging.WARNING) as logs:
            request()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("new_count=2", logs.output[0])
        self.assertIn("response_call", logs.output[0])
        with self.assertLogs(candidate._logger, logging.DEBUG) as logs:
            candidate.sanitize_message_content({"messages": [
                {"role": "tool", "tool_call_id": "success", "is_error": False}]})
        self.assertTrue(all("DEBUG" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
