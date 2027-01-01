"""用真实的主循环和一次性模型请求验证 /btw 的上下文、并发和会话边界。"""
import asyncio
import io
import os
import unittest
from contextlib import chdir, redirect_stdout
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from pydantic_ai import models
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import background_jobs
    import btw
    import fork
    import main
    import permissions
    import session
    import tasks_store


def texts(messages):
    return [
        part.content for message in messages for part in message.parts
        if isinstance(part, (UserPromptPart, TextPart))
    ]


class BtwFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "projects"))
        self.enterContext(patch.object(background_jobs, "JOBS_ROOT", root / "jobs"))
        self.enterContext(patch.object(main.skills, "USER_SKILLS_DIR", root / "skills"))
        self.enterContext(patch.object(main.mcp_servers, "RECORDS", []))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.primary = []
        self.secondary = []
        self.answers = []

        async def main_stream(messages, info):
            self.primary.append((list(messages), info))
            yield "已记下端口 8000。"

        async def respond(messages, info):
            self.secondary.append((list(messages), info))
            return self.answers.pop(0)

        self.enterContext(main.agent.override(model=FunctionModel(respond, stream_function=main_stream)))

    async def command(self, text):
        self.assertEqual(await main.handle_command(text, self.state), "continue")

    async def test_followups_reuse_the_main_request_without_changing_history_or_usage(self):
        Path("AGENTS.md").write_text("使用第一版约定", encoding="utf-8")
        await main.run_agent_loop("当前端口是 8000", self.state)
        original = deepcopy(self.state.history)
        usage = self.state.input_tokens, self.state.output_tokens
        calls = list(self.state.last_api_calls)
        checkpoints = list(self.state.file_history.checkpoints)
        Path("AGENTS.md").write_text("改为第二版约定", encoding="utf-8")
        self.answers = [
            ModelResponse(parts=[TextPart("临时答案 8000")]),
            ModelResponse(parts=[TextPart("加一得到 8001")]),
        ]
        await self.command("/btw 当前端口是多少？")
        await self.command("/btw 它加一呢？")
        self.assertIn("临时答案 8000", self.output.getvalue())
        self.assertEqual(len(self.secondary), 2)
        (first, info), (second, _) = self.secondary
        self.assertEqual(texts(first)[:2], texts(original))
        self.assertIn("当前端口是多少？", texts(first)[-1])
        self.assertEqual(texts(second)[-3:-1], ["当前端口是多少？", "临时答案 8000"])
        self.assertIn("它加一呢？", texts(second)[-1])
        self.assertEqual(info.instructions, self.primary[0][1].instructions)
        self.assertEqual(info.function_tools, self.primary[0][1].function_tools)
        self.assertEqual(info.model_settings, self.primary[0][1].model_settings)
        self.assertEqual(self.state.history, original)
        self.assertEqual(session.load_history(self.state.session_id), original)
        self.assertEqual((self.state.input_tokens, self.state.output_tokens), usage)
        self.assertEqual(self.state.last_api_calls, calls)
        self.assertEqual(self.state.file_history.checkpoints, checkpoints)
        await main.run_agent_loop("继续主线", self.state)
        self.assertIn("第二版约定", self.primary[-1][1].instructions)
        self.assertNotIn("临时答案", str(self.primary[-1][0]))
        self.assertNotIn("它加一", str(self.state.history))

    async def test_live_pending_call_gets_a_placeholder_only_in_the_side_request(self):
        pending, release = asyncio.Event(), asyncio.Event()

        async def confirm(name, args):
            pending.set()
            await release.wait()
            return "deny"

        async def stream(messages, info):
            if messages[-1].parts[-1].part_kind == "user-prompt":
                yield {0: DeltaToolCall("write_file", '{"path":"demo.txt","content":"x"}', tool_call_id="write")}
            else:
                yield "用户拒绝了写入"

        async def side(messages, info):
            self.secondary.append((messages, info))
            return ModelResponse(parts=[TextPart("尚未写入")])

        with (
            main.agent.override(model=FunctionModel(side, stream_function=stream)),
            patch.object(permissions, "prompt_approval", side_effect=confirm),
        ):
            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                group.create_task(main.run_agent_loop("创建演示文件", self.state))
                await pending.wait()
                self.assertFalse(self.state.history)
                await self.command("/btw 当前进行到哪了？")
                history = self.secondary[0][0]
                self.assertIn("创建演示文件", texts(history))
                placeholder, = [p for msg in history for p in msg.parts if isinstance(p, ToolReturnPart)]
                self.assertEqual((placeholder.tool_call_id, placeholder.content), ("write", btw.STILL_RUNNING))
                self.assertFalse(self.state.history)
                self.assertIsNotNone(self.state.live_run)
                release.set()
        self.assertIsNone(self.state.live_run)
        self.assertNotIn(btw.STILL_RUNNING, str(self.state.history))
        self.assertNotIn("尚未写入", str(self.state.history))
        self.assertIn("用户拒绝", str(self.state.history))
        self.assertFalse(Path("demo.txt").exists())

    async def test_direct_request_never_runs_a_tool_or_saves_an_empty_response(self):
        await main.run_agent_loop("记录端口", self.state)
        self.answers = [
            ModelResponse(parts=[ToolCallPart("write_file", {"path": "never", "content": "x"})]),
            ModelResponse(parts=[TextPart(" ")]),
        ]
        with patch.object(permissions, "prompt_approval") as approval:
            await self.command("/btw 请求写入")
            await self.command("/btw 再问一次")
        approval.assert_not_awaited()
        self.assertEqual(len(self.secondary), 2)
        self.assertIn("不会执行工具", self.output.getvalue())
        self.assertIn("没有给出回答", self.output.getvalue())
        self.assertFalse(Path("never").exists())
        self.assertFalse(self.state.btw_exchanges)

    async def test_no_request_until_the_current_session_has_its_own_snapshot(self):
        for command in ("/btw", "/subtask", "/btw 问题", "/subtask 任务"):
            await self.command(command)
        self.assertIn("用法：/btw", self.output.getvalue())
        self.assertIn("用法：/subtask", self.output.getvalue())
        self.assertFalse(self.secondary)
        self.assertFalse(self.state.job_registry.list())
        first = self.state.session_id
        await main.run_agent_loop("第一段对话", self.state)
        self.answers = [ModelResponse(parts=[TextPart("仅第一段可见")])]
        await self.command("/btw 记住临时提问")
        await self.command("/new")
        self.assertFalse(self.state.btw_exchanges)
        self.assertIsNone(self.state.cache_safe_params)
        await main.run_agent_loop("另一段对话", self.state)
        with patch("ui.commands.questionary.select") as select:
            select.return_value.ask_async = AsyncMock(return_value=first)
            await self.command("/resume")
        await self.command("/btw 不能复用另一个会话的参数")
        await self.command("/subtask 也不能借用")
        self.assertEqual(len(self.secondary), 1)
        self.assertFalse(self.state.job_registry.list())
        self.assertFalse(self.state.btw_exchanges)
        self.assertIsNone(self.state.cache_safe_params)

    async def test_stale_side_reply_does_not_appear_in_new_session(self):
        await main.run_agent_loop("旧对话", self.state)
        started, resume = asyncio.Event(), asyncio.Event()

        async def respond(*args, **kwargs):
            started.set()
            await resume.wait()
            return ModelResponse(parts=[TextPart("过期回答")])

        with patch.object(btw, "model_request", side_effect=respond):
            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                group.create_task(self.command("/btw 上一个问题"))
                await started.wait()
                await self.command("/new")
                resume.set()
        self.assertNotIn("过期回答", self.output.getvalue())
        self.assertFalse(self.state.btw_exchanges)

    async def test_failed_or_interrupted_turn_keeps_last_successful_snapshot(self):
        await main.run_agent_loop("主对话成功", self.state)
        saved = self.state.cache_safe_params
        for exc in (ModelHTTPError(400, "offline"), asyncio.CancelledError()):
            async def fail(messages, info):
                raise exc
                yield "不会返回"

            with main.agent.override(model=FunctionModel(stream_function=fail)):
                with self.assertRaises(type(exc)):
                    await main.run_agent_loop("失败的一轮", self.state)
            self.assertIsNone(self.state.live_run)
            self.assertIs(self.state.cache_safe_params, saved)
        self.answers = [ModelResponse(parts=[TextPart("仍可提问")])]
        await self.command("/btw 继续")
        self.assertNotIn("失败的一轮", str(self.secondary[0][0]))

    def test_partial_tool_results_are_not_duplicated_or_mutated(self):
        calls = ModelResponse(parts=[ToolCallPart("read_file", {}, "a"), ToolCallPart("task_list", {}, "b")])
        returned = ModelRequest(parts=[ToolReturnPart("read_file", "实际结果", "a")])
        messages = [calls, returned]
        copied = fork.close_pending_tool_calls(messages, lambda part: btw.STILL_RUNNING)
        results = [p for msg in copied for p in msg.parts if isinstance(p, ToolReturnPart)]
        self.assertEqual([(p.tool_call_id, p.content) for p in results], [("a", "实际结果"), ("b", btw.STILL_RUNNING)])
        copied[-2].parts.clear()
        self.assertEqual(len(returned.parts), 1)
        self.assertEqual(len(messages), 2)

    async def test_btw_during_stream_then_subtask_report_back_to_main(self):
        """同一份输入走两条分支。只有后台报告通过系统通知回到主对话。"""
        started, release = asyncio.Event(), asyncio.Event()
        report = "后台核对结果为 8000"
        side_answer = "临时回答为 8001"
        primary, branches = [], []

        async def stream(messages, info):
            primary.append(texts(messages))
            if len(primary) == 1:
                yield "正在核对"
                started.set()
                await release.wait()
                yield "，端口为 8000"
            else:
                yield "主会话收到了报告"

        async def branch(messages, info):
            branches.append(texts(messages))
            answer = side_answer if len(branches) == 1 else report
            return ModelResponse(parts=[TextPart(answer)])

        async def interact(submit, on_system):
            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                group.create_task(submit("默认端口为 8000，帮我检查"))
                await started.wait()
                await submit("/btw 它加一是多少？")
                self.assertFalse(self.state.history)
                release.set()
            await submit("/subtask 只核对上文中的端口")
            await asyncio.wait_for(self.state.job_registry.drain(), 5)
            job, = self.state.job_registry.list()
            self.assertEqual(job.result, report)
            main.submit_job_notifications(self.state.job_registry, repl.return_value)
            request = repl.return_value.submit_system.call_args
            await on_system(*request.args, **request.kwargs)
            self.assertTrue(job.notified)
            await submit("/exit")

        with (
            main.agent.override(model=FunctionModel(branch, stream_function=stream)),
            patch.object(main, "Repl", autospec=True) as repl,
            patch.object(main, "SessionState", return_value=self.state),
            patch.object(main.mcp_servers, "startup", return_value=""),
            patch.object(main.mcp_servers, "shutdown"),
            patch.object(main.background, "schedule"),
        ):
            repl.return_value.is_idle = False
            repl.return_value.run.side_effect = interact
            await main.main()
        self.assertEqual(len(branches), 2)
        self.assertIn("默认端口为 8000", branches[0][0])
        self.assertIn("它加一是多少", branches[0][-1])
        self.assertIn("只核对上文中的端口", branches[1][-1])
        self.assertNotIn(side_answer, str(branches[1]))
        self.assertIn(side_answer, self.output.getvalue())
        self.assertIn(report, primary[1][-1])
        saved = session.load_history(self.state.session_id)
        self.assertIn(report, str(saved))
        self.assertNotIn(side_answer, str(saved))
