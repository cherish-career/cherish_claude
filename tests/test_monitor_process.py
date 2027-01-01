"""用真实的短命令验证监控进程，不访问模型或用户的日志目录。"""
import asyncio
import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import background_jobs


WAIT_FOR_RELEASE = """
from pathlib import Path
import time
print("ready")
deadline = time.monotonic() + 12
while not Path(__file__).with_name("release").exists() and time.monotonic() < deadline:
    time.sleep(0.02)
"""


class MonitorProcessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(background_jobs, "JOBS_ROOT", self.root / "jobs"))
        self.registry = background_jobs.JobRegistry("monitor-session")
        self.release = self.root / "release"
        self.addAsyncCleanup(self.cleanup_jobs)

    async def cleanup_jobs(self):
        try:
            await asyncio.to_thread(self.registry.shutdown)
        finally:
            self.release.touch()
            await asyncio.wait_for(self.registry.drain(), 6)

    def command(self, source):
        worker = self.root / "monitor worker.py"
        worker.write_text("import sys\n" + source, encoding="utf-8")
        args = [sys.executable, "-u", "-X", "utf8", str(worker)]
        return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)

    async def start_live_job(self):
        job = await self.registry.spawn_monitor(self.command(WAIT_FOR_RELEASE), "等待信号", None)
        async with asyncio.timeout(5):
            while not job.pending_events:
                await asyncio.sleep(0.02)
        self.assertEqual(job.status, "running")
        self.assertEqual(job.pending_events, ["ready"])
        return job

    async def test_live_log_is_readable_before_natural_exit(self):
        job = await self.start_live_job()
        self.assertTrue(job.id.startswith("m"))
        self.assertEqual(job.kind, "monitor")
        self.assertTrue(self.registry.owns_log(str(job.log_path)))
        self.assertEqual(job.log_path.read_text(encoding="utf-8"), "ready\n")
        self.release.touch()
        await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual((job.status, job.returncode), ("completed", 0))
        self.assertEqual(len(job.pending_events), 2)
        self.assertIn("exit code 0", job.pending_events[-1])
        self.assertFalse(self.registry.pending_notifications())
        self.assertIsNone(job.kill_func)

    async def test_acknowledging_live_output_keeps_the_later_exit_notice(self):
        job = await self.start_live_job()
        first, = self.registry.pending_updates(idle=True)
        self.assertEqual(first.events, ("ready",))
        first.mark_attempted()
        self.release.touch()
        await asyncio.wait_for(self.registry.drain(), 5)
        self.assertFalse(self.registry.pending_updates(idle=True))
        retry, = self.registry.pending_updates()
        self.assertEqual(retry.events, tuple(job.pending_events))
        first.confirm_notification()
        remaining, = self.registry.pending_updates(idle=True)
        self.assertEqual(len(remaining.events), 1)
        self.assertIn("exit code 0", remaining.events[0])
        remaining.confirm_notification()
        self.assertFalse(self.registry.pending_updates())

    async def test_both_streams_blank_lines_and_unterminated_last_line(self):
        command = self.command("""
print("开始")
print("")
print("  ")
print("失败", file=sys.stderr, end="")
raise SystemExit(7)
""")
        job = await self.registry.spawn_monitor(command, "观察输出", 10)
        await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual((job.status, job.returncode), ("failed", 7))
        self.assertEqual(job.pending_events[:-1], ["开始", "失败"])
        self.assertIn("exit code 7", job.pending_events[-1])
        self.assertEqual(job.log_path.read_text(encoding="utf-8"), "开始\n\n  \n失败\n")
        self.assertFalse(self.registry.pending_notifications())

    async def test_manual_kill_preserves_events_without_a_second_notice(self):
        job = await self.start_live_job()
        self.assertTrue(await asyncio.to_thread(self.registry.kill, job.id))
        await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual(job.status, "killed")
        self.assertIsNotNone(job.returncode)
        self.assertEqual(job.pending_events, ["ready"])
        self.assertFalse(self.registry.pending_notifications())

    async def test_immediate_shutdown_reaps_persistent_process(self):
        job = await self.registry.spawn_monitor(self.command(WAIT_FOR_RELEASE), "立即退出", None)
        self.assertEqual(await asyncio.to_thread(self.registry.shutdown), 1)
        await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual(job.status, "killed")
        self.assertIsNotNone(job.returncode)
        self.assertIsNone(job.kill_func)
        self.assertEqual(self.registry.shutdown(), 0)

    async def test_cancel_running_watcher_reaps_its_process(self):
        job = await self.start_live_job()
        watcher, = self.registry._watchers
        watcher.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(watcher, 5)
        self.assertEqual(job.status, "killed")
        self.assertIsNotNone(job.returncode)
        self.assertIsNone(job.kill_func)
        self.assertEqual(job.pending_events, ["ready"])

    async def test_timeout_stops_a_silent_command(self):
        command = self.command("import time\ntime.sleep(12)")
        job = await self.registry.spawn_monitor(command, "静默命令", 0.25)
        await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual(job.status, "killed")
        self.assertIsNotNone(job.returncode)
        self.assertEqual(len(job.pending_events), 1)
        self.assertIn("超时", job.pending_events[0])
        self.assertFalse(self.registry.pending_notifications())

    async def test_flood_stops_and_drains_a_full_pipe(self):
        command = self.command('sys.stdout.buffer.write(b"event\\n" * 1000000)')
        job = await self.registry.spawn_monitor(command, "持续刷屏", None)
        await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual(job.status, "killed")
        self.assertIsNotNone(job.returncode)
        self.assertEqual(job.dropped_total, background_jobs.MAX_DROPPED_EVENTS)
        self.assertEqual(job.pending_events[:-1], ["event"] * background_jobs.MAX_EVENTS_PER_WINDOW)
        self.assertIn("输出太多", job.pending_events[-1])
        self.assertGreater(job.log_path.read_bytes().count(b"event"), len(job.pending_events))

    async def test_oversized_line_does_not_block_shutdown(self):
        command = self.command('print("first")\nsys.stdout.buffer.write(b"x" * (6 * 1024 * 1024))')
        job = await self.registry.spawn_monitor(command, "超长输出", None)
        await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual(job.status, "killed")
        self.assertIsNotNone(job.returncode)
        self.assertEqual(job.pending_events[:-1], ["first"])
        self.assertIn("单行输出过长", job.pending_events[-1])

    async def test_cancel_during_spawn_reaps_command_and_closes_log(self):
        spawn = asyncio.create_subprocess_shell
        started = asyncio.get_running_loop().create_future()
        deliver = asyncio.Event()

        async def delayed(*args, **kwargs):
            proc = await spawn(*args, **kwargs)
            started.set_result(proc)
            await deliver.wait()
            return proc

        command = self.command(WAIT_FOR_RELEASE)
        with patch.object(asyncio, "create_subprocess_shell", delayed):
            task = asyncio.create_task(self.registry.spawn_monitor(command, "启动中", None))
            proc = await asyncio.wait_for(started, 5)
            task.cancel()
            deliver.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
        self.assertIsNotNone(proc.returncode)
        self.assertEqual(self.registry.list(), [])
        for log in self.root.rglob("*.log"):
            log.unlink()  # Windows 上句柄未关闭时会抛 PermissionError。
