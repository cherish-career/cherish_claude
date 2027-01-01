"""用临时 Python 子进程验证前后台命令，所有日志和同步信号都在临时目录。"""
import asyncio
import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai.exceptions import ModelRetry

import background_jobs

with patch.dict(os.environ, API_KEY="offline-test"):
    from agent.tools import shell


# 用文件控制命令何时结束，避免依赖机器的启动速度。异常时子进程也会自行退出。
WORKER = """
import sys
import time
from pathlib import Path

print('started', flush=True)
release = Path(__file__).with_name('release')
deadline = time.monotonic() + 10
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
print('stderr-output', file=sys.stderr)
raise SystemExit(int(sys.argv[1]))
"""


class BackgroundJobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Windows CI 的 TEMP 可能是 8.3 短路径，日志目录按真实路径创建。
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(background_jobs, "JOBS_ROOT", self.root / "jobs"))
        self.registry = background_jobs.JobRegistry("test-session")
        self.ctx = SimpleNamespace(deps=SimpleNamespace(job_registry=self.registry))
        self.worker = self.root / "test worker.py"
        self.worker.write_text(WORKER, encoding="utf-8")
        self.release = self.root / "release"
        self.addAsyncCleanup(self.cleanup_jobs)

    async def cleanup_jobs(self):
        try:
            await asyncio.to_thread(self.registry.shutdown)
        finally:
            self.release.touch()
            await asyncio.wait_for(self.registry.drain(), 6)

    def command(self, code=0):
        args = [sys.executable, str(self.worker), str(code)]
        return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)

    async def wait_for_output(self, *, background):
        async with asyncio.timeout(4):
            while True:
                for job in self.registry.running(background=background):
                    if b"started" in job.log_path.read_bytes():
                        return job
                await asyncio.sleep(0.02)

    async def test_foreground_output_and_exit_code_without_notification(self):
        self.release.touch()
        success = await shell.run_command(self.ctx, self.command())
        failure = await shell.run_command(self.ctx, self.command(7))
        self.assertIn("started", success)
        self.assertIn("stderr-output", failure)
        self.assertIn("exit code 7", failure)
        self.assertFalse(self.registry.pending_notifications())

    async def test_background_returns_early_and_reading_pending_jobs_does_not_consume_them(self):
        for code in (0, 7):
            notice = await asyncio.wait_for(
                shell.run_command(self.ctx, self.command(code), run_in_background=True), 4,
            )
            job = self.registry.list()[-1]
            self.assertIn(job.id, notice)
            self.assertIn(str(job.log_path), notice)
            self.assertEqual(job.log_path.parent, self.root / "jobs" / "test-session")
        self.assertEqual(len(self.registry.running(background=True)), 2)
        self.assertFalse(self.registry.pending_notifications())
        self.release.touch()
        await self.registry.drain()
        done = self.registry.pending_notifications()
        self.assertCountEqual([(j.status, j.returncode) for j in done], [("completed", 0), ("failed", 7)])
        self.assertNotEqual(done[0].log_path, done[1].log_path)
        for job in done:
            output = job.log_path.read_bytes()
            self.assertIn(b"started", output)
            self.assertIn(b"stderr-output", output)
        self.assertEqual(self.registry.pending_notifications(idle=True), done)
        self.assertTrue(all(not job.notified for job in done))

    async def test_ctrl_b_releases_caller_but_keeps_same_process(self):
        task = asyncio.create_task(shell.run_command(self.ctx, self.command()))
        job = await self.wait_for_output(background=False)
        self.assertFalse(task.done())
        with self.assertRaises(ModelRetry):
            shell.job_kill(self.ctx, job.id)
        self.registry.move_to_background()
        self.assertIn(job.id, await asyncio.wait_for(task, 2))
        self.assertEqual(self.registry.running(background=True), [job])
        self.release.touch()
        await self.registry.drain()
        self.assertEqual(job.status, "completed")
        self.assertEqual(self.registry.pending_notifications(), [job])

    async def test_job_kill_is_session_local_and_does_not_notify(self):
        await shell.run_command(self.ctx, self.command(), run_in_background=True)
        job = await self.wait_for_output(background=True)
        other = SimpleNamespace(deps=SimpleNamespace(job_registry=background_jobs.JobRegistry("other")))
        with self.assertRaises(ModelRetry):
            shell.job_kill(other, job.id)
        self.assertEqual(job.status, "running")
        # Pydantic AI 也会把同步工具放到工作线程中执行。
        self.assertIn(job.id, await asyncio.to_thread(shell.job_kill, self.ctx, job.id))
        await asyncio.wait_for(self.registry.drain(), 4)
        self.assertEqual(job.status, "killed")
        self.assertFalse(self.registry.kill(job.id))
        self.assertFalse(self.registry.pending_notifications())

    async def test_cancel_foreground_kills_its_process(self):
        task = asyncio.create_task(shell.run_command(self.ctx, self.command()))
        job = await self.wait_for_output(background=False)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(self.registry.drain(), 4)
        self.assertEqual(job.status, "killed")
        self.assertFalse(self.registry.pending_notifications())

    async def test_cancel_during_spawn_reaps_process_before_returning(self):
        # 模拟系统已启动子进程，但还没把句柄交回注册表时按下 Esc。
        spawn = asyncio.create_subprocess_shell
        started = asyncio.get_running_loop().create_future()
        deliver = asyncio.Event()

        async def delayed(*args, **kwargs):
            proc = await spawn(*args, **kwargs)
            started.set_result(proc)
            await deliver.wait()
            return proc

        with patch.object(asyncio, "create_subprocess_shell", delayed):
            task = asyncio.create_task(shell.run_command(self.ctx, self.command()))
            proc = await asyncio.wait_for(started, 4)
            task.cancel()
            deliver.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 4)
        self.assertIsNotNone(proc.returncode)
        self.assertFalse(self.registry.running())

    async def test_spawn_failure_is_a_tool_result_not_a_job(self):
        with patch.object(asyncio, "create_subprocess_shell", side_effect=OSError("unavailable")):
            result = await shell.run_command(self.ctx, self.command(), run_in_background=True)
        self.assertIn("无法执行命令", result)
        self.assertFalse(self.registry.list())

    async def test_foreground_timeout_terminates_command(self):
        with patch.object(shell, "FOREGROUND_TIMEOUT", 0.2):
            result = await asyncio.wait_for(shell.run_command(self.ctx, self.command()), 4)
        self.assertIn("超时", result)
        await asyncio.wait_for(self.registry.drain(), 4)
        self.assertFalse(self.registry.running())
        self.assertFalse(self.registry.pending_notifications())

    async def test_shutdown_terminates_remaining_processes_once(self):
        foreground = await self.registry.spawn_shell(self.command(), background=False)
        background = await self.registry.spawn_shell(self.command(), background=True)
        await self.wait_for_output(background=False)
        await self.wait_for_output(background=True)
        self.assertEqual(await asyncio.to_thread(self.registry.shutdown), 2)
        await asyncio.wait_for(self.registry.drain(), 4)
        self.assertEqual((foreground.status, background.status), ("killed", "killed"))
        self.assertEqual(self.registry.shutdown(), 0)
        self.assertFalse(self.registry.pending_notifications())


@unittest.skipUnless(os.name == "nt", "Windows taskkill 退出竞态")
class WindowsShutdownTests(unittest.TestCase):
    def test_exit_before_asyncio_callback_is_not_a_kill_failure(self):
        # 保持 Popen 句柄有效，模拟 asyncio 尚未更新 returncode 的间隙。
        with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
            child.wait(timeout=5)
            stale = SimpleNamespace(pid=child.pid, returncode=None)
            with patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=128)):
                background_jobs._kill_process_tree(stale)

    def test_live_process_still_reports_taskkill_failure(self):
        with (
            patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=1)),
            patch.object(background_jobs, "windows_process_active", return_value=True),
            self.assertRaisesRegex(OSError, "taskkill"),
        ):
            background_jobs._kill_process_tree(SimpleNamespace(pid=12345, returncode=None))
