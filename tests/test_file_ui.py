"""离线验证文件预览、失败标签和切换会话后的读取状态。"""
import os
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart

with patch.dict(os.environ, API_KEY="offline-test"):
    from ui import commands


class FileUiTests(unittest.IsolatedAsyncioTestCase):
    def render(self, part):
        with commands.console.capture() as capture:
            commands.print_part(part)
        return capture.get()

    def test_read_write_previews_only_fold_terminal_output(self):
        text = "\n".join(f"line-{i}" for i in range(1, 11))
        write = self.render(ToolCallPart("write_file", {"path": "a.txt", "content": text}))
        self.assertIn("1 line-1", write)
        self.assertIn("… +2 行", write)
        self.assertNotIn("line-9", write)
        part = ToolReturnPart("read_file", "\n".join(f"{i}\tline-{i}" for i in range(31, 41)))
        read = self.render(part)
        self.assertIn("31", read)
        self.assertIn("… +2 行", read)
        self.assertNotIn("line-39", read)
        self.assertIn("line-39", part.content)

    def test_diff_and_invalid_arguments(self):
        diff = commands._preview_diff("keep\nold", "keep\nnew")
        self.assertIn("[red]- old[/]", diff)
        self.assertIn("[green]+ new[/]", diff)
        self.assertIn(r"\n", commands._preview_diff("a", "a\n"))
        for args in ('{"path":', {"path": "a", "old_string": [], "new_string": None}):
            self.assertIn("tool_call", self.render(ToolCallPart("edit_file", args)))

    def test_errors_do_not_display_as_success(self):
        for part in (
            ToolReturnPart("read_file", "请改路径", outcome="retried"),
            ToolReturnPart("read_file", "错误：无法按 UTF-8 文本读取"),
            ToolReturnPart("edit_file", "拒绝", metadata={"denied": True}),
            ToolReturnPart("write_file", "拦截", metadata={"auto_blocked": True}),
        ):
            self.assertNotIn("✔", self.render(part))

    async def test_new_resume_and_cancel_reset_only_on_switch(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("session.STORAGE_ROOT", root / "history"))
        self.enterContext(patch("tasks_store._data_root", return_value=root))
        self.enterContext(patch("background_jobs.JOBS_ROOT", root / "jobs"))
        state = commands.SessionState()
        first = state.read_file_state
        edit = ToolCallPart("edit_file", {
            "path": "[red]demo.txt", "old_string": "old", "new_string": "new", "replace_all": True,
        })
        self.enterContext(patch.object(commands.permissions, "state", commands.permissions.PermissionState()))
        self.enterContext(patch("session.list_sessions", return_value=[("id", datetime.now(), "记录")]))
        self.enterContext(patch("session.load_history", return_value=[ModelResponse(parts=[edit])]))
        select = self.enterContext(patch("ui.commands.questionary.select"))
        select.return_value.ask_async = AsyncMock(side_effect=[None, "id"])
        with commands.console.capture() as capture:
            commands.cmd_new(state)
            second = state.read_file_state
            self.assertIsNot(first, second)
            await commands.cmd_resume(state)
            self.assertIs(state.read_file_state, second)
            await commands.cmd_resume(state)
            self.assertIsNot(state.read_file_state, second)
        for text in ("[red]demo.txt", "replace_all=true", "- old", "+ new"):
            self.assertIn(text, capture.get())
