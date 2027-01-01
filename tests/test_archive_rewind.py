"""压缩前的对话存档、工程文件和当前会话可能分别发生变化。"""
import io
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic_ai import models
from pydantic_ai.messages import (
    ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import compact
    import main
    import session
    import tasks_store
    from file_history import FileHistory


class ArchiveRewindTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "projects"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.state = state = main.SessionState()
        self.sid = state.session_id
        self.path = root / "demo.py"
        self.path.write_bytes(b"old")
        self.fh = state.file_history
        self.fh.make_checkpoint(0, "查看配置")
        self.fh.make_checkpoint(2, "修改配置")
        with self.fh.track_edit(str(self.path), b"new"):
            self.path.write_bytes(b"new")
        state.history = [
            ModelRequest([UserPromptPart("查看配置")]), ModelResponse([TextPart("old")]),
            ModelRequest([UserPromptPart("修改配置")]),
            ModelResponse([ToolCallPart("edit_file", {"path": "demo.py"}, tool_call_id="edit")]),
            ModelRequest([ToolReturnPart("edit_file", "写入成功", tool_call_id="edit")]),
            ModelResponse([TextPart("new")]),
        ]
        session.append_messages(self.sid, state.history)

        async def summarize(messages, info):
            return ModelResponse([TextPart("摘要")])

        self.enterContext(compact.summarizer.override(model=FunctionModel(summarize)))
        await compact.run_compact(state)
        self.cp = self.fh.checkpoints[-1]
        self.archive = session.project_dir() / "compact-history" / self.cp.archive_name
        self.compressed = list(state.history)
        self.saved = FileHistory(self.sid)
        self.pick = self.enterContext(patch("ui.commands.pick_checkpoint", return_value=self.cp))
        self.channel = self.enterContext(patch("ui.commands.pick_channel", return_value="both"))

    def assert_chat_preserved(self):
        self.assertEqual(self.state.history, self.compressed)
        self.assertEqual(session.load_history(self.sid), self.compressed)
        self.assertEqual(self.fh.checkpoints, self.saved.checkpoints)
        self.assertEqual(FileHistory(self.sid).checkpoints, self.saved.checkpoints)
        self.assertFalse(self.state.pending_input)

    async def test_invalid_or_missing_archive_still_allows_code_only(self):
        # 即使换成语法正确的另一份 JSONL，也不能把摘要当成原文截断。
        self.archive.write_bytes(session.session_file(self.sid).read_bytes())
        await main.handle_command("/rewind", self.state)
        self.assertFalse(self.channel.await_args.kwargs["conversation_available"])
        self.assertEqual(self.path.read_bytes(), b"new")
        self.assert_chat_preserved()

        self.archive.unlink()
        self.channel.return_value = "code"
        with patch.object(session, "load_archive", side_effect=AssertionError):
            await main.handle_command("/rewind", self.state)
        self.assertFalse(self.channel.await_args.kwargs["conversation_available"])
        self.assertEqual(self.path.read_bytes(), b"old")
        self.assert_chat_preserved()

    async def test_archive_changed_while_confirming_aborts_before_file_writes(self):
        async def replace_archive(cp, plan, *, conversation_available):
            self.assertTrue(conversation_available)
            self.archive.write_bytes(self.archive.read_bytes() + b"\n")
            return "both"

        self.channel.side_effect = replace_archive
        with patch.object(self.fh, "_restore", side_effect=AssertionError):
            await main.handle_command("/rewind", self.state)
        self.assertEqual(self.path.read_bytes(), b"new")
        self.assert_chat_preserved()

    async def test_archive_rejects_other_sessions_paths_and_hard_links(self):
        name, digest = self.cp.archive_name, self.cp.archive_digest
        for sid, filename in (("other", name), (self.sid, "../" + name), (self.sid, str(self.archive))):
            with self.subTest(filename=filename), self.assertRaises(ValueError):
                session.load_archive(sid, filename, digest)
        (self.path.parent / "other.jsonl").hardlink_to(self.archive)
        with self.assertRaises(ValueError):
            session.load_archive(self.sid, name, digest)

    async def test_invalid_boundary_cannot_rewind_files_and_chat(self):
        # 未回答的请求、等待工具返回的 response、超出存档长度。
        for index in (1, 4, 100):
            with self.subTest(index=index), patch.object(self.cp, "history_index", index):
                await main.handle_command("/rewind", self.state)
                self.assertEqual(self.path.read_bytes(), b"new")
            self.assert_chat_preserved()

    async def test_external_edit_blocks_combined_but_allows_conversation(self):
        self.path.write_bytes(b"external")
        await main.handle_command("/rewind", self.state)
        self.assert_chat_preserved()
        self.channel.return_value = "conversation"
        await main.handle_command("/rewind", self.state)
        self.assertEqual(self.path.read_bytes(), b"external")
        self.assertEqual(self.state.history[-1].text, "old")
        self.assertEqual(self.state.pending_input, "修改配置")
        self.assertEqual(self.state.history, session.load_history(self.sid))

    async def test_metadata_failure_restores_chat_files_and_version_expectations(self):
        path = session.session_file(self.sid)
        original = path.read_bytes().replace(b"\n", b"\r\n")
        path.write_bytes(original)
        for cp in self.fh.checkpoints:
            self.pick.return_value = cp
            with self.subTest(index=cp.history_index), patch.object(self.fh, "_save", side_effect=OSError):
                await main.handle_command("/rewind", self.state)
                self.assert_chat_preserved()
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(self.path.read_bytes(), b"new")
                self.assertEqual(self.fh.expected, self.saved.expected)
                self.assertEqual(FileHistory(self.sid).expected, self.saved.expected)

    async def test_another_terminal_rewound_to_empty_history(self):
        session.rewrite_messages(self.sid, [])
        for command in ("/rewind", "/compact"):
            with self.subTest(command=command):
                await main.handle_command(command, self.state)
                self.assertEqual(session.session_file(self.sid).read_bytes(), b"")
                self.assertEqual(self.state.history, self.compressed)
                self.assertEqual(self.path.read_bytes(), b"new")
                self.assertEqual(self.fh.checkpoints, self.saved.checkpoints)

    async def test_status_marks_archived_and_current_counts(self):
        self.fh.make_checkpoint(len(self.state.history), "当前问题")
        await main.handle_command("/status", self.state)
        self.assertIn("3（当前 1，压缩前 2）", self.output.getvalue())
