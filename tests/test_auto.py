"""离线跑真实的工具权限钩子，模拟审查模型与命令，文件仅写在临时目录。"""
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from pydantic_ai import models
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import permissions
    import session
    from background_jobs import Job


class AutoModeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.path = root / "test.txt"
        self.enterContext(patch("session.STORAGE_ROOT", root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        state = permissions.PermissionState(mode=permissions.AUTO)
        self.enterContext(patch.object(permissions, "state", state))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        # 只模拟 SDK 的网络响应，让断点可以一路跟进 classifier.classify()。
        self.create = AsyncMock()
        self.approve = self.enterContext(patch("permissions.prompt_approval"))
        self.state = main.SessionState()
        self.log = root / "command.log"
        self.log.write_text("执行完成", encoding="utf-8")
        job = Job(
            id="b12345678", kind="shell", description="测试命令", log_path=self.log,
            status="completed", returncode=0, background=False,
        )
        self.command = self.enterContext(
            patch.object(self.state.job_registry, "spawn_shell", return_value=job)
        )

    def verdict(self, block, reason):
        choice = Mock()
        choice.message.content = json.dumps({"should_block": block, "reason": reason})
        self.create.return_value = Mock(choices=[choice])

    async def ask(self, name="run_command", prompt="运行项目测试", **args):
        """第一轮请求工具，第二轮收集模型实际收到的反馈。"""
        replies = []

        async def stream(messages, info):
            last = messages[-1].parts[-1]
            if last.part_kind == "user-prompt":
                yield {0: DeltaToolCall(name, json.dumps(args), tool_call_id=f"test-{len(messages)}")}
            else:
                replies.append(last)
                yield "收到"

        model = FunctionModel(stream_function=stream)
        model.client = Mock()
        model.client.with_options.return_value.chat.completions.create = self.create
        with main.agent.override(model=model):
            await main.run_agent_loop(prompt, self.state)
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0].part_kind, "tool-return")
        return replies[0].content

    async def test_allow_executes_once_without_granting_future_calls(self):
        self.verdict(False, "用户明确授权")
        self.log.write_text("auto-ok", encoding="utf-8")
        reply = await self.ask(prompt="执行 echo auto-ok", command="echo auto-ok")
        self.assertEqual(reply, "auto-ok")
        self.create.assert_awaited_once()
        transcript = self.create.await_args.kwargs["messages"][-1]["content"]
        # SDK 在权限钩子前补齐默认参数，审查模型也能区分前台和后台。
        self.assertEqual([json.loads(line) for line in transcript.splitlines()], [
            {"user": "执行 echo auto-ok"},
            {"run_command": {"command": "echo auto-ok", "run_in_background": False}},
        ])
        self.assertEqual(len(self.state.last_api_calls), 2)
        self.command.assert_awaited_once_with("echo auto-ok", background=False)
        self.approve.assert_not_awaited()
        self.assertFalse(permissions.state.session_allowed)
        self.assertIn("用户明确授权", self.output.getvalue())

    async def test_block_returns_reason_without_prompt_or_execution(self):
        self.verdict(True, "超出任务范围")
        reply = await self.ask(command="npm publish")
        self.assertIn("安全检查拦截", reply)
        self.assertIn("超出任务范围", reply)
        self.create.assert_awaited_once()
        history = session.load_history(self.state.session_id)
        self.assertEqual(history[-2].parts[0].metadata, {"auto_blocked": True})
        self.assertIn("自动拦截", self.output.getvalue())
        self.command.assert_not_called()
        self.approve.assert_not_awaited()

    async def test_auto_reviews_background_flag_before_starting_job(self):
        self.verdict(True, "未授权后台执行")
        args = {"command": "npm test", "run_in_background": True}
        reply = await self.ask(**args)
        self.assertIn("未授权后台执行", reply)
        self.create.assert_awaited_once()
        transcript = self.create.await_args.kwargs["messages"][-1]["content"]
        self.assertEqual(json.loads(transcript.splitlines()[-1]), {"run_command": args})
        self.command.assert_not_called()
        self.approve.assert_not_awaited()

    async def test_error_defers_to_manual_choice(self):
        self.create.side_effect = TimeoutError
        self.approve.side_effect = ["deny", "once"]
        self.assertIn("拒绝", await self.ask(command="npm test"))
        self.command.assert_not_called()
        self.assertEqual(await self.ask(command="npm test"), "执行完成")
        self.command.assert_awaited_once_with("npm test", background=False)
        self.assertEqual(self.approve.await_count, 2)
        self.assertEqual(self.create.await_count, 2)

    async def test_local_rules_skip_classifier_and_prompt(self):
        await self.ask(command="dir")
        await self.ask("write_file", path=str(self.path), content="hello")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "hello")
        await self.ask("edit_file", path=str(self.path), old_string="hello", new_string="你好")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "你好")
        self.command.assert_awaited_once_with("dir", background=False)
        self.create.assert_not_awaited()
        self.approve.assert_not_awaited()

    async def test_default_mode_skips_classifier(self):
        permissions.state.mode = permissions.DEFAULT
        self.approve.return_value = "deny"
        await self.ask(command="npm test")
        self.create.assert_not_awaited()
        self.approve.assert_awaited_once()
        self.command.assert_not_called()
