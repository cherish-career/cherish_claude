"""用真实临时文件检查 @ 引用进入模型请求、编辑工具和会话历史的完整过程。"""
import asyncio
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from pydantic_ai import models
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import permissions
    import session


class MentionFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "history"))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.approve = self.enterContext(patch("permissions.prompt_approval", return_value="once"))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.config = root.resolve() / "config.py"
        self.config.write_bytes(b"PORT = 8000\r\nDEBUG = False\r\n")
        self.state = main.SessionState()

    async def ask(self, prompt, *responses):
        requests = []

        async def stream(messages, info):
            response = responses[len(requests)]
            requests.append([part for msg in messages for part in msg.parts])
            if isinstance(response, (Exception, asyncio.CancelledError)):
                raise response
            yield response

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop(prompt, self.state)
        return requests

    async def test_first_request_includes_file_and_history_round_trips(self):
        prompt = "说明 @config.py 和 @config.py"
        first, = await self.ask(prompt, "端口是 8000")
        self.assertEqual([p.part_kind for p in first], ["user-prompt", "tool-call", "tool-return"])
        user, call, result = first
        self.assertEqual(user.content, prompt)
        self.assertEqual(call.tool_name, "read_file")
        self.assertEqual(result.tool_name, "read_file")
        self.assertTrue(call.tool_call_id)
        self.assertEqual(call.tool_call_id, result.tool_call_id)
        self.assertEqual(Path(call.args_as_dict()["path"]).resolve(), self.config)
        self.assertEqual(result.content, "1\tPORT = 8000\n2\tDEBUG = False")
        self.assertIsNotNone(self.state.read_file_state.get(str(self.config)))
        self.approve.assert_not_awaited()

        sid = self.state.session_id
        path = session.session_file(sid)
        self.assertEqual(session.first_prompt(path), prompt)
        self.assertEqual(len(session.load_history(sid)), 4)
        self.state.history = session.load_history(sid)
        followup, = await self.ask("端口是多少？", "8000")
        self.assertEqual(sum(p.part_kind == "tool-call" for p in followup), 1)
        self.assertEqual(followup[-1].content, "端口是多少？")
        self.assertEqual(len(self.state.history), 6)
        self.assertEqual(session.load_history(sid), self.state.history)

    async def test_mention_allows_direct_edit_but_still_requires_approval(self):
        args = {"path": "config.py", "old_string": "8000", "new_string": "9000"}
        edit = DeltaToolCall("edit_file", json.dumps(args), tool_call_id="edit")
        first, second = await self.ask("把 @config.py 的端口改成 9000", {0: edit}, "修改完成")
        self.assertEqual(first[-1].tool_name, "read_file")
        self.assertEqual([p.tool_name for p in second if p.part_kind == "tool-call"], ["read_file", "edit_file"])
        self.approve.assert_awaited_once_with("edit_file", args | {"replace_all": False})
        self.assertEqual(self.config.read_bytes(), b"PORT = 9000\r\nDEBUG = False\r\n")
        self.assertEqual(session.load_history(self.state.session_id), self.state.history)

    async def test_resume_replays_old_content_and_new_mentions_read_each_file_once(self):
        await self.ask("说明 @config.py", "旧配置")
        sid = self.state.session_id
        self.config.write_bytes(b"PORT = 9000")
        Path("更新 说明.txt").write_text("新版本", encoding="utf-8")

        with patch("ui.commands.questionary.select") as select, main.console.capture() as replay:
            select.return_value.ask_async = AsyncMock(return_value=sid)
            await main.handle_command("/resume", self.state)
        self.assertEqual(replay.get().count("PORT = 8000"), 1)
        self.assertIsNone(self.state.read_file_state.get(str(self.config)))

        with main.console.capture() as output:
            request, = await self.ask('比较 @config.py @"更新 说明.txt" @./config.py', "已比较")
        results = [p for p in request if p.part_kind == "tool-return"]
        self.assertEqual([p.content for p in results], [
            "1\tPORT = 8000\n2\tDEBUG = False", "1\tPORT = 9000", "1\t新版本",
        ])
        self.assertEqual(len({p.tool_call_id for p in results}), 3)
        self.assertNotIn("PORT = 8000", output.get())
        self.assertEqual(output.get().count("PORT = 9000"), 1)
        self.assertEqual(output.get().count("新版本"), 1)
        self.assertEqual(len(self.state.history), 10)
        self.assertEqual(session.load_history(sid), self.state.history)

    async def test_failed_or_cancelled_mention_does_not_leave_partial_history(self):
        path = session.session_file(self.state.session_id)
        with self.assertRaises(ModelHTTPError):
            await self.ask("说明 @config.py", ModelHTTPError(401, "offline"))
        self.assertFalse(path.exists())
        self.assertEqual(self.state.history, [])
        self.assertIsNone(self.state.read_file_state.get(str(self.config)))

        await self.ask("你好", "你好")
        saved = path.read_bytes()
        with self.assertRaises(asyncio.CancelledError):
            await self.ask("说明 @config.py", asyncio.CancelledError())
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(self.state.history, session.load_history(self.state.session_id))
        self.assertIsNone(self.state.read_file_state.get(str(self.config)))
