"""虚拟终端走真实的子 Agent 审批队列、输入框和权限选择菜单。"""
import asyncio
import io
import os
import unittest
from collections import deque
from contextlib import asynccontextmanager, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic_ai import models
from pydantic_ai.messages import ToolCallPart

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import permissions
    from agent import sub_permissions as gate
    from background_jobs import Job, JobRegistry
    from ui.input_ui import Repl


class SubagentUITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(patch.object(gate, "PENDING_APPROVALS", deque()))
        self.pipe = self.enterContext(create_pipe_input())
        self.enterContext(create_app_session(input=self.pipe, output=DummyOutput()))
        self.enterContext(patch("ui.input_ui.patch_stdout", return_value=redirect_stdout(io.StringIO())))
        root = Path(self.enterContext(TemporaryDirectory()))
        self.job = Job("a12345678", "agent", "检查测试", root / "a12345678.log")
        shell = Job("b12345678", "shell", "echo", root / "b12345678.log")
        registry = JobRegistry("test")
        registry._jobs = {self.job.id: self.job, shell.id: shell}
        self.repl = Repl(SimpleNamespace(job_registry=registry))
        self.on_system = AsyncMock()
        self.menus = []
        picker = permissions._ApprovalPicker

        def capture_picker(*args, **kwargs):
            menu = picker(*args, **kwargs)
            self.menus.append(menu)
            return menu

        self.enterContext(patch.object(permissions, "_ApprovalPicker", side_effect=capture_picker))
        # 只控制 watch_jobs 的轮询时机，菜单和 REPL 的输入输出仍由事件循环驱动。
        self.ready = asyncio.Event()
        self.tick = asyncio.Event()
        self.enterContext(patch.object(main, "asyncio", SimpleNamespace(sleep=self.wait_for_poll)))

    async def wait_for_poll(self, delay):
        self.ready.set()
        await self.tick.wait()
        self.tick.clear()

    async def poll(self):
        await self.ready.wait()
        self.ready.clear()
        self.tick.set()
        await self.ready.wait()

    async def wait_until(self, condition):
        while not condition():
            await asyncio.sleep(0.01)

    @asynccontextmanager
    async def terminal(self, submit):
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            watcher = group.create_task(main.watch_jobs(self.repl.state, self.repl))
            group.create_task(self.repl.run(submit, self.on_system))
            await self.wait_until(lambda: self.repl.is_idle)
            try:
                yield group
            finally:
                watcher.cancel()
                if not self.repl.app.is_done:
                    self.repl.exit()

    def request(self, job):
        future = asyncio.get_running_loop().create_future()
        request = gate.PendingApproval(job, "run_command", {"command": "npm test"}, future)
        gate.PENDING_APPROVALS.append(request)
        return future

    async def test_busy_turn_defers_approval_then_real_menu_resumes_tool_and_preserves_draft(self):
        busy = asyncio.Event()
        release = asyncio.Event()

        async def submit(text):
            self.repl.start_working()
            busy.set()
            await release.wait()

        args = {"command": "npm test"}
        ctx = SimpleNamespace(deps=SimpleNamespace(subagent_job=self.job, subagent_type="general"))
        call = ToolCallPart("run_command", args, tool_call_id="run-test")
        handler = AsyncMock(return_value="已执行")
        async with self.terminal(submit) as group:
            self.assertIn("1 shell", self.repl._mode_line().value)
            self.assertIn("1 agent", self.repl._mode_line().value)
            self.pipe.send_text("先工作\r")
            await busy.wait()
            self.pipe.send_text("保留草稿")
            pending = group.create_task(gate.check_sub_permission(
                ctx, call=call, tool_def=None, args=args, handler=handler,
            ))
            await self.wait_until(lambda: gate.PENDING_APPROVALS and self.repl._buffer.text == "保留草稿")
            await self.poll()
            self.assertFalse(self.menus)
            self.assertFalse(pending.done())
            handler.assert_not_awaited()

            release.set()
            await self.wait_until(lambda: self.repl.is_idle)
            await self.poll()
            await self.wait_until(lambda: self.menus and self.menus[0].app.is_running)
            question = self.menus[0].question
            for text in (self.job.id, self.job.description, "run_command", "npm test"):
                self.assertIn(text, question)
            self.assertFalse(self.repl.submit_system("审批期间不要打断"))
            self.pipe.send_text("j\r")  # 第二项：本会话放行
            self.assertEqual(await pending, "已执行")
            await self.wait_until(lambda: self.repl.is_idle)
            await self.poll()
            self.assertEqual(len(self.menus), 1)
            self.assertEqual(self.repl._buffer.text, "保留草稿")
            self.assertEqual(self.repl._buffer.history.get_strings(), ["先工作"])
        handler.assert_awaited_once_with(args)
        self.assertIn("run_command", permissions.state.session_allowed)
        self.on_system.assert_not_awaited()

    async def test_stale_and_cancelled_requests_never_reopen_the_menu(self):
        async with self.terminal(AsyncMock()):
            old = Job(self.job.id, "agent", "旧会话", self.job.log_path)
            stale = self.request(old)
            await self.poll()
            self.assertTrue(stale.cancelled())
            self.assertFalse(self.menus)

            cancelled = self.request(self.job)
            cancelled.cancel()
            active = self.request(self.job)
            await self.poll()
            await self.wait_until(lambda: self.menus and self.menus[0].app.is_running)
            self.pipe.send_text("\x03")  # Ctrl+C 取消本次审批，回到原输入框。
            self.assertEqual(await active, "deny")
            await self.wait_until(lambda: self.repl.is_idle)
            await self.poll()
            self.assertEqual(len(self.menus), 1)
            self.assertFalse(gate.PENDING_APPROVALS)
            self.assertFalse(permissions.state.session_allowed)

    async def test_cancel_before_review_starts_unblocks_subagent(self):
        async with self.terminal(AsyncMock()):
            future = self.request(self.job)
            self.repl.submit_approval(gate.pop_pending_approval())
            self.repl._task.cancel()
            self.assertEqual(await future, "deny")
            await self.wait_until(lambda: self.repl.is_idle)
            await self.poll()
            self.assertFalse(self.menus)
            self.assertFalse(gate.PENDING_APPROVALS)

    async def test_cancelled_worker_closes_visible_menu_without_a_keystroke(self):
        ctx = SimpleNamespace(deps=SimpleNamespace(subagent_job=self.job, subagent_type="general"))
        call = ToolCallPart("run_command", {"command": "npm test"}, tool_call_id="cancel")
        handler = AsyncMock()
        async with self.terminal(AsyncMock()) as group:
            self.pipe.send_text("未发出的草稿")
            await self.wait_until(lambda: self.repl._buffer.text == "未发出的草稿")
            worker = group.create_task(gate.check_sub_permission(
                ctx, call=call, tool_def=None, args=call.args, handler=handler,
            ))
            await self.wait_until(lambda: gate.PENDING_APPROVALS)
            await self.poll()
            await self.wait_until(lambda: self.menus and self.menus[0].app.is_running)
            worker.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await worker
            await self.wait_until(lambda: self.repl.is_idle)
            self.assertFalse(self.menus[0].app.is_running)
            self.assertEqual(self.repl._buffer.text, "未发出的草稿")
            self.assertFalse(gate.PENDING_APPROVALS)
            handler.assert_not_awaited()

    async def test_interrupt_visible_menu_denies_request_and_restores_input(self):
        async with self.terminal(AsyncMock()):
            result = self.request(self.job)
            await self.poll()
            await self.wait_until(lambda: self.menus and self.menus[0].app.is_running)
            self.repl._task.cancel()
            self.assertEqual(await result, "deny")
            await self.wait_until(lambda: self.repl.is_idle)
            self.assertFalse(self.menus[0].app.is_running)
