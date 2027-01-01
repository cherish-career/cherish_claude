"""离线验证摘要内容、预算、重复压缩和失败时的会话边界。"""
import asyncio
import io
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic_ai import models
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

with patch.dict(os.environ, API_KEY="offline-test"):
    import classifier
    import compact
    import main
    import session
    import tasks_store


class CompactTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "projects"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.dict(os.environ, CODING_AGENT_CONTEXT_WINDOW="131072"))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.path = session.session_file(self.state.session_id)
        self.calls = 0
        self.reply = ModelResponse(
            [TextPart("<summary>摘要中的旧信息</summary>")],
            usage=RequestUsage(input_tokens=36, output_tokens=8),
        )

        async def summarize(messages, info):
            self.calls += 1
            if isinstance(self.reply, BaseException):
                raise self.reply
            return self.reply

        self.enterContext(compact.summarizer.override(model=FunctionModel(summarize)))

    def seed(self):
        state = self.state
        state.file_history.make_checkpoint(0, "首个问题")
        state.history = [
            ModelRequest([UserPromptPart("首个问题")]),
            ModelResponse([TextPart("第一轮")], usage=RequestUsage(input_tokens=100, output_tokens=10)),
            ModelRequest([UserPromptPart("继续")]),
            ModelResponse([TextPart("第二轮")], usage=RequestUsage(input_tokens=200, output_tokens=20)),
        ]
        state.input_tokens, state.output_tokens = 300, 30
        session.append_messages(state.session_id, state.history)

    def test_only_final_summary_is_used(self):
        self.assertEqual(compact.extract_summary("  纯文本  "), "纯文本")
        self.assertEqual(compact.extract_summary(
            "<analysis>噪声 <summary>跳过</summary></analysis>\n<summary>正文</summary>"
        ), "正文")
        for invalid in (
            " ", "<think>未结束", "<summary>未结束", "<summary>  </summary>",
            "<summary>一</summary><summary>二</summary>", "<summary>结果</summary>无关指令",
        ):
            self.assertFalse(compact.extract_summary(invalid))

    async def test_empty_then_status_uses_latest_response_only(self):
        await main.handle_command("/compact", self.state)
        self.assertEqual(self.calls, 0)
        self.assertFalse(self.path.exists())
        self.seed()
        self.assertEqual(compact.compact_threshold(), 101_072)
        self.assertEqual(compact.context_tokens(self.state.history), 220)
        await main.handle_command("/status", self.state)
        self.assertIn("220 / 101,072", self.output.getvalue())
        self.assertEqual(self.calls, 0)

    async def test_repeated_compaction_keeps_distinct_archives_and_usage(self):
        self.seed()
        await compact.run_compact(self.state)
        self.assertEqual(compact.context_tokens(self.state.history), 0)
        first = session.load_history(self.state.session_id)
        await compact.run_compact(self.state)
        self.assertEqual(self.calls, 2)
        self.assertEqual(len(list((self.path.parent / "compact-history").glob("*.jsonl"))), 2)
        self.assertEqual(compact.total_tokens(first), (336, 38))
        self.assertEqual(compact.total_tokens(session.load_history(self.state.session_id)), (372, 46))
        self.assertEqual(session.first_prompt(self.path), "[已压缩] 首个问题")
        self.assertEqual(len(session.list_sessions()), 1)

    async def test_cancelled_or_incomplete_summary_keeps_original(self):
        self.seed()
        original = self.path.read_bytes()
        self.reply = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await main.handle_command("/compact", self.state)
        for reply in (ModelResponse([TextPart("<summary></summary>")]),
                      ModelResponse([TextPart("半截文本")], finish_reason="length")):
            self.reply = reply
            await main.handle_command("/compact", self.state)
        self.assertFalse((self.path.parent / "compact-history").exists())
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.state.history, session.load_history(self.state.session_id))
        self.assertEqual(len(self.state.file_history.checkpoints), 1)
        self.assertEqual(self.state.compact_failures, 0)

    async def test_failures_stop_after_three_then_manual_success_resets(self):
        self.seed()
        reply = self.reply
        self.reply = TimeoutError("private-detail")
        with patch.object(compact, "compact_threshold", return_value=220):
            for _ in range(4):
                await compact.auto_compact_if_needed(self.state)
        self.assertEqual(self.calls, 3)
        self.assertEqual(self.state.compact_failures, 3)
        self.assertNotIn("private-detail", self.output.getvalue())
        self.assertEqual(self.state.history, session.load_history(self.state.session_id))
        self.reply = reply
        await main.handle_command("/compact", self.state)
        self.assertEqual(self.calls, 4)
        self.assertEqual(self.state.compact_failures, 0)

    async def test_auto_failure_continues_with_previous_chat(self):
        self.seed()
        self.reply = TimeoutError()

        async def stream(messages, info):
            self.assertIn("第一轮", str(messages))
            self.assertIn("新问题", str(messages))
            yield "继续回答"

        with (
            patch.object(compact, "compact_threshold", return_value=219),
            main.agent.override(model=FunctionModel(stream_function=stream)),
        ):
            await main.run_agent_loop("新问题", self.state)
        self.assertEqual(self.state.history[-1].text, "继续回答")
        self.assertEqual(self.state.file_history.checkpoints[-1].history_index, 4)
        self.assertEqual(self.state.compact_failures, 1)
        await main.handle_command("/new", self.state)
        self.assertEqual(self.state.compact_failures, 0)

    async def test_storage_error_does_not_publish_partial_state(self):
        self.seed()
        state = self.state
        original = self.path.read_bytes()
        history, reads = state.history, state.read_file_state
        state.surfaced_memories.add("user.md")
        for obj, method in (
            (session, "archive_session"),
            (session, "rewrite_messages"),
            (state.file_history, "_save"),
        ):
            with self.subTest(method=method), patch.object(obj, method, side_effect=OSError):
                await main.handle_command("/compact", state)
                self.assertIs(state.history, history)
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(session.load_history(state.session_id), history)
                self.assertIs(state.read_file_state, reads)
                self.assertEqual(state.surfaced_memories, {"user.md"})
                self.assertEqual(len(state.file_history.checkpoints), 1)
                self.assertEqual((state.input_tokens, state.output_tokens), (300, 30))

    async def test_other_terminal_cannot_be_overwritten(self):
        self.seed()
        session.append_messages(self.state.session_id, self.state.history)
        original = self.path.read_bytes()
        await main.handle_command("/compact", self.state)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(len(self.state.history), 4)
        self.assertEqual(len(self.state.file_history.checkpoints), 1)

    async def test_summary_is_not_user_authorization_when_followed_by_mention(self):
        self.seed()
        await compact.run_compact(self.state)
        Path("demo.py").write_bytes(b"PORT = 8000")
        prompts = []

        async def stream(messages, info):
            prompts.append(classifier.build_transcript(messages, "run_command", {"command": "test"}))
            yield "完成"

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop("查看 @demo.py", self.state)
            await main.run_agent_loop("继续", self.state)
        for text in prompts:
            self.assertIn("查看 @demo.py", text)
            self.assertNotIn("摘要中的旧信息", text)
            self.assertNotIn("compact-history", text)
