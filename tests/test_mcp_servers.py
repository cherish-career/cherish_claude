"""用临时配置和模拟的 MCP 连接验证错误隔离。此文件不访问外网。"""
import asyncio
import json
import os
import unittest
from contextlib import AsyncExitStack, chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic_ai import mcp

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import mcp_servers as registry
    from agent.hooks import _handle_tool_error


class MCPServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(registry, "USER_CONFIG", root / "user.json"))
        self.enterContext(patch.object(registry, "PROJECT_CONFIG", root / ".mcp.json"))
        self.enterContext(patch.object(registry, "LOG_DIR", root / "logs"))
        self.enterContext(patch.object(registry, "RECORDS", []))
        self.enterContext(patch.object(registry, "_stack", AsyncExitStack()))
        self.clients = {}
        self.factory = self.enterContext(patch.object(mcp, "MCPToolset", side_effect=self.make_client))
        self.addAsyncCleanup(registry.shutdown)

    def make_client(self, transport, *, id, **kwargs):
        client = MagicMock(id=id)
        client.list_tools = AsyncMock(return_value=[SimpleNamespace(name="find")])
        self.clients[id] = client
        return client

    def config(self, path, entries):
        path.write_text(json.dumps({"mcpServers": entries}), encoding="utf-8-sig")

    async def menu(self):
        with main.console.capture() as output:
            self.assertEqual(await main.handle_command("/mcp", None), "continue")
        return output.get()

    async def test_unconfigured_and_invalid_files(self):
        self.assertEqual(await registry.startup(), "")
        self.assertIn("未配置", await self.menu())
        registry.USER_CONFIG.write_text("{broken", encoding="utf-8")
        self.config(registry.PROJECT_CONFIG, {
            "missing": {}, "../outside": {"command": "bad"},
            "invalid": {"url": "file:///a"}, "good": {"url": "https://good.invalid"},
        })
        await registry.startup()
        self.factory.assert_called_once()
        self.assertEqual(list(self.clients), ["good"])
        self.assertIn("连接失败", await self.menu())
        self.assertEqual(len(registry.active_toolsets()), 1)

    async def test_project_override_http_headers_prefix_and_redaction(self):
        self.config(registry.USER_CONFIG, {
            "shared": {"command": "old"}, "other": {"url": "https://other.invalid/mcp"},
        })
        url = "https://docs.invalid/private-path?token=secret-value"
        headers = {"Authorization": "Bearer secret-header"}
        self.config(registry.PROJECT_CONFIG, {"shared": {"url": url, "headers": headers}})
        summary = await registry.startup()
        self.assertEqual(self.factory.call_count, 2)
        args, kwargs = self.factory.call_args_list[0]
        self.assertEqual(args, (url,))
        self.assertEqual(kwargs["headers"], headers)
        self.assertFalse(kwargs["include_instructions"])
        self.assertTrue(callable(kwargs["process_tool_call"]))
        self.assertEqual(len(registry.active_toolsets()), 2)
        self.clients["shared"].prefixed.assert_called_once_with("mcp__shared_")
        menu = await self.menu()
        self.assertIn("mcp__shared__find", menu)
        self.assertIn("mcp__other__find", menu)
        for sensitive in ("private-path", "secret-value", "secret-header"):
            self.assertNotIn(sensitive, summary + menu)
        for client in self.clients.values():
            client.list_tools.assert_awaited_once()

    async def test_project_stdio_confirmation_precedes_process_start(self):
        self.config(registry.PROJECT_CONFIG, {
            "skip": {"command": "python", "args": ["secret-arg"]},
            "ok": {"command": "python", "env": {"TOKEN": "secret-env"}},
        })
        with patch.object(main.console, "input", side_effect=["", "yes"]), main.console.capture() as output:
            await registry.startup(confirm_stdio=main._confirm_project_stdio)
        self.assertEqual(list(self.clients), ["ok"])
        self.assertEqual(registry.RECORDS[0].status, "skipped")
        menu = await self.menu()
        self.assertIn("已跳过", menu)
        self.assertNotIn("secret-", output.get() + menu)
        transport = self.factory.call_args.args[0]
        self.assertEqual(transport.env["TOKEN"], "secret-env")
        self.assertEqual(transport.log_file, registry.LOG_DIR / "ok.log")
        self.assertFalse(transport.keep_alive)

    async def test_parallel_connections_and_discovery_failure_cleanup(self):
        self.config(registry.PROJECT_CONFIG, {
            "a": {"url": "https://a.invalid"}, "b": {"url": "https://b.invalid"},
        })
        started = asyncio.Event()

        async def discover():
            await started.wait()
            raise ExceptionGroup("secret-detail", [ConnectionError("secret-detail")])

        async def second():
            started.set()
            return [SimpleNamespace(name="find")]

        def build(transport, **kwargs):
            client = self.make_client(transport, **kwargs)
            client.list_tools.side_effect = discover if client.id == "a" else second
            return client

        self.factory.side_effect = build
        summary = await asyncio.wait_for(registry.startup(), 3)
        self.assertNotIn("secret-detail", summary + await self.menu())
        self.assertEqual(registry.RECORDS[0].error, "ConnectionError")
        self.clients["a"].__aexit__.assert_awaited_once()
        self.clients["b"].__aexit__.assert_not_awaited()
        self.assertEqual(len(registry.active_toolsets()), 1)
        await registry.shutdown()
        await registry.shutdown()
        for client in self.clients.values():
            client.__aexit__.assert_awaited_once()
        self.assertEqual(registry.active_toolsets(), [])

    async def test_tool_error_omits_connection_details(self):
        with main.console.capture() as output:
            result = await _handle_tool_error(
                None, call=SimpleNamespace(tool_name="mcp__demo__find"), tool_def=None,
                args={}, error=ConnectionError("secret-detail"),
            )
        self.assertIn("ConnectionError", result)
        self.assertNotIn("secret-detail", result + output.get())

    async def test_tool_discovery_timeout_releases_connection(self):
        self.config(registry.PROJECT_CONFIG, {"slow": {"url": "https://slow.invalid"}})
        slow = self.make_client(None, id="slow")
        slow.list_tools.side_effect = asyncio.Event().wait
        self.factory.side_effect = None
        self.factory.return_value = slow
        with patch.object(registry, "CONNECT_TIMEOUT", 0.05):
            await asyncio.wait_for(registry.startup(), 2)
        slow.__aexit__.assert_awaited_once()
        self.assertIn("连接超时", await self.menu())
        self.assertEqual(registry.active_toolsets(), [])

    async def test_shutdown_even_if_background_drain_fails(self):
        self.config(registry.PROJECT_CONFIG, {"demo": {"url": "https://demo.invalid"}})
        with (
            patch.dict(os.environ, CODING_AGENT_MCP_LAZY="0"),
            patch.object(main, "Repl", autospec=True),
            patch.object(main.store, "ensure_memory_dir"),
            patch.object(main, "SessionState") as state,
            patch.object(main.background, "drain", side_effect=RuntimeError),
            main.console.capture(),
            self.assertRaises(RuntimeError),
        ):
            state.return_value.job_registry.shutdown.return_value = 0
            state.return_value.job_registry.drain = AsyncMock()
            await main.main()
        self.clients["demo"].__aexit__.assert_awaited_once()
        self.assertEqual(registry.active_toolsets(), [])
