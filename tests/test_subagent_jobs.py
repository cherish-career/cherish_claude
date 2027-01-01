"""验证子 Agent 的后台生命周期和嵌套命令清理，无需模型或网络。"""
import asyncio
import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import background_jobs


class SubagentJobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "jobs"
        self.enterContext(patch.object(background_jobs, "JOBS_ROOT", self.root))
        self.registry = background_jobs.JobRegistry("parent")
        self.addAsyncCleanup(self.cleanup_jobs)

    async def cleanup_jobs(self):
        try:
            await asyncio.to_thread(self.registry.shutdown)
        finally:
            await asyncio.wait_for(self.registry.drain(), 5)

    async def test_parallel_agents_report_independently_and_wait_for_confirmation(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def report(job):
            started.set()
            await release.wait()
            job.result = "调查完成"

        async def fail(job):
            await started.wait()
            raise RuntimeError("敏感错误正文")

        first = await self.registry.spawn_agent("调查", report)
        second = await self.registry.spawn_agent("复核", fail)
        self.assertRegex(first.id, r"^a[a-z0-9]{8}$")
        self.assertEqual(first.kind, "agent")
        self.assertEqual(first.log_path, self.root / "parent" / f"{first.id}.log")
        self.assertTrue(self.registry.owns_log(str(first.log_path)))
        self.assertNotEqual(first.log_path, second.log_path)
        async with asyncio.timeout(4):
            while second.status == "running":
                await asyncio.sleep(0.01)
        self.assertEqual(second.status, "failed")
        self.assertIn("RuntimeError", second.result)
        self.assertNotIn("敏感错误正文", second.result + second.log_path.read_text(encoding="utf-8"))
        self.assertEqual(self.registry.running(background=True), [first])
        self.assertEqual(self.registry.pending_notifications(), [second])
        release.set()
        await self.registry.drain()
        self.assertEqual((first.status, first.result), ("completed", "调查完成"))
        self.assertIn("子 Agent", first.summary())
        self.assertIsNone(first.kill_func)
        self.assertFalse(self.registry.kill(first.id))
        self.assertEqual(self.registry.pending_notifications(), [first, second])
        self.assertFalse(first.notified or second.notified)

    async def test_kill_before_first_step_does_not_run_or_notify(self):
        run = AsyncMock()
        job = await self.registry.spawn_agent("排队", run)
        self.assertTrue(self.registry.kill(job.id))
        await self.registry.drain()
        run.assert_not_awaited()
        self.assertEqual(job.status, "killed")
        self.assertIsNone(job.kill_func)
        self.assertFalse(self.registry.pending_notifications())

    async def test_worker_thread_kill_waits_for_agent_to_stop_nested_shell(self):
        started = asyncio.get_running_loop().create_future()
        args = [sys.executable, "-c", "import time; time.sleep(15)"]
        command = subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)

        async def run(job):
            child = self.registry.child(job)
            try:
                shell = await child.spawn_shell(command)
                started.set_result((child, shell))
                await asyncio.Event().wait()
            finally:
                await asyncio.to_thread(child.shutdown)
                await child.drain()

        job = await self.registry.spawn_agent("运行测试", run)
        child, shell = await asyncio.wait_for(started, 4)
        self.assertEqual(shell.log_path.parent, self.root / "parent" / job.id)
        self.assertTrue(child.owns_log(str(shell.log_path)))
        self.assertFalse(self.registry.owns_log(str(shell.log_path)))
        self.assertFalse(self.registry.kill(shell.id))
        self.assertTrue(await asyncio.to_thread(self.registry.kill, job.id))
        await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual((job.status, shell.status), ("killed", "killed"))
        self.assertIsNotNone(shell.returncode)
        self.assertFalse(self.registry.pending_notifications())
        self.assertFalse(child.pending_notifications())

    async def test_cancelled_drain_does_not_interrupt_shutdown_cleanup(self):
        ready = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def run(job):
            try:
                ready.set()
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await release.wait()
                finished.set()

        job = await self.registry.spawn_agent("清理", run)
        try:
            await asyncio.wait_for(ready.wait(), 3)
            waiter = asyncio.create_task(self.registry.drain())
            self.assertEqual(await asyncio.to_thread(self.registry.shutdown), 1)
            await asyncio.wait_for(cleaning.wait(), 3)
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
        finally:
            release.set()
        await self.registry.drain()
        self.assertTrue(finished.is_set())
        self.assertEqual(job.status, "killed")
        self.assertEqual(self.registry.shutdown(), 0)

    async def test_log_paths_are_scoped_to_owned_jobs_and_never_overwrite(self):
        run = AsyncMock()
        with self.assertRaises(OSError):
            await background_jobs.JobRegistry("../outside").spawn_agent("无效", run)
        run.assert_not_called()
        job = await self.registry.spawn_agent("正常", run)
        await self.registry.drain()
        other = background_jobs.JobRegistry("other")
        with self.assertRaises(ValueError):
            other.child(job)
        job.log_path.write_text("旧日志", encoding="utf-8")
        with patch.object(background_jobs, "_new_job_id", return_value=job.id):
            with self.assertRaises(FileExistsError):
                await self.registry.spawn_agent("重名", run)
        self.assertEqual(job.log_path.read_text(encoding="utf-8"), "旧日志")
        self.assertIs(self.registry.get(job.id), job)
