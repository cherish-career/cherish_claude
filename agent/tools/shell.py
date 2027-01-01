"""前后台命令执行、终止与权限自检。"""
import asyncio
import os
import re
import shlex
from pathlib import Path

from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelRetry

import permissions
from background_jobs import Job, decode_log
from ..deps import AgentDeps

FOREGROUND_TIMEOUT = 10


def _background_notice(job: Job, lead: str) -> str:
    return (
        f"{lead}，job id: {job.id}\n输出日志：{job.log_path}（可用 read_file 查看）\n"
        "完成后你会收到 <task-notification> 通知，不要轮询等待。"
    )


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
        output = decode_log(job.log_path.read_bytes())
        if job.returncode != 0:
            output += f"\n[错误] exit code {job.returncode}"
        return output or "(无输出)"
    except OSError as e:
        return f"[错误] 无法执行命令 ({e})"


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
    "grep": r"-[aEFhHiIlnorRsvw]+",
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
            if not re.fullmatch(_READ_OPTIONS[command], value, re.IGNORECASE):
                return False
    return True


def run_command_self_check(args: dict, *, strict: bool = False) -> str | None:
    """危险或复合命令必须单独审批，简单只读命令放行，其余交给通用规则。"""
    command = args.get("command", "")
    if DANGEROUS_COMMAND.search(command) or SHELL_META.search(command):
        return "ask"
    if is_readonly_command(command):
        if (strict or permissions.state.mode == permissions.PLAN) and not _safe_read_options(command):
            return "ask"
        return "allow"
    return None


permissions.register_self_check("run_command", run_command_self_check)
