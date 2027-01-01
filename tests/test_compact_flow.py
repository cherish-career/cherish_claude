"""在临时项目里用两个离线模型验证压缩、会话恢复与回退。"""
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from pydantic_ai import models
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.usage import RequestUsage

with patch.dict(os.environ, API_KEY="offline-test"):
    import compact
    import main
    import permissions
    import session
    import tasks_store


SUMMARY = "已确认代号是蓝松47，下一步验证端口。"
OLD_REPLY = "仅旧回答出现的细节"


def contents(messages):
    return "\n".join(str(p.content) for m in messages for p in m.parts if hasattr(p, "content"))


class CompactFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "projects"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(patch.object(permissions, "prompt_approval", return_value="once"))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.requests = []
        self.summaries = []
        self.next_write = None

        async def stream(messages, info):
            self.requests.append(contents(messages))
            if self.next_write is not None:
                args, self.next_write = self.next_write, None
                call = DeltaToolCall(
                    "write_file", json.dumps(args), tool_call_id=f"write-{len(self.requests)}",
                )
                yield {0: call}
                return
            yield OLD_REPLY if len(self.requests) == 1 else "已验证"

        async def summarize(messages, info):
            self.summaries.append((contents(messages), info))
            return ModelResponse(
                [TextPart(f"<summary>{SUMMARY}</summary>")],
                usage=RequestUsage(input_tokens=120, output_tokens=25),
            )

        self.enterContext(main.agent.override(model=FunctionModel(stream_function=stream)))
        self.enterContext(compact.summarizer.override(model=FunctionModel(summarize)))

    async def write(self, prompt, path, content):
        self.next_write = {"path": path, "content": content}
        await main.run_agent_loop(prompt, self.state)
        self.assertEqual(Path(path).read_bytes(), content.encode("utf-8"))

    async def resume(self, sid):
        with patch("ui.commands.questionary.select") as select:
            select.return_value.ask_async = AsyncMock(return_value=sid)
            await main.handle_command("/resume", self.state)
        self.assertEqual(self.state.session_id, sid)

    async def rewind(self, prompt, channel):
        cp, = [cp for cp in self.state.file_history.checkpoints if cp.prompt == prompt]
        with (
            patch("ui.commands.pick_checkpoint", return_value=cp),
            patch("ui.commands.pick_channel", return_value=channel),
        ):
            await main.handle_command("/rewind", self.state)

    def assert_archive(self, cp, archive):
        self.assertEqual(cp.archive_name, archive.name)
        self.assertEqual(cp.archive_digest, sha256(archive.read_bytes()).hexdigest())

    def assert_current(self, cp):
        self.assertIsNone(cp.archive_name)
        self.assertIsNone(cp.archive_digest)

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 目录别名")
    async def test_short_project_path_preserves_reads_and_excludes_memory(self):
        import ctypes
        from memory import store

        project = Path.cwd() / "project with long name"
        project.mkdir()
        buf = ctypes.create_unicode_buffer(32768)
        count = ctypes.windll.kernel32.GetShortPathNameW(str(project), buf, len(buf))
        if not 0 < count < len(buf) or Path(buf.value) == project:
            self.skipTest("当前卷没有为测试目录生成短名")
        alias = Path(buf.value)
        self.enterContext(chdir(alias))
        self.enterContext(patch.object(session, "STORAGE_ROOT", alias / "projects"))
        self.state = main.SessionState()
        (project / "config.py").write_text("PORT = 8000", encoding="utf-8")
        store.ensure_memory_dir()
        memory = store.memory_dir() / "saved.md"
        short_memory = alias / memory.relative_to(project)
        self.assertTrue(store.is_memory_path(short_memory))
        await self.write("读取 @config.py 并保存记忆", str(short_memory), "项目约定")
        self.assertNotIn(str(memory), self.state.file_history.versions)
        await main.handle_command("/compact", self.state)
        self.assertIn("PORT = 8000", contents(self.state.history))
        with chdir(project):
            self.assertEqual(session.load_history(self.state.session_id), self.state.history)

    async def test_manual_compact_resume_follow_up_and_rewind(self):
        state = self.state
        sid = state.session_id
        path = Path("config.py")
        path.write_bytes(b"PORT = 8000\r\n")
        await main.run_agent_loop("读取 @config.py 并记下代号蓝松47", state)
        old_reads = state.read_file_state
        state.surfaced_memories.add("project.md")
        task_id = state.tasks_store.create("验证端口", "检查配置")
        original = session.session_file(sid).read_bytes()
        expected_usage = state.input_tokens + 120, state.output_tokens + 25

        extra = "重点保留 项目代号 和下一步"
        result = await main.handle_command(f"/compact   {extra}  ", state)
        self.assertEqual(result, "continue")
        (request, info), = self.summaries
        self.assertFalse(info.function_tools)
        self.assertIn(extra, request + (info.instructions or ""))
        self.assertIn(OLD_REPLY, request)
        self.assertEqual(len(self.requests), 1)
        archive, = (session.project_dir() / "compact-history").glob("*.jsonl")
        self.assertEqual(archive.read_bytes().splitlines(), original.splitlines())
        self.assertEqual([item[0] for item in session.list_sessions()], [sid])

        compressed = session.load_history(sid)
        self.assertEqual(state.history, compressed)
        text = contents(compressed)
        self.assertIn(SUMMARY, text)
        self.assertIn(str(archive), text)
        self.assertIn("PORT = 8000", text)
        self.assertNotIn(OLD_REPLY, text)
        self.assertIsNot(state.read_file_state, old_reads)
        self.assertEqual(state.read_file_state.get(str(path))["content"], "PORT = 8000\r\n")
        self.assertEqual((state.input_tokens, state.output_tokens), expected_usage)
        before, = state.file_history.checkpoints
        self.assert_archive(before, archive)
        self.assertFalse(state.surfaced_memories)
        self.assertFalse(state.last_api_calls)

        # 刚压缩完就退出当前会话，不能依赖再追问一轮才能 /resume。
        await main.handle_command("/new", state)
        await self.resume(sid)
        self.assertEqual(state.history, compressed)
        self.assertEqual((state.input_tokens, state.output_tokens), expected_usage)
        self.assertEqual(state.tasks_store.get(task_id).subject, "验证端口")
        self.assertEqual(state.file_history.checkpoints, [before])

        prompt = "继续验证端口"
        await main.run_agent_loop(prompt, state)
        self.assertIn(SUMMARY, self.requests[-1])
        self.assertNotIn(OLD_REPLY, self.requests[-1])
        self.assertEqual(contents(session.load_history(sid)).count(prompt), 1)
        archived, cp = state.file_history.checkpoints
        self.assertEqual(archived, before)
        self.assert_current(cp)
        self.assertEqual(cp.history_index, len(compressed))
        await self.rewind(prompt, "conversation")
        self.assertEqual(state.file_history.checkpoints, [before])
        self.assertEqual(state.history, compressed)
        self.assertEqual(session.load_history(sid), compressed)
        self.assertEqual((state.input_tokens, state.output_tokens), expected_usage)
        self.assertEqual(state.pending_input, prompt)

    async def test_auto_compact_before_new_question_and_checkpoint(self):
        state = self.state
        await main.run_agent_loop("代号是蓝松47", state)
        used = compact.context_tokens(state.history)
        self.assertGreater(used, 0)
        prompt = "下一步要做什么"
        # 将阈值设为刚才的实际用量，覆盖正好达到阈值时的行为。
        with patch.object(compact, "compact_threshold", return_value=used):
            new_messages = await main.run_agent_loop(prompt, state)

        (request, _), = self.summaries
        self.assertIn(OLD_REPLY, request)
        self.assertNotIn(prompt, request)
        self.assertIn(SUMMARY, self.requests[-1])
        self.assertEqual(self.requests[-1].count(prompt), 1)
        self.assertNotIn(OLD_REPLY, self.requests[-1])
        archived, cp = state.file_history.checkpoints
        archive, = (session.project_dir() / "compact-history").glob("*.jsonl")
        self.assert_archive(archived, archive)
        self.assert_current(cp)
        self.assertEqual(cp.prompt, prompt)
        self.assertEqual(cp.history_index, len(state.history) - len(new_messages))
        self.assertIn(SUMMARY, contents(state.history[:cp.history_index]))
        self.assertEqual(contents(new_messages).count(prompt), 1)
        self.assertEqual(session.load_history(state.session_id), state.history)

    async def test_rewind_middle_archive_then_recompact_and_rewind_first_archive(self):
        state = self.state
        sid = state.session_id
        config = Path("config.py")
        notes = Path("notes.txt")
        config.write_bytes(b"PORT = 8000\r\n")
        await main.run_agent_loop("确认项目代号", state)
        initial_history = list(state.history)
        initial_usage = state.input_tokens, state.output_tokens
        first_edit = "把 @config.py 的端口改为 9000"
        await self.write(first_edit, "config.py", "PORT = 9000\r\n")
        await main.handle_command("/compact", state)
        first_archive, = (session.project_dir() / "compact-history").glob("*.jsonl")

        middle_prompt = "确认第一版配置"
        await main.run_agent_loop(middle_prompt, state)
        middle_history = list(state.history)
        middle_usage = state.input_tokens, state.output_tokens
        second_edit = "把 @config.py 的端口改为 9001"
        await self.write(second_edit, "config.py", "PORT = 9001\r\n")
        with patch.object(compact, "compact_threshold", return_value=1):
            await self.write("新增说明", "notes.txt", "第二版")
        self.assertEqual(len(self.summaries), 2)
        await main.handle_command("/new", state)
        await self.resume(sid)
        first, second, third, fourth, latest = state.file_history.checkpoints
        self.assert_archive(first, first_archive)
        self.assert_archive(second, first_archive)
        second_archive = first_archive.parent / third.archive_name
        self.assertNotEqual(second_archive, first_archive)
        self.assert_archive(third, second_archive)
        self.assert_archive(fourth, second_archive)
        self.assert_current(latest)

        # 只退对话。中间那段成为当前历史，更早一段仍需从原存档读取。
        await self.rewind(second_edit, "conversation")
        self.assertEqual(state.history, middle_history)
        self.assertEqual(session.load_history(sid), middle_history)
        self.assertEqual((state.input_tokens, state.output_tokens), middle_usage)
        self.assertEqual(state.pending_input, second_edit)
        self.assertEqual(config.read_bytes(), b"PORT = 9001\r\n")
        self.assertEqual(notes.read_text(encoding="utf-8"), "第二版")
        first, second, current = state.file_history.checkpoints
        self.assert_archive(first, first_archive)
        self.assert_archive(second, first_archive)
        self.assertEqual(current.prompt, middle_prompt)
        self.assert_current(current)

        # 模拟用户改写回填的问题。新分支再次压缩后，重建会话对象从磁盘恢复。
        state.pending_input = ""
        await main.run_agent_loop("先不改配置", state)
        await main.handle_command("/compact", state)
        self.state = state = main.SessionState()
        await self.resume(sid)
        first, second, third, fourth = state.file_history.checkpoints
        self.assert_archive(first, first_archive)
        self.assert_archive(second, first_archive)
        new_archive = first_archive.parent / third.archive_name
        self.assertNotIn(new_archive, (first_archive, second_archive))
        self.assert_archive(third, new_archive)
        self.assert_archive(fourth, new_archive)

        # 同时退对话和代码，跨段撤销覆盖和新建。
        await self.rewind(first_edit, "both")
        self.assertEqual(state.history, initial_history)
        self.assertEqual(session.load_history(sid), initial_history)
        self.assertEqual((state.input_tokens, state.output_tokens), initial_usage)
        self.assertEqual(state.pending_input, first_edit)
        self.assertEqual(config.read_bytes(), b"PORT = 8000\r\n")
        self.assertFalse(notes.exists())
        remaining, = state.file_history.checkpoints
        self.assertEqual(remaining.prompt, "确认项目代号")
        self.assert_current(remaining)

    async def test_code_only_uses_checkpoint_beyond_current_history(self):
        state = self.state
        sid = state.session_id
        config = Path("config.py")
        config.write_bytes(b"PORT = 8000\r\n")
        for i in range(6):
            await main.run_agent_loop(f"核对配置第 {i + 1} 项", state)
        prompt = "更新 @config.py"
        await self.write(prompt, "config.py", "PORT = 9000\r\n")
        await main.handle_command("/compact", state)
        await self.write("新增说明", "notes.txt", "新版")
        checkpoints = deepcopy(state.file_history.checkpoints)
        history = list(state.history)
        usage = state.input_tokens, state.output_tokens
        calls = list(state.last_api_calls)
        self.assertGreater(checkpoints[-2].history_index, len(history))

        await self.rewind(prompt, "code")
        self.assertEqual(config.read_bytes(), b"PORT = 8000\r\n")
        self.assertFalse(Path("notes.txt").exists())
        self.assertEqual(state.history, history)
        self.assertEqual(session.load_history(sid), history)
        self.assertEqual((state.input_tokens, state.output_tokens), usage)
        self.assertEqual(state.last_api_calls, calls)
        self.assertFalse(state.pending_input)
        self.assertEqual(state.file_history.checkpoints, checkpoints)
        await main.handle_command("/new", state)
        await self.resume(sid)
        self.assertEqual(state.history, history)
        self.assertEqual(state.file_history.checkpoints, checkpoints)
