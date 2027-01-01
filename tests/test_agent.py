"""离线测试真正的 Agent 循环，模型响应由本地异步生成器提供。"""
import asyncio
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

from pydantic_ai import models
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, UnexpectedModelBehavior
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import permissions


class AgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch("session.STORAGE_ROOT", root))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.config = root / "config.py"
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.sleep = self.enterContext(patch("agent.hooks.sleep"))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.requests = []

    async def ask(self, *responses):
        """每个元组模拟一次请求，按顺序产生文本、工具调用或异常。"""
        self.requests.clear()

        async def stream(messages, info):
            self.assertEqual(info.model_settings["max_retries"], 0)
            self.requests.append(messages[-1].parts)
            for item in responses[len(self.requests) - 1]:
                if isinstance(item, (Exception, asyncio.CancelledError)):
                    raise item
                yield item

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop("测试", self.state)

    async def test_retry_then_stream(self):
        await self.ask((ModelHTTPError(503, "offline"),), ("你好", " 世界", "\n第二行"))
        self.assertEqual(len(self.requests), 2)
        self.sleep.assert_awaited_once_with(1)
        self.assertEqual(self.output.getvalue().count("你好"), 1)
        self.assertEqual(self.output.getvalue().count("你好 世界\n第二行"), 1)
        self.assertEqual(len(self.state.history), 2)
        self.assertEqual(main.session.load_history(self.state.session_id), self.state.history)
        self.assertEqual(self.state.history[-1].parts[0].content, "你好 世界\n第二行")
        self.assertEqual(len(self.state.last_api_calls), 1)
        self.assertEqual(self.state.last_api_calls[0].attempts, 2)
        self.assertEqual(self.state.last_api_calls[0].parts_kinds, ["text"])
        self.assertGreater(self.state.output_tokens, 0)

    async def test_retry_limit(self):
        failures = [(ModelHTTPError(503, "offline"),) for _ in range(4)]
        with self.assertRaises(ModelHTTPError):
            await self.ask(*failures)
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(self.sleep.await_count, 3)
        for expected, (args, _) in zip((1, 2, 4), self.sleep.await_args_list):
            self.assertTrue(expected <= args[0] <= 1.25 * expected)
        self.assertEqual(self.state.history, [])
        self.assertFalse(main.session.session_file(self.state.session_id).exists())

    async def test_connection_failure_then_repeated_words(self):
        await self.ask((ModelAPIError("offline", "连接失败"),), ("好", "好", "学习"))
        self.sleep.assert_awaited_once_with(1)
        self.assertIn("好好学习", self.output.getvalue())

    async def test_first_chunk_printed_before_stream_finishes(self):
        async def stream(messages, info):
            yield "开头"
            self.assertIn("开头", self.output.getvalue())
            yield "结尾"

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop("测试", self.state)
        self.assertIn("开头结尾", self.output.getvalue())

    async def test_client_errors_do_not_retry(self):
        for status in (401, 403):
            with self.subTest(status=status):
                with self.assertRaises(ModelHTTPError):
                    await self.ask((ModelHTTPError(status, "offline"),))
                self.assertEqual(len(self.requests), 1)
                self.sleep.assert_not_awaited()

    async def test_partial_reply_is_visible_but_not_replayed(self):
        await self.ask(("上轮已完成",))
        saved_history = list(self.state.history)
        with self.assertRaises(ModelHTTPError):
            await self.ask(("已输出的前半句", ModelHTTPError(503, "offline")))
        self.assertEqual(self.output.getvalue().count("已输出的前半句"), 1)
        self.assertEqual(len(self.requests), 1)
        self.sleep.assert_not_awaited()
        self.assertEqual(self.state.history, saved_history)
        self.assertEqual(main.session.load_history(self.state.session_id), saved_history)

    async def test_missing_file_requests_a_correction(self):
        tool = DeltaToolCall("read_file", '{"path":"missing.txt"}', tool_call_id="read-1")
        with patch("agent.tools.file.read_versioned", side_effect=FileNotFoundError):
            await self.ask(({0: tool},), ("请确认路径",))
        self.assertEqual(self.requests[1][0].outcome, "retried")
        self.assertIn("tool_retry", self.output.getvalue())
        self.assertEqual(self.output.getvalue().count("● assistant"), 1)
        self.assertEqual(len(self.state.history), 4)
        self.assertEqual(len(self.state.last_api_calls), 2)
        self.sleep.assert_not_awaited()

    async def test_read_edit_verify(self):
        """模拟三次工具请求，保留权限、依赖注入、文件读写和消息存储的真实调用。"""
        self.config.write_bytes(b"PORT = 8000\r\nDEBUG = False\r\n")
        path = str(self.config)
        read = json.dumps({"path": path})
        edit = json.dumps({"path": path, "old_string": "PORT = 8000", "new_string": "PORT = 9000"})
        with patch("permissions.prompt_approval", return_value="once") as approve:
            await self.ask(
                ({0: DeltaToolCall("read_file", read, tool_call_id="read")},),
                ({0: DeltaToolCall("edit_file", edit, tool_call_id="edit")},),
                ({0: DeltaToolCall("read_file", read, tool_call_id="verify")},),
                ("9000",),
            )
        approve.assert_awaited_once_with("edit_file", json.loads(edit) | {"replace_all": False})
        self.assertEqual(self.requests[1][0].content, "1\tPORT = 8000\n2\tDEBUG = False")
        self.assertIn("1\tPORT = 9000", self.requests[3][0].content)
        self.assertIn("- PORT = 8000", self.output.getvalue())
        self.assertIn("+ PORT = 9000", self.output.getvalue())
        self.assertEqual(self.config.read_bytes(), b"PORT = 9000\r\nDEBUG = False\r\n")
        self.assertEqual(len(self.state.history), 8)
        self.assertIn("PORT = 9000", self.state.read_file_state.get(path)["content"])
        self.assertEqual(main.session.load_history(self.state.session_id), self.state.history)

    async def test_file_changed_during_approval(self):
        self.config.write_bytes(b"PORT = 8000")
        path = str(self.config)
        read = json.dumps({"path": path})
        edit = json.dumps({"path": path, "old_string": "8000", "new_string": "9000"})

        async def approve(name, args):
            self.config.write_bytes(b"PORT = 8000\nDEBUG = True")
            return "once"

        with patch("permissions.prompt_approval", side_effect=approve):
            await self.ask(
                ({0: DeltaToolCall("read_file", read, tool_call_id="read")},),
                ({0: DeltaToolCall("edit_file", edit, tool_call_id="edit")},),
                ("文件发生变化",),
            )
        # 第三次请求可能还附带外部改动提醒，按类型定位真正的工具反馈。
        feedback, = [part for part in self.requests[2] if part.part_kind == "tool-return"]
        self.assertEqual(feedback.outcome, "retried")
        self.assertIn("read_file", feedback.content)
        self.assertEqual(self.config.read_bytes(), b"PORT = 8000\nDEBUG = True")
        self.sleep.assert_not_awaited()

    async def test_interrupted_read_does_not_hide_the_next_read(self):
        self.config.write_bytes(b"PORT = 8000")
        path = str(self.config)
        read = DeltaToolCall("read_file", json.dumps({"path": path}), tool_call_id="read")
        for failure in (ModelHTTPError(401, "offline"), asyncio.CancelledError()):
            with self.subTest(failure=type(failure).__name__):
                self.state = main.SessionState()
                with self.assertRaises(type(failure)):
                    await self.ask(({0: read},), (failure,))
                self.assertEqual(self.state.history, [])
                self.assertIsNone(self.state.read_file_state.get(path))
                await self.ask(({0: read},), ("完成",))
                self.assertEqual(self.requests[1][0].content, "1\tPORT = 8000")

    async def test_failed_correction_stops_at_tool_retry_limit(self):
        first = DeltaToolCall("read_file", '{"path":"a.txt"}', tool_call_id="read-1")
        second = DeltaToolCall("read_file", '{"path":"b.txt"}', tool_call_id="read-2")
        with patch("agent.tools.file.read_versioned", side_effect=FileNotFoundError):
            with self.assertRaises(UnexpectedModelBehavior):
                await self.ask(({0: first},), ({0: second},))
        self.assertEqual(len(self.requests), 2)

    async def test_unexpected_tool_error_reaches_model(self):
        tool = DeltaToolCall("read_file", '{"path":"test.txt"}', tool_call_id="read-1")
        with patch("agent.tools.file.read_page", side_effect=ValueError("模拟异常")):
            await self.ask(({0: tool},), ("文件读取失败",))
        self.assertIn("ValueError", self.requests[1][0].content)
        self.assertIn("模拟异常", self.requests[1][0].content)
        self.assertEqual(self.state.history[-1].parts[0].content, "文件读取失败")

    async def test_limit_respects_server_delay(self):
        await self.ask((ModelHTTPError(429, "offline", headers={"retry-after": "7"}),), ("可用",))
        self.sleep.assert_awaited_once_with(7)

    async def test_repeated_tools_stop(self):
        from pydantic_ai.exceptions import UsageLimitExceeded
        steps = [({0: DeltaToolCall("task_list", "{}", tool_call_id=f"call-{i}")},) for i in range(4)]
        with patch.dict(os.environ, CODING_AGENT_REPEAT_LIMIT="3"), self.assertRaises(UsageLimitExceeded):
            await self.ask(*steps)
        self.assertEqual(len(self.requests), 3)
        self.assertIsNone(self.state.live_run)
