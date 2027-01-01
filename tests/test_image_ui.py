"""虚拟终端按键测试。图片来自内存，不读取系统剪贴板或调用模型。"""
import asyncio
import io
import threading
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic_ai import BinaryImage

from ui.input_ui import Repl


PASTE = "\x1bv"
FIRST = BinaryImage(data=b"first", media_type="image/png")
SECOND = BinaryImage(data=b"second", media_type="image/png")


class ImageInputTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pipe = self.enterContext(create_pipe_input())
        self.enterContext(create_app_session(input=self.pipe, output=DummyOutput()))
        self.enterContext(patch("ui.input_ui.patch_stdout", return_value=redirect_stdout(io.StringIO())))
        self.enterContext(patch("ui.input_ui.platform.system", return_value="Windows"))
        self.paste = self.enterContext(patch("ui.input_ui.images.read_clipboard_image", return_value=FIRST))
        self.state = SimpleNamespace(pending_input="", pending_attachments=[])
        self.repl = Repl(self.state)
        self.repl.app.timeoutlen = 0.05
        self.submit = AsyncMock()
        self.system = AsyncMock()
        self.buffer = self.repl._buffer

    async def wait_until(self, condition):
        while not condition():
            await asyncio.sleep(0.01)

    async def start(self, group):
        group.create_task(self.repl.run(self.submit, self.system))
        await self.wait_until(lambda: self.repl.is_idle)

    async def sent(self, count=1):
        await self.wait_until(lambda: self.submit.await_count == count and self.repl.is_idle)

    async def test_alt_v_at_cursor_preserves_order_and_history_does_not_attach_again(self):
        self.paste.side_effect = [FIRST, SECOND]
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            await self.start(group)
            self.pipe.send_text("末尾" + PASTE)
            await self.wait_until(lambda: self.paste.call_count == 1)
            self.pipe.send_text("\x01开头" + PASTE + "\r")  # Ctrl+A 在第一张图之前插入。
            await self.sent()
            self.submit.assert_awaited_with("开头[Image #1]末尾[Image #2]", attachments=[SECOND, FIRST])
            self.assertFalse(self.repl._pending_images)
            self.pipe.send_text("\x1b[A\r")
            await self.sent(2)
            self.submit.assert_awaited_with("开头[已发送图片]末尾[已发送图片]")
            self.repl.exit()

    async def test_backspace_and_delete_remove_only_the_target(self):
        self.paste.side_effect = [FIRST, SECOND, FIRST]
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            await self.start(group)
            self.pipe.send_text(PASTE)
            await self.wait_until(lambda: self.paste.call_count == 1)
            self.pipe.send_text(PASTE)
            await self.wait_until(lambda: self.paste.call_count == 2)
            self.pipe.send_text("\x01\x1b[3~")  # Ctrl+A、Delete。
            await self.wait_until(lambda: self.buffer.text == "[Image #1]")
            self.pipe.send_text("\x05" + PASTE + "\x7f\r")  # Ctrl+E、粘贴、退格。
            await self.sent()
            self.submit.assert_awaited_with("[Image #1]", attachments=[SECOND])
            self.repl.exit()

    async def test_literal_old_number_cannot_take_a_new_picture(self):
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            await self.start(group)
            self.pipe.send_text("旧[Image #1]新" + PASTE + "\r")
            await self.sent()
            self.submit.assert_awaited_with("旧[未附图 #1]新[Image #1]", attachments=[FIRST])
            self.pipe.send_text(PASTE + "\x15[Image #1]\r")
            await self.sent(2)
            self.submit.assert_awaited_with("[Image #1]")
            self.repl.exit()

    async def test_clear_cut_and_partial_edit_never_send_deleted_images(self):
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            await self.start(group)
            self.pipe.send_text(PASTE + "\x1b")
            await self.wait_until(lambda: self.paste.called and not self.buffer.text)
            self.assertFalse(self.repl._pending_images)
            self.pipe.send_text("新问题\r")
            await self.sent()
            self.submit.assert_awaited_with("新问题")
            self.pipe.send_text(PASTE + "\x15剪切后\r")  # Ctrl+U。
            await self.sent(2)
            self.submit.assert_awaited_with("剪切后")
            self.pipe.send_text(PASTE + "\x02x\r")  # Ctrl+B，破坏占位符。
            await self.sent(3)
            self.submit.assert_awaited_with("[Image #1x]")
            self.repl.exit()

    async def test_history_without_attachments_does_not_borrow_draft_image(self):
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            await self.start(group)
            self.pipe.send_text("旧输入[Image #1]\r")
            await self.sent()
            self.submit.assert_awaited_with("旧输入[Image #1]")
            self.pipe.send_text(PASTE)
            await self.wait_until(lambda: self.paste.called and self.buffer.text == "[Image #1]")
            self.pipe.send_text("\x1b[A\r")
            await self.sent(2)
            self.submit.assert_awaited_with("旧输入[未附图 #1]")
            self.repl.exit()

    async def test_cancel_while_pasting_never_sends_image_with_next_input(self):
        release = threading.Event()

        def slow_paste():
            release.wait(timeout=4)
            return FIRST

        self.paste.side_effect = slow_paste
        try:
            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                await self.start(group)
                self.pipe.send_text(PASTE + "\r")
                await self.wait_until(lambda: self.paste.called and not self.repl.is_idle)
                self.pipe.send_text("\x03")
                await self.wait_until(lambda: self.repl.is_idle)
                release.set()
                self.pipe.send_text("继续\r")
                await self.sent()
                self.submit.assert_awaited_once_with("继续")
                self.repl.exit()
        finally:
            release.set()

    async def test_system_notification_preserves_image_draft_and_enter_waits_for_paste(self):
        ready = threading.Event()
        release = threading.Event()

        def slow_paste():
            ready.set()
            release.wait(timeout=4)
            return FIRST

        self.paste.side_effect = slow_paste
        try:
            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                await self.start(group)
                self.pipe.send_text("前" + PASTE + "后")
                await self.wait_until(lambda: ready.is_set() and self.buffer.text.endswith("后"))
                self.assertTrue(self.repl.submit_system("收到事件"))
                await self.wait_until(lambda: self.repl.is_idle)
                self.system.assert_awaited_once_with("收到事件")
                self.assertEqual(self.buffer.text, "前[Image #1]后")
                self.pipe.send_text("\r")
                await self.wait_until(lambda: not self.repl.is_idle)
                self.submit.assert_not_awaited()
                release.set()
                await self.sent()
                self.submit.assert_awaited_with("前[Image #1]后", attachments=[FIRST])
                self.repl.exit()
        finally:
            release.set()

    async def test_empty_clipboard_leaves_text_and_cursor_intact(self):
        self.paste.return_value = None
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            await self.start(group)
            self.pipe.send_text("前" + PASTE + "后")
            await self.wait_until(lambda: self.paste.called and self.buffer.text == "前后")
            self.assertEqual(self.buffer.cursor_position, 2)
            self.pipe.send_text("文\r")
            await self.sent()
            self.submit.assert_awaited_once_with("前后文")
            self.repl.exit()

    async def test_immediate_enter_on_empty_clipboard_does_not_create_an_image_message(self):
        self.paste.return_value = None
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            await self.start(group)
            self.pipe.send_text(PASTE + "\r")
            await self.wait_until(lambda: self.paste.called and self.repl.is_idle)
            self.submit.assert_not_awaited()
            self.assertFalse(self.buffer.history.get_strings())
            self.pipe.send_text("纯文本" + PASTE + "\r")
            await self.sent()
            self.submit.assert_awaited_once_with("纯文本")
            self.assertEqual(self.buffer.history.get_strings(), ["纯文本"])
            self.repl.exit()

    async def test_rewind_restores_only_the_images_for_this_question(self):
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            await self.start(group)
            self.state.pending_input = "[Image #1]和[Image #2]"
            self.state.pending_attachments = [FIRST, SECOND]
            self.repl._finished(None)
            self.assertEqual(self.state.pending_attachments, [])
            self.pipe.send_text("\x7f\r")
            await self.sent()
            self.submit.assert_awaited_once_with("[Image #1]和", attachments=[FIRST])
            self.repl.exit()

    async def test_ctrl_v_on_other_platforms(self):
        with patch("ui.input_ui.platform.system", return_value="Linux"):
            self.repl = Repl(self.state)
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            await self.start(group)
            self.pipe.send_text("\x16\r")
            await self.sent()
            self.submit.assert_awaited_once_with("[Image #1]", attachments=[FIRST])
            self.repl.exit()
