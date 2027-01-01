"""普通子任务与 fork 共用的执行器。用临时目录和离线模型检查历史、权限和回退。"""
import asyncio
import json
import os
import unittest
from contextlib import chdir
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic_ai import Agent, models
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.toolsets import FunctionToolset

with patch.dict(os.environ, API_KEY="offline-test"):
    import background_jobs
    import permissions
    import session
    import subagents
    from agent import AgentDeps, ReadFileState
    from agent.tools import edit_file, read_and_register, write_file
    from file_history import FileHistory


class ForkJobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "history"))
        self.enterContext(patch.object(background_jobs, "JOBS_ROOT", root / "jobs"))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.registry = background_jobs.JobRegistry("parent")
        self.parent = AgentDeps(
            ReadFileState(), None, job_registry=self.registry, file_history=FileHistory("parent"),
            plan_file=root / "plan.md",
        )
        self.history = [
            ModelRequest([UserPromptPart("父会话提问")]),
            ModelResponse([TextPart("父会话回复"), ToolCallPart("run_agent", {}, "delegate")]),
            ModelRequest([ToolReturnPart("run_agent", "已派出", "delegate")]),
            ModelRequest([UserPromptPart("分支指令")]),
        ]
        self.addAsyncCleanup(self.cleanup_jobs)

    async def cleanup_jobs(self):
        self.registry.shutdown()
        await asyncio.wait_for(self.registry.drain(), 5)

    async def run_job(self, respond, *, max_turns=2):
        agent = Agent(FunctionModel(respond), deps_type=AgentDeps, capabilities=[subagents.sub_hooks])
        reads = deepcopy(self.parent.read_file_state)

        async def run(job):
            await subagents.run_agent_job(
                agent, job, self.parent,
                title=f"fork {job.id}", task="分支指令", agent_type="fork", max_turns=max_turns,
                read_file_state=reads, message_history=self.history,
                toolsets=[FunctionToolset([edit_file, write_file])],
            )

        job = await self.registry.spawn_agent("核对源码", run)
        await asyncio.wait_for(self.registry.drain(), 5)
        self.assertEqual(job.status, "completed", job.result)
        path = session.subagent_file("parent", job.id)
        meta = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta, {"agent_type": "fork", "description": "核对源码"})
        # 达到请求上限时记录可能以工具结果结尾，不能用只接受完整主会话的 load_history。
        records = b",".join(path.read_bytes().splitlines())
        return job, ModelMessagesTypeAdapter.validate_json(b"[" + records + b"]")

    def test_custom_agent_cannot_shadow_fork(self):
        self.enterContext(patch.dict(subagents._TYPES))
        directory = Path(".my-claude-code/agents")
        directory.mkdir(parents=True)
        (directory / "fork.md").write_text(
            "---\nname: fork\ndescription: 同名角色\n---\n请审查代码。", encoding="utf-8",
        )
        with self.assertRaisesRegex(RuntimeError, "重名"):
            subagents.load_agent_types()
        self.assertIsNone(subagents.get_agent_type("fork"))
        self.assertIn("fork", subagents.format_agent_listing())

    async def test_plan_reminder_and_tool_pairs_survive_long_history(self):
        permissions.set_mode(permissions.PLAN)
        counts = []

        async def respond(messages, info):
            counts.append(sum(
                isinstance(p, UserPromptPart) and p.content == subagents.SUB_PLAN_REMINDER
                for m in messages for p in m.parts
            ))
            if len(counts) == 1:
                args = {"path": str(self.parent.plan_file), "content": "越权写入"}
                return ModelResponse([ToolCallPart("write_file", args, "write")])
            self.assertTrue(messages[-1].parts[-1].metadata["denied"])
            return ModelResponse([TextPart("仅汇报建议")])

        job, transcript = await self.run_job(respond)
        self.assertEqual(job.result, "仅汇报建议")
        self.assertFalse(self.parent.plan_file.exists())
        self.assertEqual(counts, [1, 1])
        parts = [p for m in transcript for p in m.parts]
        self.assertEqual([p.content for p in parts if isinstance(p, UserPromptPart)], [
            "父会话提问", "分支指令", subagents.SUB_PLAN_REMINDER,
        ])
        self.assertEqual([p.tool_call_id for p in parts if isinstance(p, ToolReturnPart)], ["delegate", "write"])
        self.assertEqual(parts[-1].content, job.result)
        self.assertEqual(len(self.history), 4)

    async def test_inherited_read_edit_rewind_and_partial_report(self):
        permissions.set_mode(permissions.ACCEPT_EDITS)
        path = Path("config.py")
        path.write_text("PORT = 8000", encoding="utf-8")
        read_and_register(self.parent.read_file_state, str(path))
        history = self.parent.file_history
        history.make_checkpoint(0, "调整端口")

        async def respond(messages, info):
            args = {"path": str(path), "old_string": "8000", "new_string": "8080"}
            return ModelResponse([TextPart("已定位端口"), ToolCallPart("edit_file", args, "edit")])

        job, transcript = await self.run_job(respond, max_turns=1)
        self.assertIn("1 次", job.result)
        self.assertIn("已定位端口", job.result)
        self.assertNotIn("父会话回复", job.result)
        self.assertIn("tool-return edit_file", job.log_path.read_text(encoding="utf-8"))
        self.assertEqual(transcript[-1].parts[-1].tool_call_id, "edit")
        self.assertEqual(path.read_text(encoding="utf-8"), "PORT = 8080")
        self.assertEqual(self.parent.read_file_state.get(str(path))["content"], "PORT = 8000")
        history.rewind_files(history.checkpoints[0])
        self.assertEqual(path.read_text(encoding="utf-8"), "PORT = 8000")
