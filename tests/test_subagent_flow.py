"""主模型和子模型均由 FunctionModel 模拟，工具、文件、任务、会话走实际代码。"""
import asyncio
import io
import json
import os
import unittest
from collections import deque
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree

from pydantic_ai import models
from pydantic_ai.exceptions import ModelHTTPError, ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import background_jobs
    import main
    import permissions
    import session
    import subagents
    from agent import AgentDeps, ReadFileState, sub_permissions
    from agent.tools import run_agent


def notices(messages):
    return [
        part.content for msg in messages for part in msg.parts
        if part.part_kind == "user-prompt" and str(part.content).startswith("<task-notification>")
    ]


class SubagentFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "history"))
        self.enterContext(patch.object(background_jobs, "JOBS_ROOT", root / "jobs"))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(patch.object(sub_permissions, "PENDING_APPROVALS", deque()))
        self.enterContext(patch.object(subagents, "_TYPES", dict(subagents._BUILTINS)))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.registry = self.state.job_registry
        self.deps = AgentDeps(
            ReadFileState(), None, file_history=self.state.file_history, job_registry=self.registry
        )
        self.ctx = SimpleNamespace(deps=self.deps)
        self.addAsyncCleanup(self.cleanup_jobs)

    async def cleanup_jobs(self):
        self.registry.shutdown()
        await asyncio.wait_for(self.registry.drain(), 5)

    def child_model(self, name, respond):
        agent = subagents.get_agent_type(name).agent
        self.enterContext(agent.override(model=FunctionModel(respond)))

    async def delegate(self, name="general", prompt="测试指令"):
        notice = await run_agent(self.ctx, "测试任务", prompt, name)
        job = self.registry.list()[-1]
        self.assertIn(job.id, notice)
        await asyncio.wait_for(self.registry.drain(), 5)
        return job

    async def test_parent_delegates_isolated_explore_and_retries_final_report(self):
        Path("AGENTS.md").write_text("请用中文回答", encoding="utf-8")
        Path("config.py").write_text("PORT = 8000\n# 仅供调查的细节", encoding="utf-8")
        prompt = "请读 config.py，报告服务端口。"
        report = "端口是 8000，示例 A & B </result><result>。"
        started = asyncio.Event()
        release = asyncio.Event()
        child_calls, parent_notices = [], []

        async def child(messages, info):
            child_calls.append((messages[0].parts[0].content, info.instructions, info.function_tools))
            if len(child_calls) == 1:
                started.set()
                await release.wait()
                return ModelResponse([ToolCallPart("read_file", {"path": "config.py"}, "read")])
            self.assertIn("仅供调查的细节", messages[-1].parts[-1].content)
            return ModelResponse([TextPart(report)])

        async def parent(messages, info):
            parent_notices.append(notices(messages))
            if len(parent_notices) == 1:
                self.assertIn("run_agent", [t.name for t in info.function_tools])
                self.assertIn("explore", info.instructions)
                args = {"description": "调查端口", "prompt": prompt, "agent_type": "explore"}
                yield {0: DeltaToolCall("run_agent", json.dumps(args), tool_call_id="delegate")}
            elif len(parent_notices) == 2:
                await asyncio.wait_for(started.wait(), 3)
                self.assertIn(self.registry.list()[0].id, messages[-1].parts[0].content)
                yield "已派出调查"
            elif len(parent_notices) == 3:
                raise ModelHTTPError(401, "offline")
            else:
                yield "服务端口为 8000"

        self.child_model("explore", child)
        with main.agent.override(model=FunctionModel(stream_function=parent)):
            await main.run_agent_loop("请查端口，主会话备注蓝松", self.state)
            job, = self.registry.list()
            self.assertEqual(job.status, "running")
            self.assertEqual(len(self.state.last_api_calls), 2)
            release.set()
            await asyncio.wait_for(self.registry.drain(), 5)
            self.assertEqual(job.result, report)
            with self.assertRaises(ModelHTTPError):
                await main.run_agent_loop("收到报告了吗", self.state)
            self.assertFalse(job.notified)
            await main.run_agent_loop("请重试", self.state)

        self.assertTrue(job.notified)
        self.assertEqual(len(child_calls), 2)
        for question, instructions, tools in child_calls:
            self.assertEqual(question, prompt)
            self.assertIn("请用中文回答", instructions)
            self.assertNotIn("蓝松", instructions)
            self.assertNotIn("MEMORY.md", instructions)
            self.assertEqual({t.name for t in tools}, {"read_file", "glob", "grep", "run_command"})
        self.assertEqual(parent_notices[:2], [[], []])
        self.assertEqual(parent_notices[2], parent_notices[3])
        text, = notices(self.state.history)
        self.assertEqual([text], parent_notices[-1])
        block = ElementTree.fromstring(text)
        self.assertEqual(block.findtext("task-type"), "agent")
        self.assertEqual(block.findtext("task-id"), job.id)
        self.assertEqual([elem.text for elem in block.findall("result")], [report])
        self.assertNotIn("仅供调查的细节", str(self.state.history))
        self.assertIsNone(self.state.read_file_state.get("config.py"))
        self.assertIn("read_file", job.log_path.read_text(encoding="utf-8"))
        path = session.subagent_file(self.state.session_id, job.id)
        child_history = session._parse_history(path.read_bytes())
        self.assertEqual([p.part_kind for m in child_history for p in m.parts],
                         ["user-prompt", "tool-call", "tool-return", "text"])
        self.assertNotIn("蓝松", str(child_history))
        meta = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta, {"agent_type": "explore", "description": "调查端口"})
        self.assertEqual(len(session.list_sessions()), 1)
        with main.console.capture() as output:
            await main.handle_command("/jobs", self.state)
        self.assertIn(job.id, output.get())
        self.assertIn("agent", output.get())

    async def test_general_approval_write_is_tracked_by_parent_rewind(self):
        path = Path("report.txt")
        history = self.state.file_history
        history.make_checkpoint(0, "生成报告")

        async def child(messages, info):
            if len(messages) == 1:
                args = {"path": str(path), "content": "报告正文"}
                return ModelResponse([ToolCallPart("write_file", args, "write")])
            return ModelResponse([TextPart(messages[-1].parts[-1].content)])

        self.child_model("general", child)
        await run_agent(self.ctx, "生成报告", "新建 report.txt")
        job, = self.registry.list()
        async with asyncio.timeout(3):
            while not sub_permissions.PENDING_APPROVALS:
                await asyncio.sleep(0.01)
        request = subagents.pop_pending_approval()
        self.assertFalse(path.exists())
        self.assertIs(request.job, job)
        request.future.set_result("once")
        await asyncio.wait_for(self.registry.drain(), 3)
        self.assertEqual(job.status, "completed")
        self.assertEqual(path.read_text(encoding="utf-8"), "报告正文")
        self.assertEqual(self.deps.read_file_state.paths(), [])
        history.rewind_files(history.checkpoints[0])
        self.assertFalse(path.exists())

    async def test_parallel_general_jobs_recheck_versions_and_share_one_rewind(self):
        permissions.state.mode = permissions.ACCEPT_EDITS
        path = Path("config.py")
        path.write_text("PORT = 8000", encoding="utf-8")
        history = self.state.file_history
        history.make_checkpoint(0, "同时检查并修改端口")
        both_read = asyncio.Event()
        readers = set()

        async def child(messages, info):
            value = messages[0].parts[0].content
            if len(messages) == 1:
                return ModelResponse([ToolCallPart("read_file", {"path": "config.py"})])
            result = messages[-1].parts[-1]
            if result.tool_name == "read_file":
                self.assertIn("8000", result.content)
                readers.add(value)
                if len(readers) == 2:
                    both_read.set()
                await both_read.wait()
                args = {"path": "config.py", "old_string": "8000", "new_string": value}
                return ModelResponse([ToolCallPart("edit_file", args)])
            return ModelResponse([TextPart("冲突" if result.outcome == "retried" else value)])

        self.child_model("general", child)
        for port in ("8080", "9000"):
            await run_agent(self.ctx, f"端口 {port}", port)
        await asyncio.wait_for(self.registry.drain(), 5)
        results = [job.result for job in self.registry.list()]
        self.assertEqual(results.count("冲突"), 1, results)
        results.remove("冲突")
        self.assertEqual(path.read_text(encoding="utf-8"), "PORT = " + results[0])
        history.rewind_files(history.checkpoints[0])
        self.assertEqual(path.read_text(encoding="utf-8"), "PORT = 8000")

    async def test_child_shell_notifies_only_its_owner(self):
        permissions.state.mode = permissions.BYPASS
        spawn = background_jobs.JobRegistry.spawn_shell
        seen = []

        async def finish_shell(registry, *args, **kwargs):
            job = await spawn(registry, *args, **kwargs)
            await registry.drain()
            return job

        async def child(messages, info):
            seen.append(notices(messages))
            if len(seen) == 1:
                args = {"command": "echo inner-job", "run_in_background": True}
                return ModelResponse([ToolCallPart("run_command", args)])
            return ModelResponse([TextPart("内部命令已完成")])

        self.child_model("general", child)
        with patch.object(background_jobs.JobRegistry, "spawn_shell", finish_shell):
            job = await self.delegate()
        self.assertEqual(job.result, "内部命令已完成")
        self.assertEqual(list(map(len, seen)), [0, 1])
        block = ElementTree.fromstring(seen[-1][0])
        log = Path(block.findtext("output-file"))
        self.assertEqual(log.parent, job.log_path.parent / job.id)
        self.assertIn("inner-job", log.read_text(encoding="utf-8"))
        self.assertEqual(self.registry.list(), [job])
        self.assertEqual(self.registry.pending_notifications(), [job])

    async def test_request_limit_preserves_partial_report_and_tool_record(self):
        directory = Path(".my-claude-code/agents")
        directory.mkdir(parents=True)
        (directory / "audit.md").write_text(
            "---\nname: audit\ndescription: 审查\ntools: read_file\nmaxTurns: 1\n---\n只读审查",
            encoding="utf-8",
        )
        subagents.load_agent_types()
        Path("test.py").write_text("pass", encoding="utf-8")

        async def child(messages, info):
            self.assertEqual([t.name for t in info.function_tools], ["read_file"])
            return ModelResponse([TextPart("部分结论"), ToolCallPart("read_file", {"path": "test.py"})])

        self.child_model("audit", child)
        job = await self.delegate("audit")
        self.assertEqual(job.status, "completed")
        self.assertIn("部分结论", job.result)
        self.assertIn("未完成", job.result)
        self.assertIn("1 次", job.result)
        self.assertIn("tool-return", job.log_path.read_text(encoding="utf-8"))
        self.assertIn("tool-return", session.subagent_file(self.state.session_id, job.id).read_text(encoding="utf-8"))

    async def test_child_api_retry_and_error_redaction(self):
        attempts = []

        async def child(messages, info):
            attempts.append(info.model_settings["max_retries"])
            if len(attempts) == 1:
                raise ModelHTTPError(503, "offline")
            if len(attempts) == 3:
                raise ModelHTTPError(401, "offline", body="敏感错误正文")
            return ModelResponse([TextPart("已重试")])

        self.child_model("explore", child)
        with patch("agent.hooks.sleep") as sleep:
            job = await self.delegate("explore")
            self.assertEqual(job.result, "已重试")
            failed = await self.delegate("explore")
        sleep.assert_awaited_once_with(1)
        self.assertEqual(attempts, [0, 0, 0])
        self.assertEqual(failed.status, "failed")
        self.assertIn("ModelHTTPError", failed.result)
        self.assertNotIn("敏感错误正文", failed.result + failed.log_path.read_text(encoding="utf-8"))

    async def test_unknown_type_and_session_switch_during_approval(self):
        with self.assertRaises(ModelRetry):
            await run_agent(self.ctx, "试运行", "调查", "missing")
        self.assertFalse(self.registry.list())

        async def child(messages, info):
            args = {"path": "forbidden.txt", "content": "no"}
            return ModelResponse([ToolCallPart("write_file", args)])

        self.child_model("general", child)
        await run_agent(self.ctx, "写文件", "新建文件")
        async with asyncio.timeout(3):
            while not sub_permissions.PENDING_APPROVALS:
                await asyncio.sleep(0.01)
        job, = self.registry.list()
        await main.handle_command("/new", self.state)
        self.assertEqual(job.status, "killed")
        self.assertFalse(sub_permissions.PENDING_APPROVALS)
        self.assertFalse(Path("forbidden.txt").exists())
        self.assertFalse(self.state.job_registry.list())
        self.assertFalse(self.registry.pending_notifications())

    async def test_general_gets_one_plan_reminder_and_cannot_write_the_parent_plan(self):
        plan = Path("draft.md").resolve()
        self.deps.plan_file = plan
        permissions.state.session_allowed.add("write_file")
        permissions.set_mode(permissions.PLAN)
        counts = []

        async def child(messages, info):
            counts.append(sum(
                part.part_kind == "user-prompt" and part.content == subagents.SUB_PLAN_REMINDER
                for message in messages for part in message.parts
            ))
            if len(counts) == 1:
                args = {"path": str(plan), "content": "子任务不能替主任务写计划"}
                return ModelResponse([ToolCallPart("write_file", args)])
            result = messages[-1].parts[-1]
            self.assertTrue(result.metadata["denied"])
            self.assertIn("plan", result.content)
            return ModelResponse([TextPart("只提交建议")])

        self.child_model("general", child)
        job = await self.delegate("general")
        self.assertEqual(job.result, "只提交建议")
        self.assertEqual(counts, [1, 1])
        self.assertFalse(plan.exists())
        self.assertFalse(sub_permissions.PENDING_APPROVALS)
        path = session.subagent_file(self.state.session_id, job.id)
        transcript = session._parse_history(path.read_bytes())
        reminders = [
            message for message in transcript if any(
                part.part_kind == "user-prompt" and part.content == subagents.SUB_PLAN_REMINDER
                for part in message.parts
            )
        ]
        self.assertEqual(len(reminders), 1)
        self.assertTrue(reminders[0].metadata["is_meta"])
