"""用离线模型调用真实工具，在临时项目内回退文件和会话。"""
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import DummyInput
from prompt_toolkit.output import DummyOutput
from pydantic_ai import models
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import permissions
    import session
    import tasks_store
    from memory import recall, store


class RewindFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "projects"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(patch.object(permissions, "prompt_approval", return_value="once"))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.pick = self.enterContext(patch("ui.commands.pick_checkpoint"))
        self.channel = self.enterContext(patch("ui.commands.pick_channel"))
        self.state = main.SessionState()
        self.config = Path("config.py")
        self.config.write_bytes(b"PORT = 8000\r\n")
        self.new_file = Path("notes.txt")
        self.write = ("write_file", {"path": "notes.txt", "content": "说明"})

    async def ask(self, prompt, *tools, fail=False):
        """首个响应请求执行指定的工具，下一次请求返回答案或模拟服务中断。"""
        pending = [
            DeltaToolCall(name, json.dumps(args), tool_call_id=f"{len(self.state.history)}-{i}")
            for i, (name, args) in enumerate(tools)
        ]

        async def stream(messages, info):
            if pending:
                yield dict(enumerate(pending))
                pending.clear()
            elif fail:
                raise ModelHTTPError(400, "offline")
            else:
                yield "完成"

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop(prompt, self.state)

    async def rewind(self, channel, index=-1):
        self.pick.return_value = self.state.file_history.checkpoints[index] if index is not None else None
        self.channel.return_value = channel
        self.assertEqual(await main.handle_command("/rewind", self.state), "continue")

    async def test_both_after_resume_restores_before_mentions_and_recall(self):
        state = self.state
        sid = state.session_id
        store.ensure_memory_dir()
        (store.memory_dir() / "old.md").write_text("旧记忆", encoding="utf-8")
        select = self.enterContext(patch.object(recall, "_select", return_value=["old.md"]))
        await self.ask("介绍已有配置")
        history = list(state.history)
        tokens = state.input_tokens, state.output_tokens

        (store.memory_dir() / "next.md").write_text("另一条记忆", encoding="utf-8")
        select.return_value = ["next.md"]
        saved = store.memory_dir() / "saved.md"
        prompt = "修改 @config.py 并创建说明"
        await self.ask(
            prompt,
            ("edit_file", {"path": "config.py", "old_string": "8000", "new_string": "9000"}),
            self.write,
            ("write_file", {"path": str(saved), "content": "项目约定"}),
            ("task_create", {"subject": "验证端口", "description": "运行测试"}),
        )
        self.assertEqual(self.config.read_bytes(), b"PORT = 9000\r\n")
        self.assertTrue(self.new_file.exists())
        self.assertEqual(saved.read_text(encoding="utf-8"), "项目约定")
        self.assertNotIn(str(saved.resolve()), state.file_history.versions)
        await main.handle_command("/new", state)
        self.assertFalse(state.file_history.checkpoints)
        with patch("ui.commands.questionary.select") as select_session:
            select_session.return_value.ask_async = AsyncMock(return_value=sid)
            await main.handle_command("/resume", state)
        self.assertEqual(state.surfaced_memories, {"old.md", "next.md"})
        first, second = state.file_history.checkpoints
        self.assertEqual((second.history_index, second.prompt), (len(history), prompt))

        await self.rewind("both")
        self.assertEqual(self.config.read_bytes(), b"PORT = 8000\r\n")
        self.assertFalse(self.new_file.exists())
        self.assertEqual(state.history, history)
        self.assertEqual(session.load_history(sid), history)
        self.assertEqual(state.file_history.checkpoints, [first])
        self.assertEqual(state.pending_input, prompt)
        self.assertEqual((state.input_tokens, state.output_tokens), tokens)
        self.assertEqual(state.surfaced_memories, {"old.md"})
        self.assertEqual(saved.read_text(encoding="utf-8"), "项目约定")
        # 本轮新建的任务随对话回退。独立存储的长期记忆仍保留。
        self.assertIsNone(state.tasks_store.get("1"))
        self.assertEqual(tasks_store.TasksStore(sid).list(), [])

    async def test_code_only_keeps_conversation_and_checkpoints(self):
        await self.ask("创建说明", self.write)
        await self.ask("改写 @notes.txt", ("write_file", {"path": "notes.txt", "content": "新版"}))
        self.assertEqual(self.new_file.read_text(encoding="utf-8"), "新版")
        state = self.state
        history = list(state.history)
        calls = list(state.last_api_calls)
        await self.rewind("code")
        self.assertEqual(self.new_file.read_text(encoding="utf-8"), "说明")
        self.assertEqual(session.load_history(state.session_id), history)
        self.assertEqual(state.history, history)
        self.assertEqual(state.last_api_calls, calls)
        self.assertEqual(len(state.file_history.checkpoints), 2)
        self.assertIsNone(state.read_file_state.get("notes.txt"))
        self.assertFalse(state.pending_input)

    async def test_conversation_only_refills_input_then_allows_a_fresh_turn(self):
        state = self.state
        await self.ask("创建说明", self.write)
        await self.rewind("conversation")
        self.assertTrue(self.new_file.exists())
        self.assertEqual(state.history, [])
        self.assertEqual((state.input_tokens, state.output_tokens), (0, 0))
        self.assertFalse(state.last_api_calls)
        self.assertFalse(state.file_history.checkpoints)
        self.assertIsNone(state.read_file_state.get("notes.txt"))
        with create_app_session(input=DummyInput(), output=DummyOutput()):
            repl = main.Repl(state)
            repl._finished(None)
            self.assertEqual(repl._buffer.text, "创建说明")
            self.assertEqual(repl._buffer.cursor_position, len("创建说明"))
            self.assertFalse(state.pending_input)
        await self.ask("重新提问")
        self.assertEqual(session.load_history(state.session_id), state.history)
        self.assertEqual(session.first_prompt(session.session_file(state.session_id)), "重新提问")

    async def test_cancel_at_either_menu_keeps_reads_files_and_history(self):
        await self.ask("创建说明", self.write)
        state = self.state
        reads = state.read_file_state
        history = list(state.history)
        await self.rewind(None, index=None)
        self.channel.assert_not_awaited()
        await self.rewind(None)
        self.channel.assert_awaited_once()
        self.assertIs(state.read_file_state, reads)
        self.assertEqual(state.history, history)
        self.assertEqual(session.load_history(state.session_id), history)
        self.assertEqual(len(state.file_history.checkpoints), 1)
        self.assertTrue(self.new_file.exists())
        self.assertFalse(state.pending_input)

    async def test_external_write_during_confirmation_preserves_file_and_chat(self):
        await self.ask("创建说明", self.write)
        state = self.state
        history = list(state.history)

        async def confirm(cp, plan, *, conversation_available):
            self.assertTrue(conversation_available)
            # 用户停留在确认菜单时，另一个编辑器刚刚保存了同一个文件。
            self.new_file.write_text("外部修改", encoding="utf-8")
            return "both"

        self.channel.side_effect = confirm
        await self.rewind("both")
        self.assertEqual(self.new_file.read_text(encoding="utf-8"), "外部修改")
        self.assertEqual(state.history, history)
        self.assertEqual(session.load_history(state.session_id), history)
        self.assertEqual(len(state.file_history.checkpoints), 1)

    async def test_failed_model_call_after_write_still_allows_undo(self):
        with self.assertRaises(ModelHTTPError):
            await self.ask("创建说明", self.write, fail=True)
        self.assertTrue(self.new_file.exists())
        self.assertFalse(self.state.history)
        await self.rewind("code")
        self.assertFalse(self.new_file.exists())

    async def test_checkpoint_save_failure_restores_truncated_chat(self):
        await self.ask("保留的提问")
        await self.ask("准备撤回的提问")
        state = self.state
        history = list(state.history)
        with patch.object(state.file_history, "_save", side_effect=OSError):
            await self.rewind("conversation")
        self.assertEqual(session.load_history(state.session_id), history)
        self.assertEqual(state.history, history)
        self.assertEqual(len(state.file_history.checkpoints), 2)
        self.assertFalse(state.pending_input)

    async def test_both_keeps_files_if_another_terminal_extended_history(self):
        await self.ask("创建说明", self.write)
        state = self.state
        session.append_messages(state.session_id, state.history)
        before = session.session_file(state.session_id).read_bytes()
        await self.rewind("both")
        self.assertEqual(self.new_file.read_text(encoding="utf-8"), "说明")
        self.assertEqual(session.session_file(state.session_id).read_bytes(), before)
        self.assertEqual(len(state.file_history.checkpoints), 1)
        self.assertFalse(state.pending_input)
