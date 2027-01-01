"""离线检查主 Agent 的监控工具、审批、参数和任务显示。"""
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import DummyInput
from prompt_toolkit.output import DummyOutput
from pydantic_ai import models
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import permissions
    from agent import AgentDeps, ReadFileState
    from agent.tools import monitor
    from background_jobs import Job
    from ui.input_ui import Repl


class MonitorToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch("session.STORAGE_ROOT", root / "projects"))
        self.enterContext(patch("tasks_store._data_root", return_value=root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.registry = self.state.job_registry
        self.job = Job("m12345678", "monitor", "测试进度", root / "progress.log")
        self.spawn = self.enterContext(patch.object(self.registry, "spawn_monitor", return_value=self.job))
        self.ctx = SimpleNamespace(deps=AgentDeps(ReadFileState(), None, job_registry=self.registry))

    async def test_model_sees_schema_and_denied_call_never_starts(self):
        permissions.state.session_allowed.add("run_command")
        results = []

        async def stream(messages, info):
            if len(messages) == 1:
                tool, = [t for t in info.function_tools if t.name == "monitor"]
                self.assertTrue(tool.sequential)
                schema = tool.parameters_json_schema
                self.assertEqual(set(schema["required"]), {"command", "description"})
                self.assertEqual(schema["properties"]["timeout"]["default"], 300)
                self.assertIs(schema["properties"]["persistent"]["default"], False)
                args = {"command": "npm test", "description": "测试进度"}
                yield {0: DeltaToolCall("monitor", json.dumps(args), tool_call_id="m1")}
            else:
                results.append(messages[-1].parts[0].content)
                yield "已停止"

        with (
            patch.object(permissions, "prompt_approval", return_value="deny") as approval,
            main.agent.override(model=FunctionModel(stream_function=stream)),
        ):
            await main.run_agent_loop("监控测试进度", self.state)
        approval.assert_awaited_once()
        self.assertIn("拒绝", results[0])
        self.spawn.assert_not_awaited()

    def test_monitor_self_check_precedes_its_own_session_grant(self):
        decide = permissions.compute_decision
        self.assertEqual(decide("monitor", {"command": "dir"}), "allow")
        permissions.state.session_allowed.add("monitor")
        self.assertEqual(decide("monitor", {"command": "npm test"}), "allow")
        self.assertEqual(decide("run_command", {"command": "npm test"}), "ask")
        for command in ("del a.txt", "dir | findstr error", "echo ok > file"):
            self.assertEqual(decide("monitor", {"command": command}), "ask", command)

    async def test_default_custom_and_persistent_timeouts(self):
        for options, timeout in (
            ({}, 300), ({"timeout": 30}, 30), ({"persistent": True, "timeout": 30}, None),
        ):
            with self.subTest(options=options):
                result = await monitor(self.ctx, "npm test", self.job.description, **options)
                self.spawn.assert_awaited_once_with("npm test", self.job.description, timeout)
                self.spawn.reset_mock()
                for text in (self.job.id, str(self.job.log_path), "<monitor-event>", "job_kill"):
                    self.assertIn(text, result)

    async def test_invalid_arguments_request_correction_before_spawn(self):
        for args in ((" ", "进度"), ("dir", ""), ("dir", "进度", 0), ("dir", "进度", -1, True)):
            with self.subTest(args=args), self.assertRaises(ModelRetry):
                await monitor(self.ctx, *args)
        self.spawn.assert_not_awaited()

    async def test_unavailable_registry_and_subagent_cannot_start_monitor(self):
        self.ctx.deps.subagent_job = Job("a12345678", "agent", "调查", Path("child.log"))
        self.assertIn("[错误]", await monitor(self.ctx, "dir", "目录"))
        self.ctx.deps.subagent_job = None
        self.ctx.deps.job_registry = None
        self.assertIn("[错误]", await monitor(self.ctx, "dir", "目录"))
        self.spawn.assert_not_awaited()

    async def test_status_counts_running_monitors_and_jobs_keeps_log(self):
        jobs = [self.job, Job("b12345678", "shell", "测试", Path("test.log"))]
        with (
            create_app_session(input=DummyInput(), output=DummyOutput()),
            patch.object(self.registry, "running", return_value=jobs),
        ):
            line = Repl(self.state)._mode_line().value
            self.assertIn("1 monitor", line)
            self.assertIn("1 shell", line)
        self.job.status = "killed"
        with patch.object(self.registry, "list", return_value=jobs), main.console.capture() as output:
            await main.handle_command("/jobs", self.state)
        for text in ("monitor", self.job.id, "killed", self.job.description, self.job.log_path.name):
            self.assertIn(text, output.get().replace("\n", ""))
