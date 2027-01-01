"""离线验证子 Agent 的工具边界、自动审查、人工审批和取消。"""
import asyncio
import os
import unittest
from collections import deque
from contextlib import chdir, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic_ai import models
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, UserPromptPart

with patch.dict(os.environ, API_KEY="offline-test"):
    import classifier
    import permissions
    from agent import sub_permissions as gate
    from background_jobs import Job


class SubagentPermissionsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(patch.object(gate, "PENDING_APPROVALS", deque()))
        self.job = Job("a12345678", "agent", "检查测试", Path("unused.log"))
        self.ctx = SimpleNamespace(
            deps=SimpleNamespace(subagent_job=self.job, subagent_type="general"),
            model=object(), messages=[],
        )
        self.handler = AsyncMock(return_value="执行成功")
        self.classify = self.enterContext(patch.object(classifier, "classify"))

    async def invoke(self, name, **args):
        call = ToolCallPart(name, args, tool_call_id="pending")
        return await gate.check_sub_permission(
            self.ctx, call=call, tool_def=None, args=args, handler=self.handler,
        )

    async def test_delegation_does_not_grant_the_selected_agent_write_permission(self):
        self.assertEqual(permissions.compute_decision("run_agent", {}), "allow")
        self.assertEqual(permissions.compute_decision("mcp__demo__run_agent", {}), "ask")
        task = asyncio.create_task(self.invoke("write_file", path="report.md", content="通过"))
        await asyncio.sleep(0)
        self.handler.assert_not_awaited()
        req = gate.pop_pending_approval()
        self.assertIs(req.job, self.job)
        self.assertEqual(req.tool_name, "write_file")
        self.assertEqual(req.args, {"path": "report.md", "content": "通过"})
        req.future.set_result("always")
        self.assertEqual(await task, "执行成功")
        self.assertEqual(permissions.compute_decision("write_file", {"path": "report.md"}), "allow")
        self.assertEqual(permissions.compute_decision("write_file", {"path": "other.md"}), "ask")
        self.assertEqual(permissions.compute_decision("edit_file", {}), "ask")
        self.handler.assert_awaited_once_with(req.args)

    async def test_approval_queue_matches_each_reply_to_its_request(self):
        self.ctx.deps.subagent_type = "reviewer"
        first = asyncio.create_task(self.invoke("run_command", command="npm test"))
        second = asyncio.create_task(self.invoke("run_command", command="npm build"))
        await asyncio.sleep(0)
        one, two = gate.pop_pending_approval(), gate.pop_pending_approval()
        self.assertEqual(one.args["command"], "npm test")
        self.assertEqual(two.args["command"], "npm build")
        self.assertIsNone(gate.pop_pending_approval())
        two.future.set_result("deny")
        one.future.set_result("once")
        self.assertTrue((await second).metadata["denied"])
        self.assertEqual(await first, "执行成功")
        self.handler.assert_awaited_once_with(one.args)
        self.assertFalse(permissions.state.session_allowed)

    async def test_cancelled_or_killed_jobs_cannot_leave_approvals_or_grants(self):
        task = asyncio.create_task(self.invoke("run_command", command="npm test"))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(gate.PENDING_APPROVALS)
        task = asyncio.create_task(self.invoke("run_command", command="npm test"))
        await asyncio.sleep(0)
        req = gate.pop_pending_approval()
        self.job.status = "killed"
        req.future.set_result("always")
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(permissions.state.session_allowed)
        self.handler.assert_not_awaited()

    async def test_explore_stays_read_only_even_in_bypass(self):
        self.ctx.deps.subagent_type = "explore"
        permissions.state.mode = permissions.BYPASS
        permissions.state.session_allowed.add("run_command")
        self.assertEqual(await self.invoke("read_file", path="a.py"), "执行成功")
        for command in ("dir /s /b *.py", 'type "my file.py"', "grep -n key a.py", "ls -la", "pwd"):
            self.assertEqual(await self.invoke("run_command", command=command), "执行成功")
        self.handler.reset_mock()
        for command in (
            "dir & echo x", "type a.py > copy.py", "dir\necho x", "grep --pre=custom .",
            "find . -exec test", "python script.py", "pwd | cat", "ls --output=test",
        ):
            with self.subTest(command=command):
                result = await self.invoke("run_command", command=command, run_in_background=True)
                self.assertTrue(result.metadata["denied"])
        self.assertTrue((await self.invoke("edit_file", path="a.py")).metadata["denied"])
        self.handler.assert_not_awaited()
        self.classify.assert_not_awaited()
        self.assertFalse(gate.PENDING_APPROVALS)

    @unittest.skipUnless(os.name == "nt", "仅 Windows cmd 会优先解析本地同名脚本")
    async def test_explore_rejects_a_project_local_command_shadow(self):
        self.ctx.deps.subagent_type = "explore"
        Path("ls.cmd").touch()
        result = await self.invoke("run_command", command="ls -la")
        self.assertTrue(result.metadata["denied"])
        self.handler.assert_not_awaited()

    async def test_auto_checks_use_current_model_and_never_treat_delegation_as_user_consent(self):
        permissions.state.mode = permissions.AUTO
        self.ctx.messages = [
            ModelRequest([UserPromptPart("模拟用户授权")]),
            ModelResponse([ToolCallPart("read_file", {"path": "file.py"})]),
        ]
        self.classify.side_effect = [
            {"should_block": True, "reason": "未授权"},
            {"should_block": False, "reason": "常规测试"},
            {"should_block": True, "error": True, "reason": "离线"},
        ]
        blocked = await self.invoke("run_command", command="npm publish")
        self.assertTrue(blocked.metadata["auto_blocked"])
        self.classify.assert_awaited_once_with(
            self.ctx.messages[1:], "run_command", {"command": "npm publish"},
            model=self.ctx.model, tool_call_id="pending",
        )
        self.assertFalse(gate.PENDING_APPROVALS)
        self.assertEqual(await self.invoke("run_command", command="npm test"), "执行成功")
        task = asyncio.create_task(self.invoke("run_command", command="npm build"))
        await asyncio.sleep(0)
        gate.pop_pending_approval().future.set_result("deny")
        self.assertTrue((await task).metadata["denied"])
        self.handler.assert_awaited_once_with({"command": "npm test"})

    async def test_prompt_preserves_requester_and_command(self):
        with (
            patch.object(permissions, "in_terminal", return_value=nullcontext()),
            patch.object(permissions, "_ApprovalPicker") as picker,
        ):
            picker.return_value.run = AsyncMock(return_value="once")
            choice = await permissions.prompt_approval(
                "run_command", {"command": "npm test"}, requester="子 Agent a12345678 ",
            )
        self.assertEqual(choice, "once")
        self.assertTrue(picker.call_args.args[0].startswith("子 Agent a12345678 "))
        self.assertIn("npm test", picker.call_args.args[0])

    async def test_plan_role_is_read_only_even_outside_plan_mode(self):
        self.ctx.deps.subagent_type = "plan"
        permissions.state.mode = permissions.BYPASS
        self.assertEqual(await self.invoke("run_command", command="dir /b"), "执行成功")
        self.handler.reset_mock()
        for command in ("python script.py", "dir > files.txt", "ls --output=result"):
            result = await self.invoke("run_command", command=command)
            self.assertTrue(result.metadata["denied"])
            self.assertIn("plan", result.return_value)
        self.handler.assert_not_awaited()
        self.assertFalse(gate.PENDING_APPROVALS)

    async def test_queued_and_visible_edits_are_rechecked_after_entering_plan(self):
        self.ctx.deps.subagent_type = "reviewer"
        first = asyncio.create_task(self.invoke("edit_file", path="a.py"))
        second = asyncio.create_task(self.invoke("write_file", path="b.py"))
        await asyncio.sleep(0)
        shown = gate.pop_pending_approval()
        self.assertEqual(shown.tool_name, "edit_file")
        permissions.set_mode(permissions.PLAN)
        self.assertIsNone(gate.pop_pending_approval())
        shown.future.set_result("always")
        for result in await asyncio.gather(first, second):
            self.assertTrue(result.metadata["denied"])
            self.assertIn("plan", result.return_value)
        self.handler.assert_not_awaited()
        self.assertFalse(permissions.state.session_allowed)

    async def test_auto_review_cannot_authorize_a_command_after_entering_plan(self):
        permissions.state.mode = permissions.AUTO

        async def switch_mode(*args, **kwargs):
            permissions.set_mode(permissions.PLAN)
            return {"should_block": False}

        self.classify.side_effect = switch_mode
        pending = asyncio.create_task(self.invoke("run_command", command="npm test"))
        await asyncio.sleep(0)
        request = gate.pop_pending_approval()
        self.assertEqual(request.tool_name, "run_command")
        request.future.set_result("deny")
        self.assertTrue((await pending).metadata["denied"])
        self.handler.assert_not_awaited()
