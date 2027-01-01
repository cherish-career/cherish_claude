"""模拟模型发出的工具调用和用户选择。权限、文件编辑、提醒、历史都走真实的主循环。"""
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, call, patch

from pydantic_ai import models
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import compact
    import main
    import permissions
    import plan_mode
    import session
    import tasks_store


def returns(messages):
    return [part for msg in messages for part in msg.parts if isinstance(part, ToolReturnPart)]


def reminders(messages):
    return [
        p.content for m in messages for p in m.parts
        if isinstance(p, UserPromptPart) and isinstance(p.content, str)
        and p.content.startswith("<system-reminder>\n") and "plan 模式" in p.content
    ]


class PlanFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(root))
        self.enterContext(patch.object(plan_mode, "PLANS_DIR", root / "plans"))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "projects"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.review = self.enterContext(patch.object(permissions, "prompt_plan_approval"))
        self.approval = self.enterContext(patch.object(permissions, "prompt_approval", return_value="deny"))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.plan = plan_mode.plan_file_path(self.state.session_id)
        self.source = Path("config.py")
        self.source.write_text("PORT = 8000", encoding="utf-8")

    async def run_script(self, prompt, *steps):
        """每个列表是一条模型回复中的工具调用。最后一轮让模型输出文本。"""
        pending = iter(steps)
        self.requests = []

        async def stream(messages, info):
            self.requests.append((permissions.state.mode, list(messages)))
            tools = {tool.name: tool for tool in info.function_tools}
            for name in ("enter_plan_mode", "exit_plan_mode"):
                self.assertFalse(tools[name].parameters_json_schema["properties"])
            batch = next(pending, None)
            if batch:
                yield {
                    i: DeltaToolCall(name, json.dumps(args), tool_call_id=f"{len(self.requests)}-{i}")
                    for i, (name, args) in enumerate(batch)
                }
            else:
                yield "收到"

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            result = await main.run_agent_loop(prompt, self.state)
        # 按 Esc 后由本地生成结束消息，无需再请求一次模型。
        self.assertEqual(len(self.requests), len(steps) + (not plan_mode.paused(self.plan)))
        return result

    async def test_review_edit_resubmit_then_implement_in_default_mode(self):
        draft = "修改 config.py 的默认端口"
        final = draft + "，再验证启动端口"
        edit = ("edit_file", {"path": "config.py", "old_string": "8000", "new_string": "9000"})
        self.review.side_effect = [("keep", "补上验证步骤"), ("approve", "")]
        self.approval.return_value = "once"

        messages = await self.run_script(
            "把默认端口改到 9000，先给我方案，批准后再改。",
            [("enter_plan_mode", {})],
            [("read_file", {"path": "config.py"})],
            [edit],  # 故意模拟一次越权请求。
            [("write_file", {"path": str(self.plan), "content": draft})],
            [("exit_plan_mode", {})],
            [("edit_file", {"path": str(self.plan), "old_string": draft, "new_string": final})],
            [("exit_plan_mode", {})],
            [edit],
        )

        self.assertEqual([mode for mode, _ in self.requests], ["default"] + ["plan"] * 6 + ["default"] * 2)
        replies = returns(messages)
        self.assertIn("已进入", replies[0].content)
        self.assertIn("PORT = 8000", replies[1].content)
        self.assertTrue(replies[2].metadata["denied"])
        self.assertIn(str(self.plan), replies[2].content)
        self.assertIn("补上验证步骤", replies[4].content)
        self.assertIn(final, replies[6].content)
        self.assertEqual(self.review.await_args_list, [call(draft, self.plan), call(final, self.plan)])
        self.approval.assert_awaited_once_with("edit_file", {**edit[1], "replace_all": False})
        self.assertEqual(self.plan.read_text(encoding="utf-8"), final)
        self.assertEqual(self.source.read_text(encoding="utf-8"), "PORT = 9000")
        full, sparse, exited = reminders(messages)
        self.assertIn("plan 模式已开启", full)
        self.assertIn(str(self.plan), full)
        self.assertIn("仍在生效", sparse)
        self.assertIn("已退出", exited)
        self.assertEqual(session.load_history(self.state.session_id), self.state.history)
        self.assertEqual(len(self.state.last_api_calls), 9)

    async def test_same_response_switch_and_write_obey_order_despite_whitelist(self):
        permissions.state.session_allowed.add("write_file")
        messages = await self.run_script(
            "先规划再创建文件",
            [("enter_plan_mode", {}), ("write_file", {"path": "new.py", "content": "x"})],
        )
        self.assertTrue(returns(messages)[1].metadata["denied"])
        self.assertFalse(Path("new.py").exists())
        self.approval.assert_not_awaited()

    async def test_missing_plan_cancel_and_follow_up(self):
        permissions.cycle_mode()
        permissions.cycle_mode()
        self.review.side_effect = [("deny", ""), ("approve", "")]
        submit = [("exit_plan_mode", {})]
        messages = await self.run_script(
            "先规划", submit,
            [("write_file", {"path": str(self.plan), "content": "方案"})],
            [("exit_plan_mode", {}), ("exit_plan_mode", {})],
        )
        self.assertIn("还是空的", returns(messages)[0].content)
        self.assertIn("取消", returns(messages)[-1].content)
        self.review.assert_awaited_once_with("方案", self.plan)
        self.assertEqual(permissions.state.mode, permissions.PLAN)
        await self.run_script("再提交一次", submit)
        self.assertEqual(permissions.state.mode, permissions.ACCEPT_EDITS)
        self.assertEqual(self.review.await_count, 2)

    async def test_approval_cannot_apply_to_replaced_plan(self):
        permissions.set_mode(permissions.PLAN)

        async def change(plan, path):
            path.write_text("审批时被改动", encoding="utf-8")
            return "approve", ""

        self.review.side_effect = change
        messages = await self.run_script(
            "审核计划",
            [("write_file", {"path": str(self.plan), "content": "原方案"})],
            [("exit_plan_mode", {})],
        )
        self.assertIn("审批期间", returns(messages)[-1].content)
        self.assertEqual(permissions.state.mode, permissions.PLAN)

    async def test_rejected_version_is_not_submitted_twice_and_diff_is_available(self):
        permissions.set_mode(permissions.PLAN)
        previews = []

        async def decide(body, plan_file):
            previews.append(plan_mode.review_diff(plan_file, body))
            return ("keep", "补充验证") if len(previews) == 1 else ("approve", "")

        self.review.side_effect = decide
        submit = [("exit_plan_mode", {})]
        messages = await self.run_script(
            "计划",
            [("write_file", {"path": str(self.plan), "content": "方案"})],
            submit, submit,
            [("edit_file", {"path": str(self.plan), "old_string": "方案", "new_string": "方案\n验证"})],
            submit,
        )
        self.assertIn("没有重复弹窗", returns(messages)[2].content)
        self.assertEqual(len(previews), 2)
        self.assertEqual(previews[0], "")
        self.assertIn("+验证", previews[1])
        review = plan_mode.Review.load(self.plan)
        self.assertEqual((review.status, review.version), ("approved", 2))

    async def test_cancel_blocks_same_batch_write_and_idle_notifications(self):
        permissions.set_mode(permissions.PLAN)
        self.review.return_value = ("deny", "")
        await self.run_script(
            "先写计划",
            [("write_file", {"path": str(self.plan), "content": "原方案"})],
            [("exit_plan_mode", {}), ("write_file", {"path": str(self.plan), "content": "另一个方案"})],
        )
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.plan.read_text(encoding="utf-8"), "原方案")
        self.assertTrue(plan_mode.paused(self.plan))
        self.assertFalse(await main.run_agent_loop("后台任务", self.state, is_system=True))
        self.review.assert_awaited_once()
        await self.run_script("我回来了")
        self.assertFalse(plan_mode.paused(self.plan))

    async def test_approved_version_survives_failure_before_the_next_reply(self):
        permissions.set_mode(permissions.ACCEPT_EDITS)
        permissions.set_mode(permissions.PLAN)
        await self.run_script("拟方案", [("write_file", {"path": str(self.plan), "content": "草案"})])
        self.review.return_value = ("approve", "")
        count = 0

        async def stream(messages, info):
            nonlocal count
            count += 1
            if count == 1:
                yield {0: DeltaToolCall("exit_plan_mode", "{}", tool_call_id="approval")}
            else:
                raise ModelHTTPError(400, "offline")

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            with self.assertRaises(ModelHTTPError):
                await main.run_agent_loop("提交", self.state)
        self.assertEqual(plan_mode.Review.load(self.plan).status, "approved")
        self.assertEqual(permissions.state.mode, permissions.ACCEPT_EDITS)
        result = await self.run_script("继续")
        self.assertIn("已批准第 1 版计划", reminders(result)[-1])
        self.plan.write_text("审批之后被修改", encoding="utf-8")
        await self.run_script("检查")
        self.assertEqual(permissions.state.mode, permissions.PLAN)
        self.assertEqual(plan_mode.Review.load(self.plan).status, "draft")

    async def test_rewind_to_before_approval_restores_plan_restrictions(self):
        permissions.set_mode(permissions.ACCEPT_EDITS)
        permissions.set_mode(permissions.PLAN)
        await self.run_script("拟方案", [("write_file", {"path": str(self.plan), "content": "草案"})])
        self.review.return_value = ("approve", "")
        await self.run_script("提交", [("exit_plan_mode", {})])
        self.assertEqual(permissions.state.mode, permissions.ACCEPT_EDITS)
        with (
            patch("ui.commands.pick_checkpoint", return_value=self.state.file_history.checkpoints[-1]),
            patch("ui.commands.pick_channel", return_value="both"),
        ):
            await main.handle_command("/rewind", self.state)
        self.assertEqual(plan_mode.Review.load(self.plan).status, "draft")
        self.assertEqual(permissions.state.mode, permissions.PLAN)
        self.assertEqual(permissions.compute_decision("edit_file", {"path": "config.py"}, self.plan), "deny")

    async def test_planning_suppresses_task_creation_reminders(self):
        permissions.set_mode(permissions.PLAN)
        steps = []
        for number in range(6):
            path = Path(f"example{number}.py")
            path.write_text(f"NUMBER = {number}", encoding="utf-8")
            steps.append([("read_file", {"path": str(path)})])
        messages = await self.run_script("探索", *steps)
        self.assertNotIn("task 工具最近没有被使用", str(messages))

    async def test_external_commands_recheck_plan_while_auto_review_waits(self):
        permissions.set_mode(permissions.AUTO)

        async def switch(*args, **kwargs):
            permissions.set_mode(permissions.PLAN)
            return {"should_block": False, "reason": "旧审查通过"}

        with (
            patch("classifier.classify", side_effect=switch),
            patch.object(self.state.job_registry, "spawn_shell") as spawn,
        ):
            messages = await self.run_script("运行测试", [("run_command", {"command": "npm test"})])
        self.approval.assert_awaited_once()
        self.assertTrue(returns(messages)[0].metadata["denied"])
        spawn.assert_not_called()

    async def test_manual_approval_in_flight_does_not_grant_a_write_in_plan(self):
        async def switch(*args, **kwargs):
            permissions.set_mode(permissions.PLAN)
            return "always"

        self.approval.side_effect = switch
        messages = await self.run_script(
            "创建文件", [("write_file", {"path": "new.py", "content": "x"})],
        )
        self.assertTrue(returns(messages)[0].metadata["denied"])
        self.assertFalse(Path("new.py").exists())
        self.assertFalse(permissions.state.session_allowed)

    def test_plan_rechecks_commands_and_monitor_without_old_grants(self):
        permissions.state.session_allowed.update({"run_command", "monitor"})
        permissions.set_mode(permissions.PLAN)
        for name in ("run_command", "monitor"):
            for command in ("dir /b", "type config.py", "grep -n PORT config.py"):
                self.assertEqual(permissions.compute_decision(name, {"command": command}), "allow")
            for command in ("npm test", "ls --output=x", "type config.py > x"):
                self.assertEqual(permissions.compute_decision(name, {"command": command}), "ask")

    async def test_new_resume_compact_and_manual_mode_change(self):
        permissions.set_mode(permissions.PLAN)
        sid = self.state.session_id
        await self.run_script("先设计", [("write_file", {"path": str(self.plan), "content": "旧计划"})])
        await main.handle_command("/new", self.state)
        new_path = plan_mode.plan_file_path(self.state.session_id)
        self.assertNotEqual(self.plan, new_path)
        messages = await self.run_script(
            "新项目", [("write_file", {"path": str(self.plan), "content": "禁止跨会话写入"})],
        )
        self.assertIn(str(new_path), reminders(messages)[0])
        self.assertTrue(returns(messages)[0].metadata["denied"])
        with patch("ui.commands.questionary.select") as select:
            select.return_value.ask_async = AsyncMock(return_value=sid)
            await main.handle_command("/resume", self.state)
        self.assertEqual(self.state.session_id, sid)

        async def summarize(messages, info):
            return ModelResponse([TextPart("<summary>已经写好旧计划</summary>")])

        with compact.summarizer.override(model=FunctionModel(summarize)):
            await main.handle_command("/compact", self.state)
        messages = await self.run_script("接着规划")
        self.assertIn("plan 文件已存在", reminders(messages)[0])
        self.assertIn(str(self.plan), reminders(messages)[0])
        permissions.cycle_mode()
        messages = await self.run_script("查看计划")
        self.assertIn("已退出", reminders(messages)[0])
        self.assertFalse(reminders(await self.run_script("再看一下")))
        self.assertEqual(self.plan.read_text(encoding="utf-8"), "旧计划")
        self.review.assert_not_awaited()

    async def test_retry_fake_prompt_and_mention_do_not_change_reminder_interval(self):
        permissions.set_mode(permissions.PLAN)
        seen = []

        async def stream(messages, info):
            seen.append(reminders(messages))
            if len(seen) == 1:
                raise ModelHTTPError(503, "offline")
            yield "已了解"

        with main.agent.override(model=FunctionModel(stream_function=stream)), patch("agent.hooks.sleep") as sleep:
            await main.run_agent_loop("先做方案", self.state)
            await main.run_agent_loop(plan_mode.exit_reminder(self.plan), self.state)
            for _ in range(4):
                await main.run_agent_loop("请参考 @config.py", self.state)
        sleep.assert_awaited_once_with(1)
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(len(seen[0]), 1)
        self.assertEqual(len(seen[-2]), 2)  # 完整提醒和用户伪造的标签。
        self.assertIn("仍在生效", seen[-1][-1])
        self.assertEqual(len(reminders(self.state.history)), 3)

    async def test_main_status_and_memory_when_planning(self):
        permissions.cycle_mode()
        permissions.cycle_mode()

        async def interact(submit, on_system):
            await submit("/status")
            await submit("设计方案，先不要实施")
            await submit("/dream")
            await submit("/exit")

        async def stream(messages, info):
            self.assertIn(str(self.plan), reminders(messages)[0])
            yield "正在等待调查结果"

        with (
            patch.object(main, "Repl", autospec=True) as repl,
            patch.object(main, "SessionState", return_value=self.state),
            patch.object(main.mcp_servers, "startup", return_value=""),
            patch.object(main.mcp_servers, "shutdown"),
            patch.object(main.background, "schedule") as schedule,
            patch.object(main.background, "dream") as dream,
            main.agent.override(model=FunctionModel(stream_function=stream)),
            main.console.capture() as output,
        ):
            repl.return_value.run.side_effect = interact
            await main.main()
        text = output.get().replace("\n", "")
        self.assertIn(str(self.plan), text)
        self.assertIn("acceptEdits", text)
        self.assertIn("暂停写入长期记忆", text)
        schedule.assert_not_called()
        dream.assert_not_awaited()
