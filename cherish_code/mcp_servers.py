"""
MCP server 注册表：从 .mcp.json 读取 server 配置，启动时建立连接，把连上的 server 作为 toolsets 交给 Agent。
"""

import asyncio
import json
import re
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from pathlib import Path

from fastmcp.client.transports import StdioTransport
from pydantic_ai.mcp import MCPToolset
from rich.prompt import Confirm

# 用户级 + 项目级两份配置，同名时项目级优先
USER_CONFIG = Path.home() / ".cherish-code" / "mcp.json"
PROJECT_CONFIG = Path(".mcp.json")

LOG_DIR = Path.home() / ".cherish-code" / "mcp-logs"


@dataclass
class ServerRecord:
    """
    单个 MCP server 的连接记录。
    """

    server: MCPToolset
    transport: str = ""
    # pending / connected / failed
    status: str = "pending"
    error: str = ""
    tool_names: list = field(default_factory=list)


# 进程级状态，/new、/resume 换会话不重连
RECORDS: list[ServerRecord] = []
_stack = AsyncExitStack()


def load_servers() -> None:
    """
    读取并合并两级配置，给每个 server 建一个 MCPToolset。
    """
    merged = {}
    for config_path in (USER_CONFIG, PROJECT_CONFIG):
        if config_path.is_file():
            config = json.loads(config_path.read_text(encoding="utf-8"))
            if config_path == PROJECT_CONFIG and config["mcpServers"]:
                names = ", ".join(config["mcpServers"])
                if not Confirm.ask(
                    f"项目 .mcp.json 请求启动本地命令或连接外部服务（{names}），确认信任该配置？",
                    default=False,
                ):
                    continue
            merged.update(config["mcpServers"])

    RECORDS.clear()
    for name, entry in merged.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ValueError("MCP 服务名称只支持字母、数字、连字符和下划线")
        if "command" in entry:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            # server 子进程的 stderr 写进日志文件，不污染终端 UI
            client = StdioTransport(
                entry["command"],
                entry.get("args", []),
                env=entry.get("env"),
                cwd=entry.get("cwd"),
                log_file=LOG_DIR / f"{name}.log",
            )
            transport = "stdio: " + " ".join([entry["command"], *entry.get("args", [])])
        else:
            client = entry["url"]
            transport = f"http: {entry['url']}"
        # uvx/npx 首次启动要现场拉包，初始化超时放宽到 30s
        server = MCPToolset(
            client,
            id=name,
            headers=entry.get("headers"),
            include_instructions=True,
            init_timeout=30,
        )
        RECORDS.append(ServerRecord(server=server, transport=transport))


def tool_prefix(server: MCPToolset) -> str:
    # 尾下划线拼出 mcp__<server>__<tool> 全限定名
    return f"mcp__{server.id}_"


async def startup() -> str:
    """
    并发连接配置的 server，返回一行连接摘要；单个失败只记录在案，不影响其余 server 和程序启动。
    """
    load_servers()
    await asyncio.gather(*(_connect(record) for record in RECORDS))

    connected = [r for r in RECORDS if r.status == "connected"]
    failed = [r for r in RECORDS if r.status == "failed"]
    parts = []
    if connected:
        parts.append(
            "已连接 MCP server："
            + "、".join(f"{r.server.id}（{len(r.tool_names)} 个工具）" for r in connected)
        )
    if failed:
        parts.append("连接失败：" + "、".join(r.server.id for r in failed) + "（详情见 /mcp）")
    return "；".join(parts)


async def _connect(record: ServerRecord) -> None:
    try:
        await _stack.enter_async_context(record.server)
        tools = await record.server.list_tools()
        record.tool_names = [f"{tool_prefix(record.server)}_{tool.name}" for tool in tools]
        record.status = "connected"
    except Exception as e:  # noqa: BLE001 - 单个服务器故障不能阻断其他连接
        # 剥开异常组取最里层报错
        while getattr(e, "exceptions", None):
            e = e.exceptions[0]
        record.status = "failed"
        record.error = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


async def shutdown() -> None:
    """
    退出时断开所有 server；子进程已死导致的报错直接忽略。
    """
    with suppress(OSError, RuntimeError, ExceptionGroup):
        await _stack.aclose()


def active_toolsets() -> list:
    """
    已连接的 server，各自套上工具名前缀。
    """
    return [
        record.server.prefixed(tool_prefix(record.server))
        for record in RECORDS
        if record.status == "connected"
    ]
