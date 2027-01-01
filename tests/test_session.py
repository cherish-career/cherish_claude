"""离线跑完整会话，所有历史只写入临时目录。"""
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from uuid import UUID

from pydantic_ai import models
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import permissions
    import session


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.path = root / "a.txt"
        self.path.write_text("文件内容", encoding="utf-8")
        self.enterContext(patch.object(session, "STORAGE_ROOT", root))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.select = self.enterContext(patch("ui.commands.questionary.select"))
        self.state = main.SessionState()

    async def ask(self, prompt):
        async def stream(messages, info):
            last = messages[-1].parts[-1]
            if last.part_kind == "user-prompt" and last.content == "读文件":
                args = json.dumps({"path": str(self.path)})
                yield {0: DeltaToolCall("read_file", args, tool_call_id=f"read-{len(messages)}")}
            else:
                yield "回答"
                yield prompt

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop(prompt, self.state)

    async def resume(self, sid):
        self.select.return_value.ask_async = AsyncMock(return_value=sid)
        self.assertEqual(await main.handle_command("/resume", self.state), "continue")
        self.select.return_value.ask_async.assert_awaited_once_with()
        self.select.reset_mock()

    async def test_append_only_new_messages_including_tools(self):
        sid = self.state.session_id
        path = session.session_file(sid)
        self.assertEqual(session.list_sessions(), [])
        await self.ask("读文件")
        original = path.read_bytes()
        self.assertEqual(len(original.splitlines()), 4)
        await self.ask("追问")
        self.assertTrue(path.read_bytes().startswith(original))
        history = session.load_history(sid)
        self.assertEqual(len(history), 6)
        self.assertEqual(history[2].parts[0].content, "1\t文件内容")
        self.assertEqual(history, self.state.history)
        self.assertEqual(session.first_prompt(path), "读文件")
        self.assertEqual([(i, p) for i, _, p in session.list_sessions()], [(sid, "读文件")])

    async def test_new_resume_and_continue(self):
        state = self.state
        await self.ask("读文件")
        await self.ask("第二次")
        old_reads = state.read_file_state
        self.assertIsNotNone(old_reads.get(str(self.path)))
        old = deepcopy(state)
        self.assertEqual(await main.handle_command("/new", state), "continue")
        self.assertIsNot(state.read_file_state, old_reads)
        self.assertIsNone(state.read_file_state.get(str(self.path)))
        self.assertNotEqual(UUID(state.session_id), UUID(old.session_id))
        self.assertEqual((state.history, state.last_api_calls), ([], []))
        self.assertEqual((state.input_tokens, state.output_tokens), (0, 0))
        await self.ask("读文件")
        other_reads = state.read_file_state
        self.assertIsNotNone(other_reads.get(str(self.path)))
        other = deepcopy(state)

        permissions.state.session_allowed.add("run_command")
        permissions.state.mode = permissions.ACCEPT_EDITS
        await self.resume(old.session_id)
        # 恢复消息记录不会恢复之前的文件快照。
        self.assertIsNot(state.read_file_state, other_reads)
        self.assertIsNot(state.read_file_state, old_reads)
        self.assertIsNone(state.read_file_state.get(str(self.path)))
        self.assertEqual(permissions.state.session_allowed, set())
        self.assertEqual(permissions.state.mode, permissions.ACCEPT_EDITS)
        self.assertEqual(state.session_id, old.session_id)
        self.assertEqual(state.history, old.history)
        self.assertEqual(state.input_tokens, old.input_tokens)
        self.assertEqual(state.output_tokens, old.output_tokens)
        self.assertEqual(state.last_api_calls, [])
        await self.ask("继续")
        self.assertEqual(len(state.history), len(old.history) + 2)
        self.assertEqual(session.load_history(old.session_id), state.history)
        self.assertEqual(session.load_history(other.session_id), other.history)

    async def test_cancel_or_corrupt_file_keeps_current_session(self):
        await self.ask("旧会话")
        sid = self.state.session_id
        await main.handle_command("/new", self.state)
        await self.ask("读文件")
        reads = self.state.read_file_state
        self.assertIsNotNone(reads.get(str(self.path)))
        original = deepcopy(self.state)
        original.read_file_state = reads
        permissions.state.session_allowed.add("write_file")
        await self.resume(None)
        self.assertIs(self.state.read_file_state, reads)
        self.assertIsNotNone(reads.get(str(self.path)))
        self.assertEqual(permissions.state.session_allowed, {"write_file"})
        self.assertEqual(self.state, original)
        with session.session_file(sid).open("a", encoding="utf-8") as f:
            f.write('{"kind":')
        with patch("ui.commands.questionary.confirm") as repair:
            repair.return_value.ask_async = AsyncMock(return_value=False)
            await self.resume(sid)
        self.assertIs(self.state.read_file_state, reads)
        self.assertIsNotNone(reads.get(str(self.path)))
        self.assertEqual(permissions.state.session_allowed, {"write_file"})
        self.assertEqual(self.state, original)

    async def test_same_name_under_different_chinese_paths(self):
        with patch("session.Path.cwd", return_value=Path("项目甲/demo")):
            await self.ask("你好\u2028第二行")
            self.assertEqual(session.load_history(self.state.session_id), self.state.history)
        with patch("session.Path.cwd", return_value=Path("项目乙/demo")):
            self.assertEqual(session.list_sessions(), [])

    async def test_list_skips_broken_header_and_sorts_by_modified_time(self):
        await self.ask("较早的问题")
        path = session.session_file(self.state.session_id)
        os.utime(path, (1000000000, 1000000000))
        await main.handle_command("/new", self.state)
        await self.ask("最近的问题")
        path.with_name("broken.jsonl").write_text("{", encoding="utf-8")
        self.assertEqual([p for _, _, p in session.list_sessions()], ["最近的问题", "较早的问题"])

    async def test_save_failure_keeps_memory(self):
        with patch("session.append_messages", side_effect=PermissionError):
            await self.ask("无法写入磁盘")
        self.assertEqual(len(self.state.history), 2)
        self.assertIn("仅保留在内存", self.output.getvalue())
