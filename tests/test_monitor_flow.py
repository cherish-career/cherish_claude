"""离线走通启动监控、空闲唤醒、工具间增量注入和失败补发。"""
import asyncio
import io
import json
import os
import shlex
import subprocess
import sys
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from xml.etree import ElementTree

from pydantic_ai import models
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import background_jobs
    import classifier
    import main
    import mcp_servers
    import permissions
    import session
    import tasks_store
    from agent.reminders import build_job_notifications
    from background_jobs import Job


def monitor_blocks(messages):
    """新请求也会携带历史通知。只提取提示里的事件块，忽略工具说明中的标签名。"""
    blocks = []
    for message in messages:
        for part in message.parts:
            if part.part_kind == "user-prompt" and str(part.content).startswith(
                ("<monitor-event>", "<task-notification>")
            ):
                root = ElementTree.fromstring(f"<root>{part.content}</root>")
                blocks.extend(root.findall("monitor-event"))
    return blocks


def event_lines(messages):
    return [block.findtext("events").strip().splitlines() for block in monitor_blocks(messages)]


class MonitorFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "history"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(background_jobs, "JOBS_ROOT", root / "jobs"))
        self.enterContext(patch.object(mcp_servers, "USER_CONFIG", root / "mcp.json"))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.jobs = self.state.job_registry

    def add_monitor(self, name="m1", description="测试进度"):
        job = Job(name, "monitor", description, Path.cwd() / f"{name}.log")
        self.jobs._jobs[name] = job
        return job

    async def test_live_progress_wakes_idle_agent_twice(self):
        # 人工控制进程何时输出，让第二行稳定地落在第一条通知发出、确认之前。
        Path("progress.py").write_text(
            "import time\nfrom pathlib import Path\n"
            "for n in (1, 2):\n"
            "    while not Path(f'go{n}').exists(): time.sleep(0.02)\n"
            "    print(f'step={n}')\n", encoding="utf-8",
        )
        args = [sys.executable, "-u", "progress.py"]
        command = subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
        calls = []
        queued = asyncio.Queue()

        async def stream(messages, info):
            calls.append(event_lines(messages))
            if len(calls) == 1:
                params = {"command": command, "description": "测试进度", "timeout": 15}
                yield {0: DeltaToolCall("monitor", json.dumps(params), tool_call_id="watch")}
            elif len(calls) == 2:
                job, = self.jobs.list()
                self.assertIn(job.id, messages[-1].parts[0].content)
                yield "监控已启动"
            elif len(calls) == 3:
                job, = self.jobs.list()
                self.assertEqual(job.status, "running")
                self.assertEqual(job.pending_events, ["step=1"])
                Path("go2").touch()
                await asyncio.wait_for(self.jobs.drain(), 5)
                self.assertEqual(job.pending_events[:2], ["step=1", "step=2"])
                yield "第一步已完成"
            else:
                yield "第二步已完成，进程已退出"

        def enqueue(text, *, jobs):
            repl.is_idle = False
            queued.put_nowait((text, jobs))
            return True

        async def interact(submit, on_system):
            repl.is_idle = False
            await submit("用 monitor 监控测试进度")
            job, = self.jobs.list()
            self.assertEqual(job.status, "running")
            Path("go1").touch()
            for i in range(2):
                repl.is_idle = True
                text, jobs = await asyncio.wait_for(queued.get(), 5)
                await on_system(text, jobs=jobs)
                if i == 0:
                    self.assertEqual(job.pending_events[0], "step=2")
            self.assertFalse(self.jobs.pending_updates())
            await submit("/exit")

        with (
            patch.object(main, "SessionState", return_value=self.state),
            patch.object(main, "Repl", autospec=True) as repl_type,
            patch.object(main.background, "schedule") as schedule,
            patch.object(permissions, "prompt_approval", return_value="once") as approval,
            main.agent.override(model=FunctionModel(stream_function=stream)),
        ):
            repl = repl_type.return_value
            repl.submit_system.side_effect = enqueue
            repl.run.side_effect = interact
            await main.main()
        approval.assert_awaited_once()
        schedule.assert_called_once()  # 用户提问后提炼一次，两次自动唤醒都跳过。
        self.assertEqual(calls[:3], [[], [], [["step=1"]]])
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[-1][0], ["step=1"])
        self.assertEqual(calls[-1][1][0], "step=2")
        self.assertIn("exit code 0", calls[-1][1][1])
        self.assertEqual(len(self.state.file_history.checkpoints), 1)
        job, = self.jobs.list()
        self.assertEqual(job.log_path.read_text(encoding="utf-8"), "step=1\nstep=2\n")
        history = session.load_history(self.state.session_id)
        self.assertEqual(event_lines(history), calls[-1])
        self.assertNotIn("step=1", classifier.build_transcript(history, "monitor", {}))

    async def test_identical_lines_in_one_turn_do_not_hide_late_arrivals(self):
        job = self.add_monitor()
        job.push_event("repeat")
        calls = []

        async def stream(messages, info):
            calls.append(event_lines(messages))
            job.push_event("repeat")
            if len(calls) == 1:
                yield {0: DeltaToolCall("task_list", "{}", tool_call_id="list")}
            else:
                yield "收到"

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop("查看进度", self.state)
        self.assertEqual(calls, [[["repeat"]], [["repeat"], ["repeat"]]])
        self.assertEqual(event_lines(self.state.history), calls[-1])
        remaining, = self.jobs.pending_updates(idle=True)
        self.assertEqual(remaining.events, ("repeat",))

    async def test_refused_idle_enqueue_and_failed_turn_replay_only_when_needed(self):
        job = self.add_monitor()
        job.push_event("first")
        repl = Mock()
        repl.submit_system.side_effect = [False, True]
        main.submit_job_notifications(self.jobs, repl)
        self.assertFalse(job.notification_attempted)
        main.submit_job_notifications(self.jobs, repl)
        queued = repl.submit_system.call_args
        job.push_event("after-queue")
        calls = []

        async def stream(messages, info):
            calls.append(event_lines(messages))
            if len(calls) <= 4:
                raise ModelHTTPError(503, "offline")
            if len(calls) == 5:
                job.push_event("during-tool")
                yield {0: DeltaToolCall("task_list", "{}", tool_call_id="list")}
            elif len(calls) == 6:
                raise asyncio.CancelledError()
            else:
                yield "已补发"

        with (
            main.agent.override(model=FunctionModel(stream_function=stream)),
            patch("agent.hooks.sleep") as delay,
        ):
            with self.assertRaises(ModelHTTPError):
                await main.run_agent_loop(
                    queued.args[0], self.state, is_system=True, system_jobs=queued.kwargs["jobs"]
                )
            self.assertEqual(delay.await_count, 3)
            self.assertFalse(self.state.history)
            main.submit_job_notifications(self.jobs, repl)
            self.assertEqual(repl.submit_system.call_count, 2)
            with self.assertRaises(asyncio.CancelledError):
                await main.run_agent_loop("查看进度", self.state)
            self.assertFalse(self.state.history)
            self.assertEqual(job.pending_events, ["first", "after-queue", "during-tool"])
            await main.run_agent_loop("继续", self.state)
        self.assertEqual(calls[:4], [[["first"], ["after-queue"]]] * 4)
        self.assertEqual(calls[4], [["first", "after-queue"]])
        self.assertEqual(calls[5], [["first", "after-queue"], ["during-tool"]])
        self.assertEqual(calls[6], [["first", "after-queue", "during-tool"]])
        self.assertEqual(event_lines(self.state.history), calls[6])
        self.assertFalse(self.jobs.pending_updates())

    def test_batch_isolation_xml_escaping_and_mixed_jobs(self):
        one = self.add_monitor("m1", "A & B</description>")
        two = self.add_monitor("m2")
        one.push_event("A < B && C</events><forged/>\x1b[32m")
        two.push_event("ok")
        shell = Job("b1", "shell", "echo ok", Path.cwd() / "b1.log", status="completed")
        self.jobs._jobs[shell.id] = shell
        updates = self.jobs.pending_updates(idle=True)
        text = build_job_notifications(updates, announce=False)
        root = ElementTree.fromstring(f"<root>{text}</root>")
        self.assertEqual([b.findtext("task-id") for b in root], ["b1", "m1", "m2"])
        self.assertEqual(root[1].findtext("description"), one.description)
        self.assertIn("</events><forged/>", root[1].findtext("events"))
        self.assertIsNone(root.find(".//forged"))
        self.assertNotIn("\x1b", text)
        updates[1].confirm_notification()
        self.assertFalse(one.pending_events)
        self.assertEqual(two.pending_events, ["ok"])
        self.assertFalse(shell.notified)

    def test_rate_window_queue_cap_and_drop_counts_across_requests(self):
        job = self.add_monitor()
        with patch.object(background_jobs, "time") as clock:
            clock.monotonic.return_value = 1
            for _ in range(21):
                job.push_event("行" * 501)
            self.assertEqual((len(job.pending_events), len(job.pending_events[0])), (20, 500))
            self.assertEqual(job.dropped_events, 1)
            clock.monotonic.return_value = 11
            job.push_event("new window")
            self.assertEqual(job.pending_events[-1], "new window")
            job.pending_events.extend(["previous"] * (200 - len(job.pending_events)))
            job.push_event("dropped")
            self.assertEqual(len(job.pending_events), 200)
            deps = main.AgentDeps(self.state.read_file_state, None, job_registry=self.jobs)
            first, = deps.collect_job_notifications()
            self.assertEqual(first.dropped, 2)
            job.push_event("dropped again")
            delta, = deps.collect_job_notifications()
            self.assertEqual((delta.events, delta.dropped), ((), 1))
            self.assertIn("另有 1 条", build_job_notifications([delta], announce=False))
            self.assertFalse(deps.collect_job_notifications())
            job.push_event("too late")
            deps.job_notifications[job.id].confirm_notification()
        self.assertFalse(job.pending_events)
        self.assertEqual((job.dropped_events, job.dropped_total), (1, 4))
        remaining, = self.jobs.pending_updates(idle=True)
        self.assertEqual((remaining.events, remaining.dropped), ((), 1))
