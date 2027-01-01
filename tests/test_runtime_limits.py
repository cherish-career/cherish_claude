"""后台资源上限、恢复送达、协作范围和分支隔离。不发起外部请求。"""
import asyncio
import json
import os
import shlex
import subprocess
import sys
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree

from pydantic_ai import models
from pydantic_ai.messages import (
    ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel

import background_jobs
from background_jobs import JobRegistry, check_write_scope
from job_storage import JobLog

with patch.dict(os.environ, API_KEY="offline-test"):
    import btw
    import fork
    import permissions
    import session
    import subagents
    from agent import AgentDeps, ReadFileState
    from agent.reminders import build_job_notifications
    from agent.tools import run_agent


def command(*args):
    return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(root))
        self.enterContext(patch.object(background_jobs, "JOBS_ROOT", root / "jobs"))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "history"))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.dict(
            os.environ, CODING_AGENT_SUBAGENT_CONCURRENCY="1", CODING_AGENT_SUBAGENT_QUEUE="2",
            CODING_AGENT_MAX_PROCESSES="1",
        ))
        self.registry = JobRegistry("session")
        self.ctx = SimpleNamespace(deps=AgentDeps(ReadFileState(), None, job_registry=self.registry))
        self.addAsyncCleanup(self.shutdown)

    async def shutdown(self):
        await asyncio.to_thread(self.registry.shutdown)
        await asyncio.wait_for(self.registry.drain(), 5)

    async def test_bounded_fifo_and_cancel_queued_worker(self):
        ready = asyncio.Event()
        release = asyncio.Event()
        order = []

        async def work(job):
            order.append(job.description)
            ready.set()
            await release.wait()

        await self.registry.spawn_agent("first", work)
        await asyncio.wait_for(ready.wait(), 2)
        second = await self.registry.spawn_agent("second", work)
        third = await self.registry.spawn_agent("third", work)
        self.assertTrue(self.registry.busy)
        with self.assertRaisesRegex(OSError, "队列已满"):
            await self.registry.spawn_agent("fourth", work)
        self.assertTrue(second.queued and third.queued)
        self.assertTrue(self.registry.kill(second.id))
        release.set()
        await self.registry.drain()
        self.assertEqual(order, ["first", "third"])
        self.assertFalse(self.registry.busy)
        self.assertEqual(second.status, "killed")
        self.assertFalse(third.queued)

    async def test_shell_and_nested_commands_share_capacity_until_reaped(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def managed(parent):
            child = self.registry.child(parent)
            try:
                await child.spawn_shell(command(sys.executable, "-c", "import time; time.sleep(5)"))
                started.set()
                await release.wait()
            finally:
                await asyncio.to_thread(child.shutdown)
                await child.drain()

        await self.registry.spawn_agent("parent", managed)
        await asyncio.wait_for(started.wait(), 3)
        with self.assertRaisesRegex(OSError, "并发上限"):
            await self.registry.spawn_monitor("echo ignore", "blocked", None)
        release.set()
        await self.registry.drain()
        job = await self.registry.spawn_shell("echo free")
        await self.registry.drain()
        self.assertEqual(job.status, "completed")

    async def test_timeout_releases_agent_capacity_and_reports_once(self):
        slow = asyncio.Event()
        with patch.dict(os.environ, CODING_AGENT_SUBAGENT_TIMEOUT="1"):
            first = await self.registry.spawn_agent("slow", lambda job: slow.wait())
            fast = await self.registry.spawn_agent("fast", AsyncMock())
            await asyncio.wait_for(self.registry.drain(), 4)
        self.assertEqual(first.status, "failed")
        self.assertIn("超时", first.result)
        self.assertEqual(fast.status, "completed")
        self.assertEqual(self.registry.pending_notifications(), [first, fast])

    async def test_process_tree_timeout_reaps_descendant_and_releases_slot(self):
        # 用父子两层 Python 子进程验证 Windows taskkill /T 和 POSIX 进程组。
        Path("child.py").write_text(
            "from pathlib import Path\nimport time\n"
            "Path('ready').touch()\ntime.sleep(2.8)\nPath('orphan').touch()\n",
            encoding="utf-8",
        )
        Path("parent.py").write_text(
            "import subprocess, sys\nsubprocess.run([sys.executable, 'child.py'])\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, CODING_AGENT_SHELL_TIMEOUT="2"):
            job = await self.registry.spawn_shell(command(sys.executable, "parent.py"))
            await asyncio.wait_for(self.registry.drain(), 6)
        self.assertTrue(Path("ready").exists())
        self.assertEqual(job.status, "failed")
        self.assertIn("超时", job.result)
        await asyncio.sleep(1.2)
        self.assertFalse(Path("orphan").exists())
        self.assertFalse(self.registry.busy)

    async def test_restart_keeps_unconfirmed_monitor_events_and_job_results(self):
        agent = await self.registry.spawn_agent("worker", AsyncMock())
        monitor = await self.registry.spawn_monitor("echo event", "monitor", 3)
        await self.registry.drain()
        for item in self.registry.pending_updates():
            item.mark_attempted()
        recovered = JobRegistry("session")
        self.assertFalse(recovered.pending_updates(idle=True))
        self.assertFalse(recovered.busy)
        job, batch = recovered.pending_updates()
        self.assertEqual(job.id, agent.id)
        self.assertEqual(batch.id, monitor.id)
        self.assertIn("event", batch.events[0])
        job.confirm_notification()
        batch.confirm_notification()
        self.assertFalse(JobRegistry("session").pending_updates())

    async def test_unknown_pid_never_replayed_and_corrupt_state_is_isolated(self):
        job = await self.registry.spawn_agent("检查", AsyncMock())
        await self.registry.drain()
        path = job.log_path.with_suffix(".job.json")
        data = json.loads(path.read_text(encoding="utf-8"))
        data.update(status="running", owner=-1)
        path.write_text(json.dumps(data), encoding="utf-8")
        (path.parent / "b12345678.job.json").write_bytes(b"{")
        with patch.object(asyncio, "create_subprocess_shell") as start:
            registry = JobRegistry("session")
        start.assert_not_called()
        restored, = registry.pending_updates()
        self.assertEqual(restored.status, "failed")
        self.assertIn("中断", restored.result)
        self.assertIsNone(restored.kill_func)

    async def test_monitor_aggregates_only_adjacent_duplicates_and_preserves_ack_boundaries(self):
        job = await self.registry.spawn_monitor("echo ok", "聚合", 3)
        await self.registry.drain()
        job.pending_events[:] = ["same"] * 8 + ["different", "same"]
        batch, = self.registry.pending_updates()
        output = build_job_notifications([batch], announce=False)
        lines = ElementTree.fromstring(output).findtext("events").strip().splitlines()
        self.assertEqual(lines, ["same（连续 8 次）", "different", "same"])
        job.push_event("same")
        batch.confirm_notification()
        self.assertEqual(job.pending_events, ["same"])

    def test_rotation_is_bounded_and_private_material_is_masked(self):
        path = Path("test.log")
        with patch.dict(os.environ, CODING_AGENT_JOB_LOG_BYTES="128", CODING_AGENT_JOB_LOG_BACKUPS="2"):
            with JobLog(path) as log:
                for i in range(10):
                    log.write(str(i) * 140)
                log.write("password=hidden-value\n")
                log.write("-----BEGIN " + "PRIVATE KEY-----\n")
                log.write("private-content\n")
                log.write("-----END PRIVATE KEY-----\n")
        logs = list(Path.cwd().glob("test.log*"))
        self.assertEqual(len(logs), 3)
        for log in logs:
            self.assertLessEqual(log.stat().st_size, 128)
            text = log.read_text(encoding="utf-8")
            self.assertNotIn("hidden-value", text)
            self.assertNotIn("private-content", text)
        self.assertIn("[REDACTED]", path.read_text(encoding="utf-8"))

    async def test_scope_is_reserved_until_job_finishes(self):
        done = asyncio.Event()
        one = await self.registry.spawn_agent("one", lambda job: done.wait(), write_scope=["src"])
        with self.assertRaisesRegex(ValueError, "重叠"):
            await self.registry.spawn_agent("two", AsyncMock(), write_scope=["src/util.py"])
        free = await self.registry.spawn_agent("free", AsyncMock())
        self.assertIsNone(check_write_scope(one, {"path": "src/util.py"}))
        self.assertIn("超出", check_write_scope(one, {"path": "src/../other.txt"}))
        self.assertIn("负责", check_write_scope(free, {"path": "src/util.py"}))
        done.set()
        await self.registry.drain()
        self.assertIsNone(check_write_scope(free, {"path": "src/util.py"}))

    async def test_structured_report_and_scope_are_applied_to_real_tool_requests(self):
        permissions.set_mode(permissions.ACCEPT_EDITS)

        async def model(messages, info):
            if len(messages) == 1:
                args = {"path": "unassigned.txt", "content": "blocked"}
                return ModelResponse([ToolCallPart("write_file", args)])
            self.assertTrue(messages[-1].parts[-1].metadata["denied"])
            return ModelResponse([TextPart("没有改动")])

        with subagents.get_agent_type("general").agent.override(model=FunctionModel(model)):
            await run_agent(self.ctx, "worker", "修改文件", write_scope=["allowed.txt"])
            await self.registry.drain()
        job, = self.registry.list()
        self.assertFalse(Path("unassigned.txt").exists())
        self.assertEqual(job.result, "没有改动")
        xml = ElementTree.fromstring(build_job_notifications([job], announce=False))
        report = json.loads(xml.findtext("agent-report"))
        self.assertEqual(report["requests"], 2)
        self.assertEqual(report["role"], "general")
        self.assertEqual(report["outcome"], "completed")

    async def test_token_budget_stops_before_tool_executes(self):
        permissions.set_mode(permissions.ACCEPT_EDITS)

        async def model(messages, info):
            return ModelResponse([ToolCallPart("write_file", {"path": "stop.txt", "content": "no"})])

        with (
            patch.dict(os.environ, CODING_AGENT_SUBAGENT_TOKENS="1"),
            subagents.get_agent_type("general").agent.override(model=FunctionModel(model)),
        ):
            await run_agent(self.ctx, "限制", "任务")
            await self.registry.drain()
        job, = self.registry.list()
        self.assertFalse(Path("stop.txt").exists())
        self.assertEqual(job.report["outcome"], "partial")
        self.assertIn("Token", job.result)

    async def test_repeated_calls_stop_only_the_offending_worker(self):
        Path("code.py").write_text("pass", encoding="utf-8")

        async def model(messages, info):
            return ModelResponse([ToolCallPart("read_file", {"path": "code.py"})])

        with (
            patch.dict(os.environ, CODING_AGENT_REPEAT_LIMIT="2"),
            subagents.get_agent_type("explore").agent.override(model=FunctionModel(model)),
        ):
            await run_agent(self.ctx, "reader", "检查代码", "explore")
            await self.registry.drain()
        job, = self.registry.list()
        self.assertEqual(job.report["outcome"], "partial", job.result)
        self.assertEqual(job.report["requests"], 2)
        self.assertIn("重复", job.result)
        self.assertFalse(self.ctx.deps.guard.recent)

    def test_btw_history_budget_keeps_complete_latest_exchanges(self):
        pairs = [("1", "abc"), ("2", "xyz"), ("3", "yes")]
        with patch.dict(os.environ, CODING_AGENT_BTW_HISTORY_TURNS="2"):
            self.assertEqual(btw._recent(pairs), pairs[-2:])
        with patch.dict(os.environ, CODING_AGENT_BTW_HISTORY_CHARS="6"):
            self.assertEqual(btw._recent(pairs), pairs[-1:])

    def test_fork_trims_whole_turns_and_excludes_private_data(self):
        history = [
            ModelRequest([UserPromptPart("old" * 1000)]),
            ModelResponse([TextPart("old")]),
            ModelRequest([UserPromptPart("question")]),
            ModelResponse([ToolCallPart("read_file", {"path": ".env.local"}, "private")]),
            ModelRequest([ToolReturnPart("read_file", "do-not-inherit", "private")]),
        ]
        with patch.dict(os.environ, CODING_AGENT_FORK_HISTORY_CHARS="200"):
            branch = fork.close_pending_tool_calls(history, lambda _: "pending")
        self.assertTrue(branch[0].metadata["history_trimmed"])
        self.assertNotIn("oldold", str(branch))
        self.assertNotIn("do-not-inherit", str(branch))
        self.assertIn("do-not-inherit", str(history))
        self.assertEqual(branch[-1].parts[0].tool_call_id, "private")
        parent = ReadFileState()
        for path in (".env.local", "redacted.py", "source.py"):
            body = "password=placeholder" if path == "redacted.py" else "text"
            parent.record(path, body, version=(1, b"v1"))
        copied = fork._copy_reads(parent)
        self.assertEqual(copied.paths(), [str(Path("source.py").absolute())])
        self.assertIsNot(copied.get("source.py"), parent.get("source.py"))
