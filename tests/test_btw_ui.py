"""给常驻输入框发送实际按键。用事件控制主任务和临时提问的完成顺序。"""
import asyncio
import io
import unittest
from contextlib import asynccontextmanager, redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from ui.input_ui import Repl


class BtwInputTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pipe = self.enterContext(create_pipe_input())
        self.enterContext(create_app_session(input=self.pipe, output=DummyOutput()))
        self.output = io.StringIO()
        self.enterContext(patch("ui.input_ui.patch_stdout", return_value=redirect_stdout(self.output)))
        self.enterContext(patch("ui.input_ui.platform.system", return_value="Windows"))
        self.repl = Repl(SimpleNamespace(btw_exchanges=[]))
        self.repl.app.timeoutlen = 0.05
        self.system = AsyncMock()

    async def wait_until(self, condition):
        while not condition():
            await asyncio.sleep(0.01)

    @asynccontextmanager
    async def terminal(self, submit):
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(self.repl.run(submit, self.system))
            await self.wait_until(lambda: self.repl.is_idle)
            try:
                yield
            finally:
                if not self.repl.app.is_done:
                    self.repl.exit()

    async def test_busy_main_accepts_only_btw_and_keeps_duplicate_for_retry(self):
        received = []
        release = asyncio.Event()

        async def submit(text):
            received.append(text)
            if text == "主问题":
                self.repl.start_working()
                self.repl.show_partial("未换行的内容")
                await asyncio.Event().wait()
            else:
                await release.wait()

        async with self.terminal(submit):
            self.pipe.send_text("主问题\r")
            await self.wait_until(lambda: self.repl.working)
            primary = self.repl._task
            self.pipe.send_text("/subtask 做别的\r\x15/btwx\r\x15/btw 临时问一下\r")
            await self.wait_until(lambda: len(received) == 2)
            self.assertEqual(received, ["主问题", "/btw 临时问一下"])
            self.assertIn("/btw 回答中", self.repl._mode_line().value)
            self.pipe.send_text("/btw 再问一次\r")
            await self.wait_until(lambda: "还没回答完" in self.output.getvalue())
            self.assertEqual(self.repl._buffer.text, "/btw 再问一次")
            self.assertEqual(self.repl._buffer.history.get_strings(), received)
            release.set()
            await self.wait_until(lambda: self.repl._side_task is None)
            self.assertIs(self.repl._task, primary)
            self.assertEqual(self.repl._partial, "未换行的内容")
            self.assertTrue(self.repl.working)
            self.pipe.send_text("\r")
            await self.wait_until(lambda: len(received) == 3 and self.repl._side_task is None)
            self.assertEqual(received[-1], "/btw 再问一次")
            self.assertFalse(self.repl.is_idle)

    async def test_interrupt_primary_only_and_receive_system_notification(self):
        started = asyncio.Event()
        secondary = asyncio.Event()

        async def submit(text):
            if text == "主问题":
                started.set()
            else:
                secondary.set()
            await asyncio.Event().wait()

        async with self.terminal(submit):
            self.pipe.send_text("主问题\r")
            await started.wait()
            self.pipe.send_text("/btw 问题\r")
            await secondary.wait()
            side = self.repl._side_task
            self.pipe.send_text("\x1b")
            await self.wait_until(lambda: self.repl.is_idle)
            self.assertTrue(self.repl.submit_system("后台完成"))
            await self.wait_until(lambda: self.repl.is_idle)
            self.system.assert_awaited_once_with("后台完成")
            self.assertFalse(side.done())
        self.assertTrue(side.cancelled())
        self.assertIsNone(self.repl._side_task)

    async def test_switching_session_cancels_old_question_and_allows_next(self):
        old = asyncio.Event()
        current = asyncio.Event()

        async def submit(text):
            if text == "/btw 原会话":
                old.set()
                await asyncio.Event().wait()
            elif text == "/new":
                self.repl.state.btw_exchanges = []
            else:
                current.set()

        async with self.terminal(submit):
            self.pipe.send_text("/btw 原会话\r")
            await old.wait()
            first = self.repl._side_task
            self.pipe.send_text("/new\r")
            await self.wait_until(lambda: self.repl._side_task is None)
            self.assertTrue(first.cancelled())
            self.pipe.send_text("/btw 新会话\r")
            await current.wait()

    async def test_pasted_image_is_ignored_without_reusing_it_in_next_message(self):
        submit = AsyncMock()
        async with self.terminal(submit):
            with patch("ui.input_ui.images.read_clipboard_image", return_value=object()):
                self.pipe.send_text("/btw 先问\x1bv\r")
                await self.wait_until(lambda: submit.await_count == 1 and self.repl._side_task is None)
            self.assertIn("已忽略粘贴的图片", self.output.getvalue())
            self.assertFalse(self.repl._pending_images)
            self.assertEqual(self.repl._buffer.history.get_strings(), ["/btw 先问"])
            self.pipe.send_text("接着做\r")
            await self.wait_until(lambda: submit.await_count == 2)
            self.assertEqual(submit.await_args_list, [call("/btw 先问"), call("接着做")])

    async def test_service_error_omits_body_and_releases_side_slot(self):
        submit = AsyncMock(side_effect=[ValueError("私有响应正文"), None])
        async with self.terminal(submit):
            self.pipe.send_text("/btw 失败\r")
            await self.wait_until(lambda: submit.await_count == 1 and self.repl._side_task is None)
            self.assertIn("ValueError", self.output.getvalue())
            self.assertNotIn("私有响应正文", self.output.getvalue())
            self.pipe.send_text("/btw\r")
            await self.wait_until(lambda: submit.await_count == 2 and self.repl._side_task is None)
            submit.assert_awaited_with("/btw")
