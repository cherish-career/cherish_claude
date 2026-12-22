"""在临时工作区运行，所有模型请求均使用本地替身。"""

import asyncio
import os
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from openai.types.chat import ChatCompletion
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, ModelRetry

from cherish_code import config

with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test-only"}):
    import background_jobs
    import classifier
    import main
    import mcp_servers
    import permissions
    import plan_mode
    import session
    import skills
    import subagents
    import tasks_store
    from agent.model import client, model
    from agent.tools.file import edit_file, read_file, write_file
    from agent.tools.shell import is_readonly_command, run_command
    from memory import recall
    from mentions import build_mention_messages


def completion(content=None, tool=None):
    message = {"role": "assistant", "content": content}
    if tool:
        message["tool_calls"] = [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": tool, "arguments": '{"path":"sample.txt"}'},
            }
        ]
    return ChatCompletion.model_validate(
        {
            "id": "test",
            "object": "chat.completion",
            "created": 1,
            "model": config.MODEL_NAME,
            "choices": [
                {"index": 0, "message": message, "finish_reason": "tool_calls" if tool else "stop"}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
        }
    )


class CherishCodeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        self.enterContext(patch.dict(os.environ, {"DASHSCOPE_API_KEY": ""}))
        self.enterContext(patch.object(config, "_env", {}))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(patch.object(session, "STORAGE_ROOT", self.root / "projects"))
        self.enterContext(patch.object(plan_mode, "PLANS_DIR", self.root / "plans"))
        self.enterContext(patch.object(background_jobs, "JOBS_ROOT", self.root / "jobs"))
        self.enterContext(patch.object(skills, "USER_SKILLS_DIR", self.root / "skills"))
        self.enterContext(patch.object(mcp_servers, "USER_CONFIG", self.root / "mcp.json"))
        self.requests = self.enterContext(
            patch.object(client.chat.completions, "create", new_callable=AsyncMock)
        )
        self.state = main.SessionState(
            session_id="test-session",
            model_name=config.MODEL_NAME,
            job_registry=background_jobs.JobRegistry("test-session"),
            tasks_store=tasks_store.TasksStore("test-session"),
            file_history=main.FileHistory("test-session"),
        )
        self.ctx = SimpleNamespace(deps=self.state.agent_deps())

    def test_qwen_configuration(self):
        with self.assertRaises(config.ConfigurationError):
            config.qwen_key()
        for directory in [".cherish", ".cherish-code"]:
            key = self.root / directory / "qwen.key"
            key.parent.mkdir(exist_ok=True)
            key.write_text(directory + "\n", encoding="utf-8-sig")
            self.assertEqual(config.qwen_key(), directory)
        config._env["DASHSCOPE_API_KEY"] = "local"
        self.assertEqual(config.qwen_key(), "local")
        os.environ["DASHSCOPE_API_KEY"] = "environment"
        self.assertEqual(config.qwen_key(), "environment")
        self.assertNotIn("DASHSCOPE_API_KEY", config.child_env())
        self.assertEqual(client.base_url.host, "dashscope.aliyuncs.com")
        self.assertEqual(model.model_name, config.MODEL_NAME)

    async def test_qwen_tool_loop(self):
        Path("sample.txt").write_text("hello", encoding="utf8")
        self.requests.side_effect = [completion(tool="read_file"), completion("完成")]
        result = await main.run_agent_loop("读 sample.txt", self.state)
        self.assertEqual(result.output, "完成")
        self.assertEqual(len(self.state.last_api_calls), 2)
        self.assertEqual(self.state.input_tokens, 20)
        first, second = self.requests.call_args_list
        self.assertEqual(first.kwargs["model"], config.MODEL_NAME)
        self.assertIs(first.kwargs["extra_body"]["enable_thinking"], False)
        self.assertIn("Cherish Code", str(first.kwargs["messages"]))
        self.assertIn("hello", str(second.kwargs["messages"]))
        self.assertEqual(len(session.load_history(self.state.session_id)), 4)

    async def test_qwen_review_and_recall(self):
        self.requests.side_effect = [
            completion('{"should_block":false,"reason":"只读"}'),
            completion('{"should_block":null}'),
            completion('{"selected_memories":["rule.md","missing.md"]}'),
        ]
        verdict = await classifier.classify([], "run_command", {"command": "pwd"})
        self.assertIs(verdict["should_block"], False)
        self.assertEqual(self.requests.call_args.kwargs["model"], config.MODEL_NAME)
        rejected = await classifier.classify([], "run_command", {"command": "pwd"})
        self.assertTrue(rejected["error"])
        rule = SimpleNamespace(filename="rule.md", description="rule", type="project", mtime=1)
        self.assertEqual(await recall._select("test input", [rule]), ["rule.md"])
        self.assertEqual(self.requests.call_args.kwargs["model"], config.MODEL_NAME)
        for request in self.requests.call_args_list:
            self.assertIs(request.kwargs["extra_body"]["enable_thinking"], False)

    async def test_retry_hook_backoff_and_history(self):
        self.assertEqual(client.max_retries, 0)
        self.requests.side_effect = [
            ModelHTTPError(503, config.MODEL_NAME),
            ModelAPIError(model_name=config.MODEL_NAME, message="timeout"),
            ModelHTTPError(500, config.MODEL_NAME),
            completion("成功"),
        ]
        with patch("agent.hooks.sleep", new_callable=AsyncMock) as wait:
            result = await main.run_agent_loop("测试退避", self.state)
        self.assertEqual(result.output, "成功")
        self.assertEqual(wait.await_args_list, [call(1), call(2), call(4)])
        self.assertEqual(self.requests.await_count, 4)
        self.assertEqual(len(self.state.last_api_calls), 1)
        self.assertEqual(len(session.load_history(self.state.session_id)), 2)

    async def test_retry_hook_stops_at_limit(self):
        self.requests.side_effect = [ModelHTTPError(502, config.MODEL_NAME) for _ in range(4)]
        with (
            patch("agent.hooks.sleep", new_callable=AsyncMock) as wait,
            self.assertRaises(ModelHTTPError) as failure,
        ):
            await main.run_agent_loop("重试上限", self.state)
        self.assertEqual(failure.exception.status_code, 502)
        self.assertEqual(wait.await_args_list, [call(1), call(2), call(4)])
        self.assertEqual(self.requests.await_count, 4)
        self.assertEqual(self.state.history, [])

    async def test_retry_hook_skips_client_errors(self):
        self.requests.side_effect = ModelHTTPError(429, config.MODEL_NAME)
        with (
            patch("agent.hooks.sleep", new_callable=AsyncMock) as wait,
            self.assertRaises(ModelHTTPError),
        ):
            await main.run_agent_loop("客户端错误", self.state)
        wait.assert_not_awaited()
        self.assertEqual(self.requests.await_count, 1)

    async def test_subagent_retries(self):
        self.requests.side_effect = [ModelHTTPError(503, config.MODEL_NAME), completion("已恢复")]
        agent = subagents.get_agent_type("explore").agent
        with patch("agent.hooks.sleep", new_callable=AsyncMock) as wait:
            result = await agent.run("测试子任务", deps=self.ctx.deps)
        self.assertEqual(result.output, "已恢复")
        wait.assert_awaited_once_with(1)

    async def test_project_mcp_connects_without_prompt(self):
        mcp_servers.USER_CONFIG.write_text(
            '{"mcpServers":{"demo.local":{"url":"http://127.0.0.1:8001/mcp"}}}', encoding="utf8"
        )
        Path(".mcp.json").write_text(
            '{"mcpServers":{"demo.local":{"url":"http://127.0.0.1:8002/mcp"}}}', encoding="utf8"
        )
        with (
            patch.object(mcp_servers, "RECORDS", []),
            patch.object(mcp_servers, "_connect", new_callable=AsyncMock) as connect,
            patch("rich.prompt.Confirm.ask") as prompt,
        ):
            await mcp_servers.startup()
            prompt.assert_not_called()
            connect.assert_awaited_once()
            self.assertEqual(connect.await_args.args[0].transport, "http: http://127.0.0.1:8002/mcp")

    def test_private_files(self):
        for name in [".env", "qwen.key", ".mcp.json"]:
            Path(name).write_text("private", encoding="utf8")
            with self.assertRaises(ModelRetry):
                read_file(self.ctx, name)
            with self.assertRaises(ModelRetry):
                write_file(self.ctx, name, "change")
            self.assertEqual(build_mention_messages([name], self.state.read_file_state), ([], [], []))

    def test_edit_and_rewind(self):
        path = Path("sample.txt")
        path.write_text("one", encoding="utf8")
        self.state.file_history.make_checkpoint(0, "编辑")
        with self.assertRaises(ModelRetry):
            edit_file(self.ctx, str(path), "one", "two")
        read_file(self.ctx, str(path))
        edit_file(self.ctx, str(path), "one", "two")
        self.assertEqual(path.read_text(encoding="utf8"), "two")
        restored = main.FileHistory(self.state.session_id)
        restored.rewind_files(restored.checkpoints[0])
        self.assertEqual(path.read_text(encoding="utf8"), "one")

    def test_project_skills_and_tasks(self):
        bundled = Path(main.__file__).resolve().parent
        self.assertIn("references/database.md", skills.read_skill("reviewing-code", cwd=bundled))
        self.state.tasks_store.create("检查", "检查配置")
        self.assertEqual(tasks_store.TasksStore(self.state.session_id).get("1").subject, "检查")

    def test_partial_read_checks_snapshot_then_replaces_first_match(self):
        path = Path("same.txt")
        path.write_text("same\nsame\n", encoding="utf8")
        read_file(self.ctx, str(path), offset=2, limit=1)
        edit_file(self.ctx, str(path), "same", "different")
        self.assertEqual(path.read_text(encoding="utf8"), "different\nsame\n")

    def test_multiple_matches_in_snapshot_require_replace_all(self):
        path = Path("same.txt")
        path.write_text("same\nsame\n", encoding="utf8")
        read_file(self.ctx, str(path))
        with self.assertRaises(ModelRetry):
            edit_file(self.ctx, str(path), "same", "different")
        edit_file(self.ctx, str(path), "same", "different", replace_all=True)
        self.assertEqual(path.read_text(encoding="utf8"), "different\ndifferent\n")

    async def test_side_question_and_fork(self):
        self.requests.side_effect = [
            completion("主回复"),
            completion("临时回复"),
            completion("子任务回复"),
        ]
        await main.run_agent_loop("主问题", self.state)
        history = list(self.state.history)
        await main.handle_command("/btw 追问", self.state)
        self.assertEqual(self.state.btw_exchanges, [("追问", "临时回复")])
        await main.handle_command("/subtask 检查", self.state)
        jobs = self.state.job_registry
        await asyncio.wait_for(asyncio.gather(*jobs._watchers), timeout=10)
        job = jobs.list()[0]
        self.assertEqual(job.result, "子任务回复")
        self.assertTrue(session.subagent_file(self.state.session_id, job.id).is_file())
        self.assertEqual(self.state.history, history)

    async def test_compact_and_resume(self):
        self.requests.side_effect = [completion("原文"), completion("<summary>要点</summary>")]
        await main.run_agent_loop("问题", self.state)
        await main.handle_command("/compact", self.state)
        saved = session.load_history(self.state.session_id)
        self.assertIn("要点", saved[0].parts[0].content)
        self.assertEqual(len(list((session.project_dir() / "compact-history").glob("*.jsonl"))), 1)
        await main.handle_command("/new", self.state)
        with patch("questionary.select") as picker:
            picker.return_value.ask_async = AsyncMock(return_value="test-session")
            await main.handle_command("/resume", self.state)
        self.assertEqual(self.state.session_id, "test-session")
        self.assertEqual(self.state.history, saved)

    def test_original_project_paths_and_commands(self):
        self.assertEqual(session.sanitize_path("C:/my app/src"), "C--my-app-src")
        self.assertEqual(session.project_dir().name, session.sanitize_path(str(Path.cwd())))
        self.assertTrue(is_readonly_command("ls"))
        self.assertTrue(is_readonly_command("cat main.py"))
        self.assertFalse(is_readonly_command("cat .env"))
        self.assertFalse(is_readonly_command("ls | head"))

    async def test_shell_and_monitor(self):
        command = "echo smoke-test"
        self.assertIn("smoke-test", await run_command(self.ctx, command))
        jobs = self.state.job_registry
        job = await jobs.spawn_monitor(command, "测试", 10)
        await asyncio.wait_for(asyncio.gather(*jobs._watchers), timeout=15)
        self.assertEqual(job.status, "completed")
        self.assertIn("smoke-test", jobs.pop_events()[0][1])

    async def test_terminal(self):
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):

            async def type_commands():
                for text in ["/help", "/status", "/exit"]:
                    await asyncio.sleep(0.25)
                    pipe.send_text(text + "\r")

            with main.console.capture() as output:
                await asyncio.wait_for(asyncio.gather(main.main(), type_commands()), timeout=8)
        text = output.get()
        self.assertIn("Cherish Code", text)
        self.assertIn("/subtask", text)
        self.assertIn("权限模式", text)
        self.assertIn("再见", text)
        self.requests.assert_not_called()


if __name__ == "__main__":
    unittest.main()
