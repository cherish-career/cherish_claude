"""离线模拟模型管理任务。主循环、权限检查、工具执行和两类持久化都走实际代码。"""
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from pydantic_ai import models
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import permissions
    import session
    import tasks_store


def call(call_id, tool, **args):
    return DeltaToolCall(tool, json.dumps(args, ensure_ascii=False), tool_call_id=call_id)


class TaskFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "history"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root / "data"))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.approve = self.enterContext(patch("permissions.prompt_approval", return_value="deny"))
        self.classify = self.enterContext(patch("classifier.classify"))
        self.state = main.SessionState()

    async def run_turn(self, *batches):
        """每批是一条模型响应。下一次请求里读取真实的工具返回并校验调用 ID。"""
        pending = iter(batches)
        replies = []

        async def stream(messages, info):
            replies.extend(p for p in messages[-1].parts if p.part_kind == "tool-return")
            batch = next(pending, None)
            yield dict(enumerate(batch)) if batch else "已处理"

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop("整理当前会话的任务", self.state)
        self.assertEqual([p.tool_call_id for p in replies], [
            tool.tool_call_id for batch in batches for tool in batch
        ])
        self.approve.assert_not_awaited()
        self.classify.assert_not_awaited()
        return replies

    async def test_batch_create_update_and_query(self):
        first, second, start, link, listing, detail, finish = await self.run_turn(
            [
                call("a", "task_create", subject="开发", description="实现接口", active_form="正在开发"),
                call("b", "task_create", subject="验证", description="跑回归测试"),
            ],
            [
                call("start", "task_update", task_id="1", status="in_progress", add_blocks=["2"]),
                call("link", "task_update", task_id="2", add_blocked_by=["1"]),
                # 同一批工具调用中，后面的查询应当看见刚刚写入的状态。
                call("list", "task_list"),
                call("detail", "task_get", task_id="1"),
            ],
            [call("finish", "task_update", task_id="1", status="completed")],
        )
        self.assertEqual(first.content, {"id": "1", "subject": "开发"})
        self.assertEqual(second.content, {"id": "2", "subject": "验证"})
        self.assertEqual(start.content["task"], detail.content)
        self.assertEqual(detail.content["description"], "实现接口")
        self.assertEqual(detail.content["active_form"], "正在开发")
        self.assertEqual(detail.content["blocks"], ["2"])
        self.assertEqual(link.content["task"]["blocked_by"], ["1"])
        self.assertEqual(listing.content, [
            {"id": "1", "subject": "开发", "status": "in_progress", "blocked_by": []},
            {"id": "2", "subject": "验证", "status": "pending", "blocked_by": ["1"]},
        ])
        self.assertEqual(finish.content["task"]["status"], "completed")
        self.assertEqual(self.state.tasks_store.get("1").status, "completed")
        self.assertEqual(session.load_history(self.state.session_id), self.state.history)

    async def test_bad_arguments_go_back_to_model_for_correction(self):
        missing, empty = await self.run_turn(
            [call("missing", "task_get", task_id="9")],
            [call("empty", "task_list")],
        )
        self.assertEqual(missing.outcome, "retried")
        self.assertIn("task_list", missing.content)
        self.assertEqual(empty.content, [])
        self.assertEqual([c.attempts for c in self.state.last_api_calls], [1, 1, 1])

        _, invalid, corrected = await self.run_turn(
            [call("new", "task_create", subject="写文档", description="补充示例")],
            [call("invalid", "task_update", task_id="1")],
            [call("fixed", "task_update", task_id="1", status="in_progress")],
        )
        self.assertEqual(invalid.outcome, "retried")
        self.assertEqual(corrected.content["task"]["status"], "in_progress")

    async def test_new_resume_and_delete_use_the_selected_session(self):
        permissions.state.mode = permissions.AUTO
        await self.run_turn([call("old", "task_create", subject="旧任务", description="第一份")])
        old_id = self.state.session_id
        await main.handle_command("/new", self.state)
        new_id = self.state.session_id
        self.assertNotEqual(old_id, new_id)
        self.assertEqual(self.state.tasks_store.list(), [])
        created, = await self.run_turn([call("new", "task_create", subject="新任务", description="第二份")])
        self.assertEqual(created.content["id"], "1")

        async def resume(sid):
            current = self.state.tasks_store
            with patch("ui.commands.questionary.select") as select:
                select.return_value.ask_async = AsyncMock(return_value=sid)
                await main.handle_command("/resume", self.state)
            if sid is None:
                self.assertIs(self.state.tasks_store, current)
                return
            self.assertEqual(self.state.session_id, sid)
            self.assertEqual(self.state.tasks_store.session_id, sid)

        await resume(None)
        await resume(old_id)
        self.assertEqual([t.subject for t in self.state.tasks_store.list()], ["旧任务"])
        deleted, = await self.run_turn([call("remove", "task_update", task_id="1", status="deleted")])
        self.assertTrue(deleted.content["deleted"])
        await resume(new_id)
        self.assertEqual(self.state.tasks_store.get("1").subject, "新任务")
        await resume(old_id)
        self.assertEqual(self.state.tasks_store.list(), [])
