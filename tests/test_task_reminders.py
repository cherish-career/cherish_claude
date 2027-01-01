"""在临时目录验证任务提醒、文件提醒、工具回传和会话历史。"""
import io
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic_ai import models
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import session
    from agent.hooks import _scan_task_turn_counters
    from agent.reminders import TASK_REMINDER_PREFIX, build_task_reminder_text
    from classifier import build_transcript


class TaskReminderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch("tasks_store._data_root", return_value=root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "history"))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()

    def test_count_responses_not_lookups_as_writes_or_local_file_references(self):
        def tool(name, call_id):
            return ModelResponse(parts=[ToolCallPart(name, {}, tool_call_id=call_id)])

        messages = [
            tool("task_create", "1"), tool("read_file", "mention_local"),
            tool("task_list", "2"), tool("task_get", "3"),
        ]
        self.assertEqual(_scan_task_turn_counters(messages), (2, 3))
        messages.append(tool("task_update", "4"))
        self.assertEqual(_scan_task_turn_counters(messages), (0, 4))
        text = build_task_reminder_text(self.state.tasks_store)
        messages.append(ModelRequest(parts=[UserPromptPart(text)], metadata={"is_meta": True}))
        messages.append(ModelResponse(parts=[TextPart("完成")]))
        self.assertEqual(_scan_task_turn_counters(messages), (1, 1))

    async def test_six_responses_then_four_more_with_file_change_and_network_retry(self):
        store = self.state.tasks_store
        store.create("检查接口", "长描述无需写入提醒")
        store.update("1", status="in_progress")
        config = Path("config.py")
        config.write_text("PORT = 8000", encoding="utf8")
        attempts = []

        async def stream(messages, info):
            texts = [p.content for p in messages[-1].parts if p.part_kind == "user-prompt"]
            attempts.append(texts)
            if len(attempts) == 7:
                raise ModelHTTPError(503, "offline")
            yield "收到"

        with main.agent.override(model=FunctionModel(stream_function=stream)), patch("agent.hooks.sleep") as sleep:
            await main.run_agent_loop("读 @config.py", self.state)
            for i in range(5):
                await main.run_agent_loop(f"继续 {i}", self.state)
            changed = config.stat().st_mtime_ns + 2_000_000_000
            config.write_text("PORT = 9000", encoding="utf8")
            os.utime(config, ns=(changed, changed))
            for i in range(5):
                await main.run_agent_loop(f"查询 {i}", self.state)
        sleep.assert_awaited_once_with(1)
        self.assertEqual(attempts[6], attempts[7])
        self.assertEqual([i for i, texts in enumerate(attempts) if any(
            TASK_REMINDER_PREFIX in text for text in texts
        )], [6, 7, 11])
        self.assertIn("config.py", attempts[6][1])
        self.assertIn("#1. [in_progress] 检查接口", attempts[6][2])
        self.assertNotIn("长描述", attempts[6][2])

        history = session.load_history(self.state.session_id)
        self.assertEqual(history, self.state.history)
        notices = [m for m in history if (m.metadata or {}).get("is_meta")]
        self.assertEqual(len(notices), 3)  # 文件一次，任务两次，网络重试不重复写。
        self.assertNotIn(TASK_REMINDER_PREFIX, build_transcript(history, "run_command", {"command": "dir"}))
