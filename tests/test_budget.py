"""在没有真实 API 的情况下验证预算、失败熔断和提问保留。"""
import os
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from pydantic_ai.exceptions import ModelHTTPError, UsageLimitExceeded
from pydantic_ai.messages import ModelRequest, ModelResponse, UserPromptPart, ToolCallPart, ToolReturnPart

from settings import context_window

with patch.dict(os.environ, API_KEY="offline-test"):
    from agent.context_budget import fit
    from agent.file_state import ReadFileState
    from agent.resilience import TurnGuard, explain, retry_delay


class BudgetTests(unittest.TestCase):
    def test_pressure_does_not_destroy_request_or_archive(self):
        raw = "x" * 20000
        msgs = [
            ModelRequest([UserPromptPart("请只调查")]),
            ModelResponse([ToolCallPart("read_file", {"path": "demo"}, "id-1")]),
            ModelRequest([ToolReturnPart("read_file", raw, "id-1")]),
        ]
        state = ReadFileState()
        state.record("demo", raw, version=(1, b"v"))
        reduced = fit(msgs, 4096, reads=state)
        self.assertEqual(reduced[0].parts[0].content, "请只调查")
        self.assertEqual(reduced[2].parts[0].tool_call_id, "id-1")
        self.assertIn("压缩", reduced[2].parts[0].content)
        self.assertIsNone(state.get("demo"))
        self.assertEqual(msgs[2].parts[0].content, raw)

    def test_summary_reserves_its_actual_output_budget(self):
        with patch.dict(os.environ, CODING_AGENT_OUTPUT_RESERVE="10"):
            msgs = [ModelRequest([UserPromptPart("a" * 7000)])]
            self.assertEqual(fit(msgs, 4096), msgs)
            with self.assertRaises(UsageLimitExceeded):
                fit(msgs, 4096, reserve=1024)

    def test_excess_user_message_is_never_silently_truncated(self):
        with self.assertRaises(UsageLimitExceeded):
            fit([ModelRequest([UserPromptPart("甲" * 10000)])], 4096)

    def test_failure_breaker_and_cycle(self):
        guard = TurnGuard()
        with patch.dict(os.environ, CODING_AGENT_TOOL_FAILURES="2", CODING_AGENT_REPEAT_LIMIT="3"):
            for i in range(2):
                guard.entering("write_file", {"path": str(i)})
                guard.completed("错误：没有权限")
            with self.assertRaises(UsageLimitExceeded):
                guard.entering("write_file", {"path": "c"})
            guard = TurnGuard()
            with self.assertRaises(UsageLimitExceeded):
                for name in ["A", "B"] * 3:
                    guard.entering(name, {})

    def test_profile_when_no_configuration(self):
        with patch.dict(os.environ, clear=True):
            self.assertEqual(context_window(SimpleNamespace(
                model_name="demo", profile={"context_window": 65536},
            )), 65536)

    def test_per_model_configuration(self):
        with patch.dict(os.environ, CODING_AGENT_CONTEXT_WINDOW_DEMO_V1="8192",
                        CODING_AGENT_CONTEXT_WINDOW="16000"):
            self.assertEqual(context_window("demo-v1"), 8192)
            self.assertEqual(context_window("other"), 16000)

    def test_quota_never_retries_or_echoes_body(self):
        error = ModelHTTPError(429, "offline", body={"error": "insufficient_quota", "internal": "private"})
        self.assertIsNone(retry_delay(error, 1))
        self.assertIn("余额", explain(error))
        self.assertNotIn("private", explain(error))
        self.assertIsNone(retry_delay(ModelHTTPError(503, "test", retry_after=720), 1))
        self.assertIsNone(retry_delay(ModelHTTPError(503, "test", in_stream=True), 1))
