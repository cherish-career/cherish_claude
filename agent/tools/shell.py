"""前后台命令执行、终止与权限自检。"""
import asyncio
import codecs
import os
import re
import shlex
import stat
from pathlib import Path

from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelRetry

import permissions
from background_jobs import Job, decode_log
from privacy import redact
from settings import env_int
from workspace_access import command_access, long_path
from ..deps import AgentDeps

FOREGROUND_TIMEOUT = env_int("COMMAND_TIMEOUT", 10)


def _background_notice(job: Job, lead: str) -> str:
    return (
        f"{lead}，job id: {job.id}\n输出日志：{job.log_path}（可用 read_command_output 分页查看）\n"
        "完成后你会收到 <task-notification> 通知，不要轮询等待。"
    )


def _output_page(job: Job, offset: int) -> str:
    """按字节续读同一份日志，避免重复运行产生副作用的命令。"""
    if offset < 0:
        raise ModelRetry("日志 offset 必须是非负字节数")
    target = job.log_path
    info = target.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or target.resolve() != long_path(target)):
        raise OSError("日志路径已改变")
    size = env_int("SHELL_PAGE_BYTES", 24_000, 4)
    with target.open("rb") as stream:
        stream.seek(offset)
        raw = stream.read(size + 1)
    if len(raw) <= size:
        return redact(decode_log(raw)) or "(无输出)"
    data = raw[:size]
    for encoding in (("utf-8", "oem") if os.name == "nt" else ("utf-8",)):
        try:
            decoder = codecs.getincrementaldecoder(encoding)()
            text = decoder.decode(data, final=False)
        except UnicodeError:
            continue
        consumed = len(data) - len(decoder.getstate()[0])
        break
    else:
        text, consumed = decode_log(data), len(data)
    return (
        f"{redact(text.removeprefix(chr(0xfeff)))}\n"
        f"（命令输出已截断，请用 read_command_output(job_id={job.id!r}, offset={offset + consumed}) 续读）"
    )


def read_command_output(ctx: RunContext[AgentDeps], job_id: str, offset: int = 0) -> str:
    """分页读取本会话命令或监控的输出，offset 为上一页提供的下一字节位置，不重新执行命令。"""
    registry = ctx.deps.job_registry
    job = registry.get(job_id) if registry else None
    if job is None or job.kind not in {"shell", "monitor"}:
        raise ModelRetry("未找到本会话的命令或监控记录")
    try:
        return _output_page(job, offset)
    except OSError:
        return "[错误] 无法读取命令日志"


async def run_command(
    ctx: RunContext[AgentDeps], command: str, run_in_background: bool = False,
) -> str:
    """执行 shell 命令。默认等待输出，长时间运行且无需立即获取结果时才放入后台。

    Args:
        command: 要执行的命令，后台运行无需在命令末尾加 &。
        run_in_background: 立即返回 job ID 和日志路径，结束后自动通知。
    """
    registry = ctx.deps.job_registry
    if registry is None:
        return "[错误] 当前环境无法执行命令"
    try:
        job = await registry.spawn_shell(command, background=run_in_background)
        if run_in_background:
            return _background_notice(job, "已放入后台运行")
        if job.status == "running" and not job.background:
            try:
                await asyncio.wait_for(job.foreground_done.wait(), FOREGROUND_TIMEOUT)
            except TimeoutError:
                if not job.background and await asyncio.to_thread(registry.kill, job.id):
                    return f"[错误] 命令执行超时（{FOREGROUND_TIMEOUT}秒），耗时命令可用 run_in_background=True"
            except asyncio.CancelledError:
                if not job.background:
                    await asyncio.to_thread(registry.kill, job.id)
                raise
        if job.background:
            return _background_notice(job, "用户把这条命令转入了后台")
        output = await asyncio.to_thread(_output_page, job, 0)
        if job.returncode != 0:
            output += f"\n[错误] exit code {job.returncode}"
        return output or "(无输出)"
    except OSError as exc:
        return f"[错误] 无法执行命令或读取日志（{type(exc).__name__}）"


def job_kill(ctx: RunContext[AgentDeps], job_id: str) -> str:
    """终止本会话的后台任务及其进程。编号来自 run_command、monitor 或 run_agent。"""
    registry = ctx.deps.job_registry
    job = registry.get(job_id) if registry else None
    if job is None or not job.background:
        raise ModelRetry(f"后台 job {job_id} 不存在")
    if not registry.kill(job_id):
        return f"job {job_id} 已经结束（{job.status}），无需终止"
    return f"job {job_id} 已终止"


# 命令规则只识别常见形式。复合命令、重定向和变量展开需要单独确认。
DANGEROUS_COMMAND = re.compile(
    r"\b(rm|sudo|dd|mkfs\w*|del|erase|rd|rmdir|format|diskpart|remove-item)\b", re.I
)
SHELL_META = re.compile(r"[;&|<>$%!\x60^()\r\n]")
READONLY_COMMANDS = {"ls", "cat", "head", "tail", "grep", "wc", "pwd", "dir", "type"}


def is_readonly_command(command: str) -> bool:
    """只将简单的单条白名单命令视为只读，路径或参数中有特殊语法时从严处理。"""
    if SHELL_META.search(command):
        return False
    try:
        tokens = shlex.split(command, posix=False)
    except ValueError:
        return False
    return bool(tokens) and tokens[0].lower() in READONLY_COMMANDS


# 规划期间和只读子 Agent 共用更严格的参数限制。
_READ_OPTIONS = {
    "dir": r"/[abdosw]+",
    "type": "",
    "ls": r"-[1aAdFhlrRSt]+",
    "pwd": r"-[LP]",
    "cat": r"-[bEnsTv]+",
    "head": r"-(?:n|c)?\d*",
    "tail": r"-(?:n|c)?\d*",
    "grep": r"-[aEFhHiIlnosvw]+",
    "wc": r"-[clmwL]+",
}


def _safe_read_options(command: str) -> bool:
    command, *parts = shlex.split(command, posix=False)
    command = command.lower()
    if command not in _READ_OPTIONS:
        return False
    if os.name == "nt" and command not in ("dir", "type"):
        # cmd 会先搜索工作目录，项目自带的 ls.cmd 等不能当作系统只读工具。
        extensions = os.environ.get("PATHEXT", "").split(";") + [".com", ".exe", ".bat", ".cmd"]
        if any(Path(command + ext).is_file() for ext in extensions):
            return False
    for part in parts:
        value = part.strip("\"'")
        if value.startswith("-") or (command in ("dir", "type") and value.startswith("/")):
            if not re.fullmatch(_READ_OPTIONS[command], value, re.IGNORECASE if command == "dir" else 0):
                return False
    return True


def run_command_self_check(args: dict, *, strict: bool = False) -> str | None:
    """危险或复合命令必须单独审批，简单只读命令放行，其余交给通用规则。"""
    command = args.get("command", "")
    if DANGEROUS_COMMAND.search(command) or SHELL_META.search(command):
        return "ask"
    if is_readonly_command(command):
        if not _safe_read_options(command) or command_access(command) != "allow":
            return "ask"
        return "allow"
    return None


permissions.register_self_check("run_command", run_command_self_check)
