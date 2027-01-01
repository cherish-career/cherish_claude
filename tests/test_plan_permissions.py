"""规划模式下的文件例外、会话授权和真实审批按键。"""
import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from prompt_toolkit import PromptSession
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

import permissions
from ui.input_ui import Repl


class PlanPermissionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.plan = self.root / "plans" / "session.md"
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        permissions.set_mode(permissions.PLAN)

    def test_enter_twice_preserves_original_mode_and_whitelist(self):
        permissions.state.session_allowed.add("mcp__demo__save")
        for mode in (permissions.DEFAULT, permissions.ACCEPT_EDITS, permissions.AUTO, permissions.BYPASS):
            with self.subTest(mode=mode):
                permissions.set_mode(mode)
                permissions.set_mode(permissions.PLAN)
                permissions.set_mode(permissions.PLAN)
                self.assertEqual(permissions.state.pre_plan_mode, mode)
                self.assertEqual(permissions.compute_decision("mcp__demo__save", {}), "ask")
                permissions.set_mode(permissions.state.pre_plan_mode)
                self.assertEqual(permissions.compute_decision("mcp__demo__save", {}), "allow")

    def test_only_current_plan_can_be_created_and_edited(self):
        decide = permissions.compute_decision
        permissions.state.session_allowed.update(permissions.EDIT_TOOLS)
        self.plan.parent.mkdir()
        args = {"path": str(self.plan)}
        self.assertEqual(decide("write_file", args, self.plan), "allow")
        self.plan.write_text("第一版", encoding="utf-8")
        self.assertEqual(decide("edit_file", args, self.plan), "allow")
        self.assertEqual(decide("edit_file", args), "deny")
        with patch.object(permissions.store, "is_memory_path", return_value=True):
            for path in (
                self.plan.with_name("another.md"), self.root / self.plan.name,
                self.plan.parent / ".." / "plans" / self.plan.name,
                "broken\0.md", None, "",
            ):
                with self.subTest(path=path):
                    for name in permissions.EDIT_TOOLS:
                        self.assertEqual(decide(name, {"path": path}, self.plan), "deny")

    def test_hard_links_and_directories_are_not_plan_files(self):
        self.plan.parent.mkdir()
        other = self.root / "source.py"
        other.write_bytes(b"source")
        self.plan.hardlink_to(other)
        self.assertFalse(permissions.is_plan_file(self.plan, self.plan))
        self.assertFalse(permissions.is_plan_file(self.plan.parent, self.plan.parent))

    def test_plans_directory_cannot_redirect_writes(self):
        other = self.root / "elsewhere"
        other.mkdir()
        if os.name == "nt":
            from _winapi import CreateJunction
            CreateJunction(str(other), str(self.plan.parent))
        else:
            self.plan.parent.symlink_to(other, target_is_directory=True)
        self.assertFalse(permissions.is_plan_file(self.plan, self.plan))
        (other / self.plan.name).touch()
        self.assertFalse(permissions.is_plan_file(self.plan, self.plan))

    def test_plan_tools_and_session_tools_skip_ordinary_approval(self):
        for mode in permissions.MODES:
            permissions.set_mode(mode)
            for name in (
                "enter_plan_mode", "exit_plan_mode", "read_file", "ask_user_question",
                "load_skill", "run_agent", "task_create", "task_list", "task_get",
                "task_update", "job_kill",
            ):
                with self.subTest(mode=mode, name=name):
                    self.assertEqual(permissions.compute_decision(name, {}), "allow")


class PlanApprovalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pipe = self.enterContext(create_pipe_input())
        self.enterContext(create_app_session(input=self.pipe, output=DummyOutput()))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        permissions.set_mode(permissions.PLAN)
        self.plan = Path("session.md")

    def test_mode_hint_takes_precedence_over_whitelist(self):
        permissions.state.session_allowed.update({"write_file", "edit_file", "run_command"})
        line = Repl(None)._mode_line().value
        self.assertIn("plan", line)
        self.assertIn("仅可写本会话计划", line)
        self.assertNotIn("已放行", line)

    async def test_ordinary_menu_has_no_always_option(self):
        self.pipe.send_text("j\r")
        result = await asyncio.wait_for(permissions.prompt_approval("mcp__demo__save", {}), 3)
        self.assertEqual(result, "deny")

    async def review(self, keys, feedback=None):
        def new_prompt(**kwargs):
            self.pipe.send_text(feedback)
            return PromptSession(**kwargs)

        self.pipe.send_text(keys)
        with (
            patch.object(permissions, "PromptSession", side_effect=new_prompt),
            permissions.console.capture() as output,
        ):
            result = await asyncio.wait_for(
                permissions.prompt_plan_approval("# 计划\n\n增加测试", self.plan), 4,
            )
        self.assertIn("增加测试", output.get())
        self.assertIn(str(self.plan), output.get())
        return result

    async def test_plan_approval_or_cancellation(self):
        self.assertEqual(await self.review("\r\r"), ("approve", ""))
        self.assertEqual(await self.review("\x03"), ("deny", ""))
        self.assertEqual(await self.review("\x1b"), ("deny", ""))

    async def test_plan_feedback_is_trimmed_and_can_be_cancelled(self):
        self.assertEqual(await self.review("j\r", "  补回归测试  \r"), ("keep", "补回归测试"))
        self.assertEqual(await self.review("j\r", "\r"), ("keep", ""))
        self.assertEqual(await self.review("j\r", "草稿\x03"), ("deny", ""))
        self.assertEqual(await self.review("j\r", "草稿\x1b"), ("deny", ""))
