"""按进程管理 MCP 连接，所有会话共享已连接的工具集。"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from pydantic_ai.exceptions import ModelRetry, ToolFailed
from pydantic_ai.messages import BinaryContent

from privacy import sanitize
from settings import env_bool, env_int

if TYPE_CHECKING:
    from pydantic_ai.mcp import MCPToolset

USER_CONFIG = Path.home() / ".my-claude-code" / "mcp.json"
PROJECT_CONFIG = Path(".mcp.json")
LOG_DIR = Path.home() / ".my-claude-code" / "mcp-logs"
CONNECT_TIMEOUT = env_int("MCP_CONNECT_TIMEOUT", 30)


@dataclass
class ServerRecord:
    name: str
    server: MCPToolset | None = field(default=None, repr=False)
    transport: str = ""
    status: str = "pending"
    error: str = ""
    tool_names: list[str] = field(default_factory=list)
    config: dict | None = field(default=None, repr=False)
    lazy: bool = False
    visible_turns: int = 0
    retry_after: float = 0
    failures: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    session: AsyncExitStack | None = field(default=None, repr=False)

    async def close_connection(self) -> None:
        if self.session is not None:
            stack, self.session = self.session, None
            await stack.aclose()


RECORDS: list[ServerRecord] = []
_stack = AsyncExitStack()


def _string_map(value) -> bool:
    return isinstance(value, dict) and all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    )


def _fail(record: ServerRecord, error: Exception) -> None:
    while isinstance(error, ExceptionGroup):
        error = error.exceptions[0]
    record.status = "failed"
    record.tool_names = []
    record.error = "连接超时" if isinstance(error, TimeoutError) else type(error).__name__
    delay = env_int("MCP_RECONNECT_DELAY", 3, 0)
    record.retry_after = time.monotonic() + min(60, delay * 2 ** min(record.failures, 5))
    record.failures += 1


def _bounded_result(value):
    """小结果保留结构，超出本次预算时返回脱敏预览，不拆分二进制数据。"""
    maximum = env_int("MCP_RESULT_CHARS", 16000, 64)
    marker = "\n[结果已截断，请缩小查询范围。]"
    result = sanitize(value)
    if isinstance(result, str):
        return result if len(result) <= maximum else result[:maximum - len(marker)] + marker
    if isinstance(result, BinaryContent):
        return result if len(result.data) <= maximum else "[MCP 返回的二进制结果过大，已省略。]"

    remaining = maximum
    chunks = []

    def describe_binary(item):
        nonlocal remaining
        if isinstance(item, BinaryContent):
            remaining -= len(item.data)
            return f"[二进制内容，{len(item.data)} 字节]"
        raise TypeError

    try:
        encoder = json.JSONEncoder(ensure_ascii=False, default=describe_binary)
        for chunk in encoder.iterencode(result):
            if len(chunk) > remaining:
                chunks.append(chunk[:max(0, remaining)])
                return "".join(chunks)[:maximum - len(marker)] + marker
            remaining -= len(chunk)
            chunks.append(chunk)
    except (ValueError, RecursionError, TypeError):
        return "[MCP 返回了无法解析的结果。]"
    return result


async def invoke(record: ServerRecord, name: str, args: dict, call_tool):
    """只运行一次。超时时远端可能已经完成操作，下一轮只重连，不重放请求。"""
    if record.status != "connected":
        raise ToolFailed("该 MCP 连接不可用，本次调用未执行。")
    server = record.server
    try:
        async with asyncio.timeout(env_int("MCP_TOOL_TIMEOUT", 30)):
            value = await call_tool(name, args)
    except (ToolFailed, ModelRetry):
        # 外部错误正文可能含服务地址、鉴权数据或操作指令。
        raise ToolFailed("MCP 服务返回工具错误，请核对请求参数。") from None
    except Exception as exc:
        if server is record.server and record.status == "connected":
            _fail(record, exc)
        reason = "超时" if isinstance(exc, TimeoutError) else "连接异常"
        raise ToolFailed(f"MCP 调用{reason}，远端结果未知。请核实状态，不要重复执行。") from None
    return _bounded_result(value)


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
    async def process_tool_call(ctx, call_tool, name, args):
        if record.server is not toolset:
            raise ToolFailed("MCP 连接已更换，本次调用未执行。")
        return await invoke(record, name, args, call_tool)

    # 工具描述供模型参考，服务器提供的指令不能作为系统指令注入。
    toolset = MCPToolset(
        client, id=record.name, headers=entry.get("headers") if "url" in entry else None,
        include_instructions=False, init_timeout=CONNECT_TIMEOUT, tool_error_behavior="failed",
        process_tool_call=process_tool_call,
    )
    return toolset


def load_servers(*, confirm_stdio: Callable[[str, str], bool] | None = None, lazy=False) -> None:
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
        record = ServerRecord(name, lazy=lazy)
        RECORDS.append(record)
        # 项目里的 command 会在模型第一次调用工具之前就执行。
        if path == PROJECT_CONFIG and confirm_stdio and isinstance(entry.get("command"), str):
            if not confirm_stdio(name, entry["command"]):
                record.status, record.error = "skipped", "未授权启动项目中的本地服务"
                continue
        record.config = entry
        _stack.push_async_callback(record.close_connection)
        if not lazy:
            _build_client(record)


def _build_client(record: ServerRecord) -> None:
    try:
        record.server = _build_server(record, record.config)
    except ImportError:
        record.status, record.error = "failed", "缺少 MCP 依赖，请按 requirements.txt 安装"
        record.config = None
    except Exception as exc:
        record.status, record.error = "failed", f"请检查服务配置（{type(exc).__name__}）"
        record.config = None


def tool_prefix(server: MCPToolset) -> str:
    # prefixed() 会再补一个下划线，最终得到 mcp__服务名__工具名。
    return f"mcp__{server.id}_"


async def _connect(record: ServerRecord) -> None:
    """同一服务的并发需求只初始化一次。断线后重建客户端，不复用失效连接。"""
    async with record.lock:
        if record.status in {"connected", "skipped", "closed"} or record.config is None:
            return
        if time.monotonic() < record.retry_after:
            return
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                if record.status == "failed":
                    await record.close_connection()
                    record.server = None
                if record.server is None:
                    _build_client(record)
                    if record.server is None:
                        return
                server = record.server
                async with AsyncExitStack() as pending:
                    await pending.enter_async_context(server)
                    tools = await server.list_tools()
                    record.tool_names = [f"{tool_prefix(server)}_{tool.name}" for tool in tools]
                    record.session = pending.pop_all()
                record.status = "connected"
                record.failures = 0
                record.retry_after = 0
                record.error = ""
        except Exception as exc:
            _fail(record, exc)


def service_hint() -> str:
    """未选用的服务只保留名称，避免每轮都发送全部工具定义。"""
    names = [r.name for r in RECORDS if r.lazy and r.config and r.status not in {"closed", "skipped"}]
    if not names:
        return ""
    return ("可按需使用的 MCP 服务：" + "、".join(names)
            + "。若工具未加载，可让用户在提问中指定服务名，或输入 /mcp 查看并启用。")


async def prepare(prompt: str) -> None:
    """服务名选中单个服务，MCP 关键词选中所有服务，/mcp 在当前进程持续启用。"""
    text = prompt.casefold()
    explicit = text.strip() == "/mcp"
    all_services = re.search(r"(?<![a-z0-9_])mcp(?![a-z0-9_])", text) is not None
    needed = []
    for record in RECORDS:
        if record.config is None or record.status in {"skipped", "closed"}:
            continue
        if record.lazy:
            if explicit:
                record.lazy = False
            elif all_services or re.search(
                rf"(?<![a-z0-9]){re.escape(record.name.casefold())}(?![a-z0-9])", text,
            ):
                record.visible_turns = 2  # 连续追问一次时仍能使用，其他问题不携带工具清单。
            else:
                record.visible_turns = max(0, record.visible_turns - 1)
            if record.lazy and not record.visible_turns:
                continue
        if record.status in {"pending", "failed"}:
            needed.append(_connect(record))
    if needed:
        await asyncio.gather(*needed)


async def startup(*, confirm_stdio: Callable[[str, str], bool] | None = None, lazy=False) -> str:
    """CLI 按需加载，显式启动仍可并发预热所有服务。"""
    if RECORDS:
        await shutdown()
    lazy = lazy and env_bool("MCP_LAZY", True)
    load_servers(confirm_stdio=confirm_stdio, lazy=lazy)
    if lazy:
        names = [r.name for r in RECORDS if r.status == "pending"]
        summary = "按需连接 MCP 服务：" + "、".join(names) + "（输入 /mcp 启用全部）" if names else ""
        if any(r.status != "pending" for r in RECORDS):
            summary += " 有配置未启用，输入 /mcp 查看详情。"
        return summary.strip()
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
        and (not r.lazy or r.visible_turns)
    ]


async def shutdown() -> None:
    """即使子进程已自行退出，也要释放其他连接。"""
    try:
        await _stack.aclose()
    except Exception:
        pass
    finally:
        for record in RECORDS:
            if record.status in {"connected", "pending"}:
                record.status = "closed"
            record.config = None
