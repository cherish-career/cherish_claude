"""离线观察每次发到模型的项目指令、文件过期提醒和历史回放。"""
import io
import os
import platform
import unittest
from contextlib import chdir, redirect_stdout
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from pydantic_ai import models
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import permissions
    import session
    from agent.core import project_context


def reminders(messages):
    # 发送前 SDK 可能合并相邻请求，因此按 part 查找正文，保存后再查消息的 metadata。
    return [
        part.content for msg in messages for part in msg.parts
        if part.part_kind == "user-prompt" and part.content.startswith("<system-reminder>")
    ]


class ContextFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "history"))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.config = Path("config.py")
        self.config.write_bytes(b"PORT = 8000")

    def external_edit(self, port):
        # 显式推进时间，避免文件系统时间精度影响测试。
        changed = self.config.stat().st_mtime_ns + 2_000_000_000
        self.config.write_bytes(f"PORT = {port}".encode())
        os.utime(self.config, ns=(changed, changed))

    def test_optional_project_rules(self):
        context = project_context()
        self.assertIn(os.getcwd(), context)
        self.assertNotIn("AGENTS.md", context)
        rules = Path("AGENTS.md")
        for raw in (b" \t\n", b"\xff"):
            rules.write_bytes(raw)
            self.assertEqual(project_context(), context)
        rules.write_text("使用中文", encoding="utf-8-sig")
        self.assertIn("使用中文", project_context())
        self.assertNotIn("\ufeff", project_context())

    async def test_context_refreshes_between_tool_calls_in_one_turn(self):
        rules = Path("AGENTS.md")
        rules.write_text("项目代号为青松", encoding="utf-8")
        Path("guide.txt").write_text("指南", encoding="utf-8")
        requests = []

        async def stream(messages, info):
            requests.append((info.instructions, reminders(messages)))
            if len(requests) == 1:
                # 第一次请求后用户修改了文件，Agent 只读另一个文件。
                rules.write_text("项目代号为白桦", encoding="utf-8")
                self.external_edit(9000)
                yield {0: DeltaToolCall("read_file", '{"path":"guide.txt"}', tool_call_id="guide")}
            else:
                yield "指南"
                yield "已读"

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop("对比 @config.py 和指南", self.state)
        (first, before), (second, after) = requests
        for instructions in (first, second):
            self.assertIn(os.getcwd(), instructions)
            self.assertIn(platform.system(), instructions)
            self.assertIn(date.today().isoformat(), instructions)
        self.assertIn("项目代号为青松", first)
        self.assertIn("项目代号为白桦", second)
        self.assertNotIn("项目代号为青松", second)
        self.assertEqual(before, [])
        self.assertEqual(len(after), 1)
        self.assertIn("config.py", after[0])
        self.assertNotIn("guide.txt", after[0])
        self.assertEqual(self.state.history[-1].parts[0].content, "指南已读")
        saved = session.session_file(self.state.session_id).read_text(encoding="utf-8")
        self.assertNotIn("项目代号为青松", saved)
        self.assertNotIn("项目代号为白桦", saved)
        self.assertEqual(session.load_history(self.state.session_id), self.state.history)

    async def test_remind_once_per_change_even_on_retry_and_hide_on_resume(self):
        requests = []

        async def stream(messages, info):
            requests.append(reminders(messages))
            if len(requests) == 2:
                raise ModelHTTPError(503, "offline")
            yield "收到"

        with main.agent.override(model=FunctionModel(stream_function=stream)), patch("agent.hooks.sleep") as sleep:
            await main.run_agent_loop("说明 @config.py", self.state)
            self.external_edit(9000)
            await main.run_agent_loop("配置变了吗", self.state)
            sleep.assert_awaited_once_with(1)
            self.assertEqual(self.state.last_api_calls[0].attempts, 2)
            with main.console.capture() as detail:
                await main.handle_command("/api-detail", self.state)
            self.assertIn("◇ system", detail.get())
            await main.run_agent_loop("继续", self.state)
            self.external_edit(9100)
            await main.run_agent_loop("再检查一次", self.state)

        # 重试和下一轮都能看到历史里的提醒，同一版本没有新增第二条。
        self.assertEqual([len(items) for items in requests], [0, 1, 1, 1, 2])
        self.assertEqual(requests[1], requests[2])
        notice = requests[1][0]
        self.assertTrue(notice.startswith("<system-reminder>"))
        self.assertTrue(notice.endswith("</system-reminder>"))
        self.assertIn("config.py", notice)
        self.assertIn("read_file", notice)
        self.assertNotIn("PORT = 9000", notice)
        sid = self.state.session_id
        saved = session.load_history(sid)
        self.assertEqual(reminders(saved), requests[-1])
        tagged = [msg for msg in saved if (msg.metadata or {}).get("is_meta")]
        self.assertEqual([msg.parts[0].content for msg in tagged], requests[-1])
        prompts = [
            part.content for msg in saved if not (msg.metadata or {}).get("is_meta")
            for part in msg.parts if part.part_kind == "user-prompt"
        ]
        self.assertEqual(prompts, ["说明 @config.py", "配置变了吗", "继续", "再检查一次"])
        self.assertEqual(saved, self.state.history)

        with patch("ui.commands.questionary.select") as select, main.console.capture() as replay:
            select.return_value.ask_async = AsyncMock(return_value=sid)
            await main.handle_command("/resume", self.state)
        self.assertIn("配置变了吗", replay.get())
        self.assertNotIn("<system-reminder>", replay.get())
        self.assertEqual(self.state.history, saved)
        self.assertIsNone(self.state.read_file_state.get("config.py"))
