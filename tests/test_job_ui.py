"""通过虚拟终端验证前台转后台和空闲通知，测试中不启动真实进程。"""
import asyncio
import io
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from ui.input_ui import Repl


class JobUITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pipe = self.enterContext(create_pipe_input())
        self.enterContext(create_app_session(input=self.pipe, output=DummyOutput()))
        self.output = io.StringIO()
        self.enterContext(patch("ui.input_ui.patch_stdout", return_value=redirect_stdout(self.output)))
        self.jobs = []
        self.registry = Mock()
        self.registry.running.side_effect = lambda background: [
            job for job in self.jobs if job.background == background
        ]
        self.repl = Repl(SimpleNamespace(job_registry=self.registry))

    async def wait_until(self, condition):
        while not condition():
            await asyncio.sleep(0.01)

    async def test_ctrl_b_transfers_foreground_commands_only(self):
        repl = self.repl
        moved = asyncio.Event()
        started = asyncio.Event()
        on_system = AsyncMock()

        def move_to_background():
            for job in self.jobs:
                job.background = True
            moved.set()

        self.registry.move_to_background.side_effect = move_to_background

        async def submit(text):
            repl.start_working()
            self.jobs.extend([SimpleNamespace(background=False), SimpleNamespace(background=True)])
            started.set()
            await moved.wait()

        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(repl.run(submit, on_system))
            self.pipe.send_text("build\r")
            await started.wait()
            self.assertIn("Ctrl+B", repl._working_line().value)
            self.assertIn("1 shell", repl._mode_line().value)
            self.assertFalse(repl.submit_system("不能插入用户轮次"))
            self.pipe.send_text("\x02")
            await self.wait_until(lambda: repl.is_idle)
            self.assertNotIn("Ctrl+B", repl._working_line().value)
            self.assertIn("2 shell", repl._mode_line().value)
            # 空闲时 Ctrl+B 仍然是输入框的向左移动快捷键。
            self.pipe.send_text("ac\x02b")
            await self.wait_until(lambda: repl._buffer.text == "abc")
            self.registry.move_to_background.assert_called_once_with()
            repl.exit()
        on_system.assert_not_awaited()

    async def test_idle_notification_is_exclusive_and_preserves_draft(self):
        repl = self.repl
        started = asyncio.Event()
        messages = []
        user_input = []

        async def submit(text):
            user_input.append(text)
            repl.exit()

        async def system(text):
            messages.append(text)
            repl.start_working()
            repl.show_partial("正在总结")
            started.set()
            await asyncio.Event().wait()

        notice = "<task-notification>[red]日志[/red]</task-notification>"
        self.assertFalse(repl.submit_system(notice))
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(repl.run(submit, system))
            self.pipe.send_text("草稿")
            await self.wait_until(lambda: repl.is_idle and repl._buffer.text == "草稿")
            self.assertTrue(repl.submit_system(notice))
            self.assertFalse(repl.submit_system("重复通知"))
            await started.wait()
            self.assertFalse(repl.is_idle)
            self.pipe.send_text("内容\r\x03")  # 忙时回车不能提交，Ctrl+C 只打断系统轮次。
            await self.wait_until(lambda: repl.is_idle)
            self.assertFalse(repl.working)
            self.assertFalse(repl._partial)
            self.assertFalse(repl._buffer.history.get_strings())
            self.assertEqual(repl._buffer.text, "草稿内容")
            self.assertIn("[red]日志[/red]", self.output.getvalue())
            self.pipe.send_text("\r")
        self.assertEqual(messages, [notice])
        self.assertEqual(user_input, ["草稿内容"])
        self.assertFalse(repl.submit_system("退出后不再提交"))

    async def test_idle_callback_receives_only_the_jobs_queued_with_the_text(self):
        repl = self.repl
        on_system = AsyncMock()
        first = SimpleNamespace(background=True)
        self.jobs.append(first)
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(repl.run(AsyncMock(), on_system))
            await self.wait_until(lambda: repl.is_idle)
            self.assertTrue(repl.submit_system("任务一完成", jobs=tuple(self.jobs)))
            self.jobs.append(SimpleNamespace(background=True))
            await self.wait_until(lambda: repl.is_idle)
            on_system.assert_awaited_once_with("任务一完成", jobs=(first,))
            repl.exit()

    async def test_legacy_input_only_mode_ignores_notifications(self):
        repl = Repl(None)
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(repl.run(AsyncMock()))
            await self.wait_until(lambda: repl.app.is_running)
            self.assertFalse(repl.submit_system("无处理函数"))
            self.assertNotIn("shell", repl._mode_line().value)
            self.assertNotIn("Ctrl+B", repl._working_line().value)
            repl.exit()
