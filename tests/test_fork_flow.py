"""离线跑主 Agent 的流式调用和 Fork 的后台执行，检查双方实际收到的消息。"""
import asyncio
import io
import json
import os
import unittest
from collections import deque
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree

from pydantic_ai import models
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.toolsets import FunctionToolset

with patch.dict(os.environ, API_KEY="offline-test"):
    import background_jobs
    import main
    import fork
    import mcp_servers
    import permissions
    import plan_mode
    import session
    import subagents
    import tasks_store
    from agent import sub_permissions


def tool_results(messages):
    return {
        part.tool_call_id: part for message in messages for part in message.parts
        if isinstance(part, ToolReturnPart)
    }


def prompts(messages):
    return [
        part.content for message in messages for part in message.parts
        if isinstance(part, UserPromptPart) and isinstance(part.content, str)
    ]


class ForkFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "history"))
        self.enterContext(patch.object(background_jobs, "JOBS_ROOT", root / "jobs"))
        self.enterContext(patch.object(plan_mode, "PLANS_DIR", root / "plans"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(main.skills, "USER_SKILLS_DIR", root / "skills"))
        self.enterContext(patch.object(mcp_servers, "RECORDS", []))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(patch.object(sub_permissions, "PENDING_APPROVALS", deque()))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.registry = self.state.job_registry
        self.addAsyncCleanup(self.cleanup_jobs)
        self.config = Path("config.py")
        self.config.write_text("PORT = 8000", encoding="utf-8")

    async def cleanup_jobs(self):
        self.registry.shutdown()
        await asyncio.wait_for(self.registry.drain(), 5)

    async def subtask(self, worker, directive):
        async def parent(messages, info):
            yield "记下了。"

        model = FunctionModel(worker, stream_function=parent)
        self.enterContext(main.agent.override(model=model))
        await main.run_agent_loop("阅读 @config.py ，准备迁移端口", self.state)
        before = list(self.state.history)
        action = await main.handle_command(f"/subtask {directive}", self.state)
        self.assertEqual(action, "continue")
        self.assertEqual(self.state.history, before)
        job, = self.registry.list()
        return job

    async def approval(self, job):
        async with asyncio.timeout(5):
            while not sub_permissions.PENDING_APPROVALS:
                self.assertEqual(job.status, "running", job.result)
                await asyncio.sleep(0.01)
        request = subagents.pop_pending_approval()
        self.assertIs(request.job, job)
        return request

    async def test_run_agent_pairs_parent_calls_and_returns_only_the_report(self):
        rules = Path("AGENTS.md")
        rules.write_text("最初的项目约定", encoding="utf-8")
        Path("detail.txt").write_text("仅分身看到的调查细节", encoding="utf-8")
        prompt = "结合 @config.py 调查端口，项目代号蓝松"
        directive = "核对部署记录，只汇报结论。"
        report = "蓝松的服务端口是 8000。"
        release = asyncio.Event()
        parent_info, worker_info, worker_history = [], [], []

        async def parent(messages, info):
            parent_info.append(info)
            if len(parent_info) == 1:
                # 同一条回复派出分身并查询待办，分身发请求时两次调用都还没有结果。
                args = {"description": "调查端口", "prompt": directive, "agent_type": "fork"}
                rules.write_text("后续主请求的新约定", encoding="utf-8")
                yield {
                    0: DeltaToolCall("run_agent", json.dumps(args), tool_call_id="delegate"),
                    1: DeltaToolCall("task_list", "{}", tool_call_id="tasks"),
                }
            else:
                yield "收到"

        async def worker(messages, info):
            worker_info.append(info)
            worker_history.append(list(messages))
            if len(worker_info) == 1:
                await release.wait()
                return ModelResponse([ToolCallPart("read_file", {"path": "detail.txt"}, "detail")])
            return ModelResponse([TextPart(report)])

        with main.agent.override(model=FunctionModel(worker, stream_function=parent)):
            await main.run_agent_loop(prompt, self.state)
            job, = self.registry.list()
            self.assertEqual(job.status, "running")
            replies = tool_results(self.state.history)
            self.assertIn(job.id, replies["delegate"].content)
            self.assertEqual(replies["tasks"].content, [])
            release.set()
            await asyncio.wait_for(self.registry.drain(), 5)
            self.assertEqual(job.result, report)
            self.assertFalse(job.notified)
            self.assertEqual(len(self.state.last_api_calls), 2)
            await main.run_agent_loop("有结果了吗", self.state)

        self.assertIn("最初的项目约定", parent_info[0].instructions)
        self.assertIn("后续主请求的新约定", parent_info[1].instructions)
        self.assertEqual(len(worker_info), 2)
        for info in worker_info:
            self.assertEqual(info.instructions, parent_info[0].instructions)
            self.assertEqual(info.function_tools, parent_info[0].function_tools)
            self.assertEqual(info.model_settings, parent_info[0].model_settings)
        first = worker_history[0]
        self.assertIn(prompt, prompts(first))
        self.assertIn(directive, prompts(first)[-1])
        replies = tool_results(first)
        self.assertEqual(replies["delegate"].content, fork.FORK_IS_YOU)
        self.assertEqual(replies["tasks"].content, fork.PARENT_CALL)
        self.assertTrue(any("8000" in str(reply.content) for reply in replies.values()))
        self.assertIn("仅分身看到的调查细节", tool_results(worker_history[1])["detail"].content)
        self.assertNotIn("仅分身看到的调查细节", str(self.state.history))
        self.assertNotIn(fork.FORK_IS_YOU, str(self.state.history))
        self.assertIsNone(self.state.read_file_state.get("detail.txt"))
        self.assertTrue(job.notified)
        notice, = [p for p in prompts(self.state.history) if p.startswith("<task-notification>")]
        block = ElementTree.fromstring(notice)
        self.assertEqual(block.findtext("task-id"), job.id)
        self.assertEqual(block.findtext("result"), report)
        self.assertEqual(session.load_history(self.state.session_id), self.state.history)
        path = session.subagent_file(self.state.session_id, job.id)
        self.assertIn("仅分身看到的调查细节", str(session._parse_history(path.read_bytes())))
        meta = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["agent_type"], "fork")

    async def test_subtask_inherits_read_snapshot_but_not_write_authority(self):
        contexts = []
        directive = "改成 9000"

        async def worker(messages, info):
            contexts.append(list(messages))
            if len(contexts) == 1:
                args = {"path": "config.py", "old_string": "8000", "new_string": "9000"}
                return ModelResponse([ToolCallPart("edit_file", args, "edit")])
            return ModelResponse([TextPart("迁移完成")])

        job = await self.subtask(worker, directive)
        request = await self.approval(job)
        self.assertEqual(request.tool_name, "edit_file")
        self.assertEqual(self.config.read_text(encoding="utf-8"), "PORT = 8000")
        request.future.set_result("once")
        await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual(job.result, "迁移完成")
        self.assertIn("准备迁移端口", prompts(contexts[0])[0])
        self.assertIn(directive, prompts(contexts[0])[-1])
        self.assertEqual(tool_results(contexts[1])["edit"].outcome, "success")
        self.assertEqual(self.config.read_text(encoding="utf-8"), "PORT = 9000")
        self.assertEqual(self.state.read_file_state.get("config.py")["content"], "PORT = 8000")
        self.assertFalse(permissions.state.session_allowed)
        self.assertNotIn(directive, str(self.state.history))
        history = self.state.file_history
        history.rewind_files(history.checkpoints[0])
        self.assertEqual(self.config.read_text(encoding="utf-8"), "PORT = 8000")

    async def test_worker_cannot_delegate_or_use_main_only_tools_even_in_bypass(self):
        permissions.set_mode(permissions.BYPASS)
        question = {
            "header": "格式", "question": "报告用什么格式？", "options": [{"label": "HTML"}, {"label": "文本"}],
        }
        calls = {
            "run_agent": {"description": "嵌套任务", "prompt": "请再派一层", "agent_type": "fork"},
            "ask_user_question": {"questions": [question]},
            "enter_plan_mode": {},
            "exit_plan_mode": {},
            "monitor": {"command": "dir", "description": "不能启动监控"},
            "job_kill": {"job_id": "a00000000"},
            "task_create": {"subject": "待办", "description": "不能写入"},
            "task_list": {},
            "task_get": {"task_id": "1"},
            "task_update": {"task_id": "1", "status": "completed"},
        }
        seen = []

        async def worker(messages, info):
            seen.append((messages, {t.name for t in info.function_tools}))
            if len(seen) == 1:
                return ModelResponse([ToolCallPart(name, args, name) for name, args in calls.items()])
            return ModelResponse([TextPart("操作均已拒绝")])

        with (
            patch("agent.tools.ask_user._Picker.run") as ask,
            patch.object(background_jobs.JobRegistry, "spawn_monitor") as monitor,
        ):
            job = await self.subtask(worker, "检查可用操作")
            await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual(job.result, "操作均已拒绝")
        self.assertTrue(calls.keys() <= seen[0][1])
        replies = tool_results(seen[1][0])
        for name in calls:
            with self.subTest(name=name):
                self.assertTrue(replies[name].metadata["denied"])
        self.assertEqual(self.registry.list(), [job])
        self.assertEqual(permissions.state.mode, permissions.BYPASS)
        self.assertFalse(self.state.tasks_store.list())
        ask.assert_not_awaited()
        monitor.assert_not_awaited()

    async def test_plan_worker_cannot_write_parent_plan_and_external_tool_needs_approval(self):
        # 注入内存工具集，仍然使用 MCP 的命名、工具派发和子任务审批流程。
        calls, contexts = [], []
        name = "mcp__demo__lookup"

        def lookup(query: str) -> str:
            calls.append(query)
            return "记录已找到"

        plan = plan_mode.plan_file_path(self.state.session_id)
        permissions.state.session_allowed.update({"write_file", name})
        permissions.set_mode(permissions.PLAN)

        async def worker(messages, info):
            contexts.append(list(messages))
            if len(contexts) == 1:
                return ModelResponse([
                    ToolCallPart("write_file", {"path": str(plan), "content": "越权写入"}, "write"),
                    ToolCallPart(name, {"query": "蓝松"}, "external"),
                ])
            return ModelResponse([TextPart("已查询")])

        server = FunctionToolset([lookup], id="demo")
        mcp_servers.RECORDS.append(mcp_servers.ServerRecord("demo", server=server, status="connected"))
        job = await self.subtask(worker, "只读查询")
        request = await self.approval(job)
        self.assertEqual(request.tool_name, name)
        self.assertFalse(calls)
        request.future.set_result("once")
        await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual(job.result, "已查询")
        self.assertEqual(calls, ["蓝松"])
        self.assertFalse(plan.exists())
        self.assertEqual(prompts(contexts[0]).count(subagents.SUB_PLAN_REMINDER), 1)
        replies = tool_results(contexts[1])
        self.assertTrue(replies["write"].metadata["denied"])
        self.assertEqual(replies["external"].content, "记录已找到")

    async def test_worker_rechecks_inherited_file_version_after_parent_refresh(self):
        from agent.tools import read_and_register

        permissions.set_mode(permissions.ACCEPT_EDITS)
        release = asyncio.Event()
        replies = []

        async def worker(messages, info):
            if "change" not in tool_results(messages):
                await release.wait()
                args = {"path": "config.py", "old_string": "8000", "new_string": "9000"}
                return ModelResponse([ToolCallPart("edit_file", args, "change")])
            replies.append(tool_results(messages)["change"])
            return ModelResponse([TextPart("需要重新读取")])

        job = await self.subtask(worker, "替换端口")
        # 旧片段仍能匹配。即使主会话重新登记了文件，分身也不能沿用这个较新的版本写入。
        updated = "PORT = 8000\n# 外部修改"
        self.config.write_text(updated, encoding="utf-8")
        read_and_register(self.state.read_file_state, str(self.config))
        release.set()
        await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual(job.result, "需要重新读取")
        self.assertEqual(replies[0].outcome, "retried")
        self.assertEqual(self.config.read_text(encoding="utf-8"), updated)

    async def test_worker_restriction_runs_before_command_approval(self):
        """即使 monitor 的命令本该排队询问，分支禁止的工具也不能打扰用户。"""
        replies = []

        async def worker(messages, info):
            reply = tool_results(messages).get("monitor-request")
            if reply is None:
                args = {"command": "npm test", "description": "测试输出"}
                return ModelResponse([ToolCallPart("monitor", args, "monitor-request")])
            replies.append(reply)
            return ModelResponse([TextPart("已停止")])

        with patch.object(sub_permissions, "_request_user_approval", return_value="deny") as approval:
            job = await self.subtask(worker, "检查是否可以监控")
            await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual(job.result, "已停止")
        approval.assert_not_awaited()
        self.assertTrue(replies[0].metadata["denied"])
        self.assertIn("fork", replies[0].content)
