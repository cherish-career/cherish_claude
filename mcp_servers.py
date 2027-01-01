"""按进程管理 MCP 连接，所有会话共享已连接的工具集。"""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from pydantic_ai.mcp import MCPToolset

USER_CONFIG = Path.home() / ".my-claude-code" / "mcp.json"
PROJECT_CONFIG = Path(".mcp.json")
LOG_DIR = Path.home() / ".my-claude-code" / "mcp-logs"
CONNECT_TIMEOUT = 30


@dataclass
class ServerRecord:
    name: str
    server: MCPToolset | None = field(default=None, repr=False)
    transport: str = ""
    status: str = "pending"
    error: str = ""
    tool_names: list[str] = field(default_factory=list)


RECORDS: list[ServerRecord] = []
_stack = AsyncExitStack()


def _string_map(value) -> bool:
    return isinstance(value, dict) and all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    )


def _build_server(record: ServerRecord, entry: dict) -> MCPToolset:
    # 没有配置时不需要加载 MCP 客户端。
    from pydantic_ai.mcp import MCPToolset

    if ("command" in entry) == ("url" in entry):
        raise ValueError("command 和 url 必须二选一")
    if "command" in entry:
        from fastmcp.client.transports import StdioTransport

        command, args = entry["command"], entry.get("args", [])
        if not isinstance(command, str) or not command.strip() or not isinstance(args, list):
            raise ValueError("无效的启动命令")
        if not all(isinstance(arg, str) for arg in args) or not _string_map(entry.get("env", {})):
            raise ValueError("无效的 args 或 env")
        if "cwd" in entry and not isinstance(entry["cwd"], str):
            raise ValueError("无效的工作目录")
        record.transport = f"stdio  {Path(command).name!r}"
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log = LOG_DIR / f"{record.name}.log"
        if log.is_symlink() or (log.exists() and (not log.is_file() or log.stat().st_nlink != 1)):
            raise OSError("日志路径不可用")
        # 外层 AsyncExitStack 已经保持整个进程的连接，退出时让客户端真正关闭子进程。
        client = StdioTransport(
            command, args, env=entry.get("env"), cwd=entry.get("cwd"), log_file=log, keep_alive=False,
        )
    else:
        client = entry["url"]
        if not isinstance(client, str) or not _string_map(entry.get("headers", {})):
            raise ValueError("无效的 url 或 headers")
        url = urlsplit(client)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("仅支持 HTTP 和 HTTPS")
        # URL 的路径、用户信息、查询串和启动参数都可能包含凭据。
        record.transport = f"HTTP  {url.scheme}://{url.hostname}"
        if url.port is not None:
            record.transport += f":{url.port}"
    return MCPToolset(
        client, id=record.name, headers=entry.get("headers") if "url" in entry else None,
        include_instructions=True, init_timeout=CONNECT_TIMEOUT, tool_error_behavior="failed",
    )


def load_servers(*, confirm_stdio: Callable[[str, str], bool] | None = None) -> None:
    """先合并再构造客户端。项目级同名配置整项覆盖用户级，错误按文件和服务隔离。"""
    RECORDS.clear()
    merged = {}
    for path in (USER_CONFIG, PROJECT_CONFIG):
        try:
            config = json.loads(path.read_text(encoding="utf-8-sig"))
            entries = config["mcpServers"]
            if not isinstance(entries, dict):
                raise ValueError
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError):
            RECORDS.append(ServerRecord(path.name, status="failed", error="请检查文件权限和 mcpServers 配置"))
            continue
        for name, entry in entries.items():
            merged[name] = (entry, path)

    for name, (entry, path) in merged.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or "__" in name or not isinstance(entry, dict):
            RECORDS.append(ServerRecord(path.name, status="failed", error="服务名或服务配置无效"))
            continue
        record = ServerRecord(name)
        RECORDS.append(record)
        # 项目里的 command 会在模型第一次调用工具之前就执行。
        if path == PROJECT_CONFIG and confirm_stdio and isinstance(entry.get("command"), str):
            if not confirm_stdio(name, entry["command"]):
                record.status, record.error = "skipped", "未授权启动项目中的本地服务"
                continue
        try:
            record.server = _build_server(record, entry)
        except ImportError:
            record.status, record.error = "failed", "缺少 MCP 依赖，请按 requirements.txt 安装"
        except Exception as exc:
            record.status, record.error = "failed", f"请检查服务配置（{type(exc).__name__}）"


def tool_prefix(server: MCPToolset) -> str:
    # prefixed() 会再补一个下划线，最终得到 mcp__服务名__工具名。
    return f"mcp__{server.id}_"


async def _connect(record: ServerRecord) -> None:
    server = record.server
    if server is None:
        return
    try:
        async with AsyncExitStack() as pending, asyncio.timeout(CONNECT_TIMEOUT):
            await pending.enter_async_context(server)
            tools = await server.list_tools()
            record.tool_names = [f"{tool_prefix(server)}_{tool.name}" for tool in tools]
            # 只有发现工具成功才移交连接。半途失败由 pending 立即清理。
            _stack.push_async_callback(pending.pop_all().aclose)
            record.status = "connected"
    except Exception as exc:
        while isinstance(exc, ExceptionGroup):
            exc = exc.exceptions[0]
        record.status = "failed"
        # 异常正文可能含完整 URL、请求头或命令参数。
        record.error = "连接超时" if isinstance(exc, TimeoutError) else type(exc).__name__


async def startup(*, confirm_stdio: Callable[[str, str], bool] | None = None) -> str:
    """并发连接，单个服务失败不影响其他服务和内置工具。"""
    if any(record.status == "connected" for record in RECORDS):
        await shutdown()
    load_servers(confirm_stdio=confirm_stdio)
    await asyncio.gather(*(_connect(record) for record in RECORDS if record.status == "pending"))
    connected = [f"{r.name}（{len(r.tool_names)} 个工具）" for r in RECORDS if r.status == "connected"]
    unavailable = [r.name for r in RECORDS if r.status != "connected"]
    parts = []
    if connected:
        parts.append("已连接 MCP 服务：" + "、".join(connected))
    if unavailable:
        parts.append("未连接：" + "、".join(unavailable) + "（详情见 /mcp）")
    return "；".join(parts)


def active_toolsets() -> list:
    return [
        r.server.prefixed(tool_prefix(r.server))
        for r in RECORDS if r.status == "connected" and r.server is not None
    ]


async def shutdown() -> None:
    """即使子进程已自行退出，也要释放其他连接。"""
    try:
        await _stack.aclose()
    except Exception:
        pass
    finally:
        for record in RECORDS:
            if record.status == "connected":
                record.status = "closed"
