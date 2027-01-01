"""在临时项目中加载子 Agent，离线核对工具、主模型指令与 /agents。"""
import io
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic_ai import models
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import session
    import subagents
    import tasks_store
    from agent import AgentDeps, ReadFileState


class SubagentTypeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", self.root / "projects"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=self.root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.dict(subagents._TYPES))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.directory = self.root / ".my-claude-code" / "agents"
        self.directory.mkdir(parents=True)
        self.state = main.SessionState()

    def write_type(self, name, fields="", *, filename="agent.md", body="请检查代码。"):
        path = self.directory / filename
        path.write_text(
            f"---\nname: {name}\ndescription: [检查] 范围: 源码\n{fields}\n---\n{body}\n",
            encoding="utf-8-sig",
        )
        return path

    async def test_builtins_expose_only_their_declared_tools_to_the_model(self):
        self.assertEqual(subagents.load_agent_types(), [])
        expected = {
            "explore": {"read_file", "glob", "grep", "run_command"},
            "plan": {"read_file", "glob", "grep", "run_command"},
            "general": {"read_file", "glob", "grep", "run_command", "edit_file", "write_file"},
        }
        self.assertEqual({item.name for item in subagents.list_agent_types()}, set(expected))
        self.assertIsNone(subagents.get_agent_type("unknown"))

        async def inspect_tools(messages, info):
            seen.append({tool.name for tool in info.function_tools})
            return ModelResponse(parts=[TextPart("已检查")])

        for name, tool_names in expected.items():
            with self.subTest(name=name):
                seen = []
                item = subagents.get_agent_type(name)
                self.assertEqual(item.source, "built-in")
                self.assertIsNone(item.max_turns)
                deps = AgentDeps(read_file_state=ReadFileState(), tasks_store=None)
                with item.agent.override(model=FunctionModel(function=inspect_tools)):
                    await item.agent.run("检查入口", deps=deps)
                self.assertEqual(seen, [tool_names])

    async def test_bom_custom_agent_and_local_listing(self):
        path = self.write_type(
            "reviewer", "tools: read_file， run_command, read_file\nmaxTurns: 7",
            body="只做代码审阅。\n---\n输出文件名。",
        )
        (self.directory / "README.md").write_text("如何配置", encoding="utf-8")
        item, = subagents.load_agent_types()
        self.assertIs(subagents.get_agent_type("reviewer"), item)
        self.assertEqual(Path(item.source), path)
        self.assertEqual(item.tool_names, ["read_file", "run_command"])
        self.assertEqual(item.max_turns, 7)
        self.assertEqual(item.instructions, "只做代码审阅。\n---\n输出文件名。")
        with main.console.capture() as captured:
            self.assertEqual(await main.handle_command("/agents", self.state), "continue")
        listing = captured.get().replace("\n", "")
        for value in ("general", "explore", "plan", item.name, path.name, item.description):
            self.assertIn(value, listing)
        self.assertRegex(listing, r"7\s*次")
        self.assertNotIn("只做代码审阅", listing)
        self.assertFalse(self.state.history)
        self.assertFalse(self.state.job_registry.list())

    def test_default_tools_and_unlimited_turns(self):
        self.write_type("default-tools")
        self.write_type("blank-tools", "tools:  ", filename="another.md")
        items = subagents.load_agent_types()
        self.assertEqual(len(items), 2)
        general = subagents.get_agent_type("general")
        for item in items:
            self.assertCountEqual(item.tool_names, general.tool_names)
            self.assertIsNone(item.max_turns)

    def test_long_header_cannot_drop_the_tool_allowlist(self):
        self.write_type("audit", "# 说明\n" * 40 + "tools: read_file\nmaxTurns: 2")
        item, = subagents.load_agent_types()
        self.assertEqual(item.tool_names, ["read_file"])
        self.assertEqual(item.max_turns, 2)

    def test_name_collision_rejects_entire_batch(self):
        self.write_type("ok", filename="01-ok.md")
        for name in ("explore", "plan", "general", "ok"):
            with self.subTest(name=name):
                self.write_type(name, filename="02-other.md")
                with self.assertRaises(RuntimeError):
                    subagents.load_agent_types()
                names = {item.name for item in subagents.list_agent_types()}
                self.assertEqual(names, {"explore", "plan", "general"})
                self.assertIsNone(subagents.get_agent_type("ok"))

    def test_invalid_definition_does_not_register_custom_tools(self):
        definition = self.directory / "bad.md"
        base = "name: test\ndescription: 检查文件"
        for fields in (
            "description: 缺少名称", "name: test", f"{base}\ntools: read_file, unknown",
            f"{base}\ntools: run_agent", f"{base}\nmaxTurns: 0", f"{base}\nmaxTurns: -1",
            f"{base}\nmaxTurns: 1.5",
        ):
            with self.subTest(fields=fields):
                definition.write_text(f"---\n{fields}\n---\n检查代码。", encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    subagents.load_agent_types()
                self.assertIsNone(subagents.get_agent_type("test"))
        for suffix in ("\n---\n  ", "\n缺少结束分隔行"):
            with self.subTest(suffix=suffix):
                definition.write_text(f"---\n{base}{suffix}", encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    subagents.load_agent_types()

    async def test_main_model_sees_current_listing_only_after_reload(self):
        seen = []

        async def stream(messages, info):
            seen.append(info.instructions)
            self.assertIn("run_agent", {tool.name for tool in info.function_tools})
            yield "收到"

        path = self.write_type("reviewer", "tools: read_file", body="仅子 Agent 可见的正文")
        with main.agent.override(model=FunctionModel(stream_function=stream)):
            subagents.load_agent_types()
            await main.run_agent_loop("检查入口", self.state)
            path.unlink()
            self.assertIsNotNone(subagents.get_agent_type("reviewer"))
            self.assertEqual(subagents.load_agent_types(), [])
            await main.run_agent_loop("重新检查", self.state)
        first, second = seen
        self.assertIn("reviewer", first)
        self.assertIn("[检查] 范围: 源码", first)
        self.assertNotIn("仅子 Agent 可见的正文", first)
        self.assertNotIn("reviewer", second)
        self.assertIsNone(subagents.get_agent_type("reviewer"))
        for instructions in seen:
            self.assertIn("explore", instructions)
            self.assertIn("plan", instructions)
            self.assertIn("general", instructions)
