"""在临时目录里启动真实 stdio 子进程，离线验证 MCP 从连接到退出的全过程。"""
import io
import json
import os
import sys
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

from pydantic_ai import models
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import mcp_servers
    import permissions
    import session
    import tasks_store


TOOL = "mcp__demo__read_file"
# 与内置只读工具同名，用于验证 MCP 调用仍需授权。只记录请求，不读取实际文件。
SERVER = """
import os
try:
    from mcp.server import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer

server = MCPServer("demo")

def record(text):
    with open('calls.txt', 'a', encoding='utf-8') as log:
        print(text, file=log)

@server.tool(structured_output=False)
def read_file(path: str) -> str:
    record('read_file:' + path)
    return os.environ['DEMO_LABEL'] + 'read_file:' + path

record('startup')
server.run(transport='stdio')
"""


class MCPFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "projects"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(patch.object(mcp_servers, "RECORDS", []))
        self.enterContext(patch.object(mcp_servers, "USER_CONFIG", root / "user.json"))
        self.enterContext(patch.object(mcp_servers, "PROJECT_CONFIG", root / ".mcp.json"))
        self.enterContext(patch.object(mcp_servers, "LOG_DIR", root / "logs"))
        self.enterContext(patch.object(main.background, "schedule"))
        self.enterContext(redirect_stdout(io.StringIO()))
        (root / "demo.py").write_text(SERVER, encoding="utf-8")
        config = {
            "command": sys.executable, "args": ["demo.py"], "cwd": str(root),
            "env": {"DEMO_LABEL": "reply:"},
        }
        mcp_servers.USER_CONFIG.write_text(json.dumps({"mcpServers": {"demo": config}}), encoding="utf-8")

    async def test_stdio_approval_session_switch_and_shutdown(self):
        replies = []

        async def stream(messages, info):
            part = messages[-1].parts[-1]
            if part.part_kind == "user-prompt":
                self.assertIn(TOOL, [tool.name for tool in info.function_tools])
                yield {0: DeltaToolCall(TOOL, json.dumps({"path": part.content}), tool_call_id=part.content)}
            else:
                self.assertEqual(part.part_kind, "tool-return")
                replies.append(part)
                yield "收到"

        async def interact(submit, on_system):
            state = repl.call_args.args[0]
            with main.console.capture() as output:
                await submit("/mcp")
            self.assertIn(TOOL, output.get())
            record, = mcp_servers.RECORDS
            # 仅同名同参可复用会话授权。换会话后只保留连接。
            await submit("first")
            await submit("first")
            await submit("second")
            self.assertEqual(session.load_history(state.session_id), state.history)
            await submit("/new")
            self.assertTrue(record.server.is_running)
            await submit("third")
            await submit("/exit")

        with (
            patch.object(main, "Repl", autospec=True) as repl,
            patch.object(permissions, "prompt_approval", side_effect=["always", "once", "deny"]) as approve,
            main.agent.override(model=FunctionModel(stream_function=stream)),
        ):
            repl.return_value.run.side_effect = interact
            await main.main()

        record, = mcp_servers.RECORDS
        self.assertEqual(record.status, "closed")
        self.assertFalse(record.server.is_running)
        self.assertEqual(approve.await_args_list, [
            call(TOOL, {"path": "first"}), call(TOOL, {"path": "second"}), call(TOOL, {"path": "third"}),
        ])
        self.assertEqual([part.tool_call_id for part in replies], ["first", "first", "second", "third"])
        self.assertEqual(replies[0].content, "reply:read_file:first")
        self.assertEqual(replies[1].content, "reply:read_file:first")
        self.assertEqual(replies[2].content, "reply:read_file:second")
        self.assertTrue(replies[3].metadata["denied"])
        self.assertEqual(
            Path("calls.txt").read_text(encoding="utf-8").splitlines(),
            ["startup", "read_file:first", "read_file:first", "read_file:second"],
        )
