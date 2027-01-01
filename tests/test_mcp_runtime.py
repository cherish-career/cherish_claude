"""离线验证按需发现、单次调用限制和失效连接的安全重建。"""
import asyncio
import json
import os
import unittest
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic_ai import mcp
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import BinaryContent

import mcp_servers as registry


class McpRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(registry, "RECORDS", []))
        self.enterContext(patch.object(registry, "_stack", AsyncExitStack()))
        self.enterContext(patch.object(registry, "USER_CONFIG", root / "user.json"))
        self.enterContext(patch.object(registry, "PROJECT_CONFIG", root / ".mcp.json"))
        self.enterContext(patch.object(registry, "LOG_DIR", root / "logs"))
        self.enterContext(patch.dict(os.environ, CODING_AGENT_MCP_LAZY="1"))
        self.factory = self.enterContext(patch.object(mcp, "MCPToolset", side_effect=self.client))
        self.addAsyncCleanup(registry.shutdown)
        self.configure({"demo": {"url": "https://demo.invalid"}})

    def configure(self, entries):
        registry.PROJECT_CONFIG.write_text(json.dumps({"mcpServers": entries}), encoding="utf-8")

    @staticmethod
    def client(transport, id, process_tool_call, **kwargs):
        client = MagicMock(id=id, invoke=process_tool_call)
        client.list_tools = AsyncMock(return_value=[SimpleNamespace(name="query")])
        return client

    async def test_lazy_selection_parallel_requests_and_explicit_menu(self):
        self.configure({
            "demo": {"url": "https://demo.invalid"}, "local": {"command": "python"},
            "catalog": {"url": "https://catalog.invalid"},
        })
        await registry.startup(confirm_stdio=lambda name, cmd: False, lazy=True)
        self.assertIn("demo", registry.service_hint())
        self.assertNotIn("local", registry.service_hint())
        await registry.prepare("先查看 config.py")
        self.factory.assert_not_called()
        self.assertFalse(registry.active_toolsets())
        await asyncio.gather(registry.prepare("用 DEMO 查询"), registry.prepare("用demo查询"))
        self.assertEqual(self.factory.call_count, 1)
        self.assertEqual(len(registry.active_toolsets()), 1)
        await registry.prepare("继续")
        self.assertEqual(len(registry.active_toolsets()), 1)
        await registry.prepare("新话题")
        self.assertFalse(registry.active_toolsets())
        await registry.prepare("/mcp")
        self.assertEqual(self.factory.call_count, 2)
        for _ in range(3):
            await registry.prepare("新话题")
        self.assertEqual(len(registry.active_toolsets()), 2)
        self.assertEqual(registry.RECORDS[1].status, "skipped")

    async def test_reconnect_replaces_dead_client_without_replaying_operation(self):
        await registry.startup()
        record, = registry.RECORDS
        first = record.server
        command = AsyncMock(side_effect=ConnectionError("private detail"))
        with self.assertRaisesRegex(ToolFailed, "不要重复执行"):
            await first.invoke(None, command, "submit", {})
        self.assertEqual(record.status, "failed")
        self.assertNotIn("private detail", record.error)
        self.assertFalse(registry.active_toolsets())
        await registry.prepare("demo")
        self.assertEqual(self.factory.call_count, 1)
        record.retry_after = 0
        await registry.prepare("demo")
        self.assertIsNot(record.server, first)
        self.assertEqual(record.status, "connected")
        first.__aexit__.assert_awaited_once()
        with self.assertRaisesRegex(ToolFailed, "已更换"):
            await first.invoke(None, command, "submit", {})
        command.assert_awaited_once()

    async def test_timeout_does_not_turn_into_an_invisible_second_call(self):
        await registry.startup()
        record, = registry.RECORDS

        async def wait(*args):
            await asyncio.Event().wait()

        stuck = AsyncMock(side_effect=wait)
        with patch.dict(os.environ, CODING_AGENT_MCP_TOOL_TIMEOUT="1"):
            with self.assertRaisesRegex(ToolFailed, "超时"):
                await asyncio.wait_for(record.server.invoke(None, stuck, "fetch", {}), 3)
        self.assertEqual(record.status, "failed")
        stuck.assert_awaited_once()

    async def test_result_budgets_and_business_errors(self):
        await registry.startup()
        record, = registry.RECORDS
        error = AsyncMock(side_effect=ToolFailed("internal details"))
        with self.assertRaises(ToolFailed) as caught:
            await record.server.invoke(None, error, "query", {})
        self.assertNotIn("internal details", str(caught.exception))
        self.assertEqual(record.status, "connected")
        with patch.dict(os.environ, CODING_AGENT_MCP_RESULT_CHARS="100"):
            invoke = record.server.invoke
            result = await invoke(None, AsyncMock(return_value={"token": "private"}), "query", {})
            self.assertEqual(result, {"token": "[REDACTED]"})
            for large in ("文" * 500, {"result": ["text" * 100]}):
                value = await invoke(None, AsyncMock(return_value=large), "query", {})
                self.assertLessEqual(len(value), 100)
                self.assertIn("截断", value)
            binary = BinaryContent(data=b"x" * 1024, media_type="image/png")
            self.assertIn("省略", await invoke(None, AsyncMock(return_value=binary), "query", {}))
            self.assertIn("截断", await invoke(None, AsyncMock(return_value=[binary]), "query", {}))
