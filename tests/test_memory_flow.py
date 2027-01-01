"""用临时项目和离线模型验证一次保存、跨会话召回，以及失败时的状态。"""
import asyncio
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from pydantic_ai import models
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelRequest, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import classifier
    import main
    import permissions
    import session
    import tasks_store
    from memory import background, recall, store


TOPIC = "project_demo.md"
BODY = "---\nname: 演示代号\ndescription: 项目内部代号\ntype: project\n---\n蓝松47"
INDEX = f"- [演示代号]({TOPIC}) — 需要内部名称时参考"


class MemoryFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "projects"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.approval = self.enterContext(patch.object(permissions, "prompt_approval", return_value="deny"))
        self.select = self.enterContext(patch.object(recall, "_select", return_value=[TOPIC]))
        store.ensure_memory_dir()
        self.topic = store.memory_dir() / TOPIC
        self.state = main.SessionState()

    async def test_save_new_recall_and_resume(self):
        requests = []

        async def stream(messages, info):
            requests.append((messages, info.instructions))
            if len(requests) == 1:
                for i, (path, content) in enumerate(((self.topic, BODY), (store.index_path(), INDEX))):
                    args = json.dumps({"path": str(path), "content": content})
                    yield {i: DeltaToolCall("write_file", args, tool_call_id=f"write-{i}")}
            else:
                yield "收到"

        self.enterContext(main.agent.override(model=FunctionModel(stream_function=stream)))
        state = self.state
        new = await main.run_agent_loop("请记住演示代号", state)
        self.approval.assert_not_awaited()
        self.assertEqual(store.written_memory_files(new), [TOPIC, "MEMORY.md"])
        self.assertIn("尚无 MEMORY.md", requests[0][1])
        self.assertIn(INDEX, requests[1][1])
        self.assertEqual(permissions.compute_decision("edit_file", {"path": str(self.topic)}), "allow")
        for path in (Path.cwd() / "app.md", store.memory_dir() / "run.py"):
            self.assertEqual(permissions.compute_decision("write_file", {"path": str(path)}), "ask")
        with main.console.capture() as listing:
            await main.handle_command("/memory", state)
        self.assertIn(TOPIC, listing.get())
        self.assertIn("MEMORY.md", listing.get())
        self.select.assert_not_awaited()

        await main.handle_command("/new", state)
        sid = state.session_id
        prompt = "演示项目的代号是什么？"
        await main.run_agent_loop(prompt, state)
        self.assertEqual(state.surfaced_memories, {TOPIC})
        self.assertEqual(len(state.last_api_calls), 1)
        self.assertTrue(state.last_api_calls[0].last_is_meta)
        self.assertIn(INDEX, requests[-1][1])
        self.assertNotIn("蓝松47", requests[-1][1])
        question, memory, reply = session.load_history(sid)
        self.assertEqual(question.parts[0].content, prompt)
        self.assertEqual(memory.metadata, {"is_meta": True, "memory_file": TOPIC})
        self.assertIn(BODY, memory.parts[0].content)
        self.assertEqual(reply.parts[0].content, "收到")
        self.assertEqual(session.first_prompt(session.session_file(sid)), prompt)
        self.assertNotIn(INDEX, session.session_file(sid).read_text(encoding="utf-8"))
        self.assertIsNone(state.read_file_state.get(str(self.topic)))

        await main.handle_command("/new", state)
        self.assertFalse(state.surfaced_memories)
        with patch("ui.commands.questionary.select") as select, main.console.capture() as replay:
            select.return_value.ask_async = AsyncMock(return_value=sid)
            await main.handle_command("/resume", state)
        self.assertNotIn("蓝松47", replay.get())
        self.assertEqual(state.surfaced_memories, {TOPIC})
        await main.run_agent_loop("再说一次好吗", state)
        self.select.assert_awaited_once()
        self.assertEqual(session.load_history(sid), state.history)
        # 合并到上一条请求的记忆也不能被当成用户授权。
        transcript = classifier.build_transcript(requests[-1][0], "run_command", {"command": "test"})
        self.assertIn(prompt, transcript)
        self.assertNotIn("蓝松47", transcript)

    async def test_mentions_memory_retry_and_tools_do_not_duplicate(self):
        Path("demo.txt").write_text("演示文件", encoding="utf-8")
        self.topic.write_text(BODY, encoding="utf-8")
        seen = []

        async def stream(messages, info):
            texts = [p.content for m in messages for p in m.parts if p.part_kind == "user-prompt"]
            seen.append(texts)
            if len(seen) == 1:
                raise ModelHTTPError(503, "offline")
            if len(seen) == 2:
                yield {0: DeltaToolCall("task_list", "{}", tool_call_id="tasks")}
            else:
                yield "完成"

        prompt = "结合 @demo.txt 解释演示代号"
        with main.agent.override(model=FunctionModel(stream_function=stream)), patch("agent.hooks.sleep"):
            await main.run_agent_loop(prompt, self.state)
        self.assertEqual(len(seen), 3)
        for texts in seen:
            self.assertEqual(len(texts), 2)
            self.assertEqual(texts[0], prompt)
            self.assertIn(BODY, texts[1])
        self.select.assert_awaited_once()
        self.assertEqual([c.attempts for c in self.state.last_api_calls], [2, 1])
        history = session.load_history(self.state.session_id)
        self.assertEqual(history, self.state.history)
        self.assertEqual(sum(bool(m.metadata and m.metadata.get("memory_file")) for m in history), 1)
        self.assertEqual(session.list_sessions()[0][2], prompt)

    async def test_failed_or_cancelled_round_does_not_consume_recall(self):
        self.topic.write_text(BODY, encoding="utf-8")
        failures = [ModelHTTPError(400, "offline"), asyncio.CancelledError()]

        async def stream(messages, info):
            if failures:
                raise failures.pop(0)
            yield "完成"

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            for error in (ModelHTTPError, asyncio.CancelledError):
                with self.assertRaises(error):
                    await main.run_agent_loop("演示代号是什么", self.state)
                self.assertEqual(self.state.history, [])
                self.assertFalse(self.state.surfaced_memories)
                self.assertFalse(session.session_file(self.state.session_id).exists())
            await main.run_agent_loop("演示代号是什么", self.state)
        self.assertEqual(self.select.await_count, 3)
        self.assertEqual(self.state.surfaced_memories, {TOPIC})

    async def test_title_skips_leading_reminders(self):
        prompt = ModelRequest([UserPromptPart("真实提问")])
        reminder = ModelRequest([UserPromptPart("旧提醒")], metadata={"is_meta": True})
        session.append_messages(self.state.session_id, [reminder, prompt])
        self.assertEqual(session.list_sessions()[0][2], "真实提问")

    async def test_cli_schedules_only_successful_chat_and_drains(self):
        self.enterContext(patch.object(main.mcp_servers, "USER_CONFIG", Path("no-user-mcp.json")))

        async def stream(messages, info):
            if messages[-1].parts[-1].content == "失败":
                raise ModelHTTPError(400, "offline")
            yield "完成"

        async def run(on_submit, on_system):
            for line in ("你好", "/memory", "/dream", "失败", "/exit"):
                await on_submit(line)

        self.enterContext(main.agent.override(model=FunctionModel(stream_function=stream)))
        repl = self.enterContext(patch.object(main, "Repl"))
        repl.return_value.run = run
        schedule = self.enterContext(patch.object(background, "schedule"))
        drain = self.enterContext(patch.object(background, "drain"))
        dream = self.enterContext(patch.object(background, "dream", side_effect=OSError("secret-detail")))
        with main.console.capture() as output:
            await main.main()
        state = repl.call_args.args[0]
        schedule.assert_called_once_with(state, state.history)
        dream.assert_awaited_once_with(state.history, force=True, session_id=state.session_id)
        self.assertNotIn("secret-detail", output.get())
        drain.assert_awaited_once()
