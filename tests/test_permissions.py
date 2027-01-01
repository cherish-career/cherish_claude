"""离线验证权限规则，以及 Agent 真正执行工具前的审批。"""
import asyncio
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic_ai import models
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import permissions
    from background_jobs import Job


class PermissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.path = root / "a.txt"
        self.enterContext(patch("session.STORAGE_ROOT", root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.approve = self.enterContext(patch("permissions.prompt_approval"))
        self.state = main.SessionState()

    def test_mode_cycle(self):
        decide = permissions.compute_decision
        self.assertEqual(permissions.state.mode, permissions.DEFAULT)
        self.assertEqual(decide("read_file", {}), "allow")
        self.assertEqual(decide("job_kill", {"job_id": "b12345678"}), "allow")
        self.assertEqual(decide("mcp__demo__job_kill", {"job_id": "b12345678"}), "ask")
        self.assertEqual(decide("write_file", {}), "ask")
        self.assertEqual(decide("edit_file", {}), "ask")
        self.assertEqual(permissions.cycle_mode(), permissions.ACCEPT_EDITS)
        self.assertEqual(decide("write_file", {}), "allow")
        self.assertEqual(decide("edit_file", {}), "allow")
        self.assertEqual(decide("run_command", {"command": "npm test"}), "ask")
        self.assertEqual(permissions.cycle_mode(), permissions.PLAN)
        self.assertEqual(permissions.state.pre_plan_mode, permissions.ACCEPT_EDITS)
        self.assertEqual(decide("write_file", {}), "deny")
        self.assertEqual(decide("edit_file", {}), "deny")
        self.assertEqual(permissions.cycle_mode(), permissions.AUTO)
        self.assertEqual(decide("write_file", {}), "allow")
        self.assertEqual(decide("edit_file", {}), "allow")
        self.assertEqual(decide("run_command", {"command": "npm test"}), "ask")
        self.assertEqual(permissions.cycle_mode(), permissions.BYPASS)
        self.assertEqual(decide("run_command", {"command": "rm a.txt"}), "allow")
        self.assertEqual(permissions.cycle_mode(), permissions.DEFAULT)

    def test_command_self_check_before_session_allowlist(self):
        def decision(command):
            return permissions.compute_decision("run_command", {"command": command})

        for command in ("dir", "type a.txt", "pwd"):
            self.assertEqual(decision(command), "allow", command)
        permissions.state.session_allowed.add("run_command")
        self.assertEqual(decision("npm test"), "allow")
        for command in ("rm a.txt", "DEL a.txt", "dir & echo hello", "type a.txt > b.txt", "pwd | cat"):
            self.assertEqual(decision(command), "ask", command)

    def test_plan_uses_self_checks_but_ignores_previous_command_approval(self):
        permissions.state.session_allowed.update({"run_command", "monitor"})
        permissions.set_mode(permissions.PLAN)
        for name in ("run_command", "monitor"):
            for command, expected in (
                ("dir", "allow"), ("type a.txt", "allow"),
                ("npm test", "ask"), ("type a.txt > b.txt", "ask"),
            ):
                with self.subTest(name=name, command=command):
                    self.assertEqual(permissions.compute_decision(name, {"command": command}), expected)

    async def ask_tool(self, name, **args):
        """模拟模型先调用工具，再接收工具反馈并回答。"""
        results = []

        async def stream(messages, info):
            last = messages[-1].parts[-1]
            if last.part_kind == "user-prompt":
                tool = DeltaToolCall(name, json.dumps(args), tool_call_id=f"tool-{len(messages)}")
                yield {0: tool}
            else:
                results.append(last)
                yield "收到"

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop("调用工具", self.state)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].part_kind, "tool-return")
        return results[0].content

    async def test_command_gate(self):
        self.approve.return_value = "deny"
        log = self.path.with_suffix(".log")
        log.write_text("列表", encoding="utf-8")
        job = Job(
            id="b12345678", kind="shell", description="dir", log_path=log,
            status="completed", returncode=0, background=False,
        )
        with patch.object(self.state.job_registry, "spawn_shell", return_value=job) as spawn:
            self.assertEqual(await self.ask_tool("run_command", command="dir"), "列表")
            self.approve.assert_not_awaited()
            result = await self.ask_tool("run_command", command="dir & echo hello")
            self.assertIn("拒绝", result)
            spawn.assert_awaited_once_with("dir", background=False)

    async def test_background_command_still_checks_compound_commands_after_grant(self):
        self.approve.side_effect = ["always", "deny"]
        job = Job(
            id="b12345678", kind="shell", description="npm test",
            log_path=self.path.with_suffix(".log"), background=True,
        )
        with patch.object(self.state.job_registry, "spawn_shell", return_value=job) as spawn:
            result = await self.ask_tool("run_command", command="npm test", run_in_background=True)
            self.assertIn(job.id, result)
            self.assertIn(str(job.log_path), result)
            self.assertIn("run_command", permissions.state.session_allowed)
            denied = await self.ask_tool(
                "run_command", command="dir & echo hello", run_in_background=True,
            )
            self.assertIn("拒绝", denied)
            self.assertEqual(self.approve.await_count, 2)
            spawn.assert_awaited_once_with("npm test", background=True)

    async def test_deny_reports_to_model_without_writing(self):
        self.approve.return_value = "deny"
        reply = await self.ask_tool("write_file", path=str(self.path), content="hello")
        self.assertIn("拒绝", reply)
        self.assertTrue(self.state.history[-2].parts[0].metadata["denied"])
        self.assertFalse(self.path.exists())
        self.assertIsNone(self.state.read_file_state.get(str(self.path)))
        self.approve.assert_awaited_once()
        self.assertFalse(permissions.state.session_allowed)

    async def test_once_requires_new_approval_next_time(self):
        self.approve.side_effect = ["once", "deny"]
        await self.ask_tool("write_file", path=str(self.path), content="hello")
        reply = await self.ask_tool("write_file", path=str(self.path), content="changed")
        self.assertIn("拒绝", reply)
        self.assertEqual(self.approve.await_count, 2)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "hello")

    async def test_two_writes_in_one_response_wait_for_separate_decisions(self):
        events = []
        other = self.path.with_name("b.txt")

        async def approve(name, args):
            path = Path(args["path"]).name
            events.append(("start", path))
            await asyncio.sleep(0)
            events.append(("end", path))
            return "once" if path == "b.txt" else "deny"

        async def stream(messages, info):
            if messages[-1].parts[-1].part_kind == "user-prompt":
                first = json.dumps({"path": str(self.path), "content": "a"})
                second = json.dumps({"path": str(other), "content": "b"})
                yield {
                    0: DeltaToolCall("write_file", first, tool_call_id="a"),
                    1: DeltaToolCall("write_file", second, tool_call_id="b"),
                }
            else:
                yield "完成"

        self.approve.side_effect = approve
        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop("写两个文件", self.state)
        self.assertEqual(events, [("start", "a.txt"), ("end", "a.txt"), ("start", "b.txt"), ("end", "b.txt")])
        self.assertFalse(self.path.exists())
        self.assertEqual(other.read_text(encoding="utf-8"), "b")

    async def test_always_expires_when_session_changes(self):
        self.approve.return_value = "always"
        await self.ask_tool("write_file", path=str(self.path), content="first")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "first")
        await self.ask_tool("write_file", path=str(self.path), content="second")
        self.approve.assert_awaited_once()
        self.assertEqual(self.path.read_text(encoding="utf-8"), "second")
        self.assertEqual(permissions.state.session_allowed, {"write_file"})
        permissions.state.mode = permissions.ACCEPT_EDITS
        await main.handle_command("/new", self.state)
        self.assertFalse(permissions.state.session_allowed)
        self.assertEqual(permissions.state.mode, permissions.ACCEPT_EDITS)
