"""
shell 工具：支持后台模式的 run_command，外加 job_kill；自检对高危命令强制走审批，对简单的只读命令直接放行。
"""

import asyncio
import os
import re
import shlex
import time

from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelRetry

from cherish_code import permissions

from ..deps import AgentDeps

FOREGROUND_TIMEOUT = 10


async def run_command(ctx: RunContext[AgentDeps], command: str, run_in_background: bool = False) -> str:
    """
    执行一条 shell 命令。Windows 使用 PowerShell，其他平台使用 /bin/sh。默认前台运行，直接返回输出。

    长驻或耗时命令（dev server、长测试）用 run_in_background=True，且只在不需要立刻拿到结果时使用：调用立即返回 job id（命令末尾不需要加 &），job 结束后会收到 <task-notification> 通知，不要主动轮询等待；期间随时可以用 read_file 读它的日志文件查看已有输出。

    Args:
        command: 要执行的 shell 命令
        run_in_background: 作为后台 job 运行，不等待它结束
    """
    registry = ctx.deps.job_registry
    # 前台命令也统一经注册表起进程，用户随时能按 ctrl+b 把它转入后台
    job = await registry.spawn_shell(command, background=run_in_background)
    if run_in_background:
        return _background_notice(job, f"已放入后台运行，job id: {job.id}")

    start = time.monotonic()
    try:
        while job.status == "running" and not job.background:
            if time.monotonic() - start > FOREGROUND_TIMEOUT:
                registry.kill(job.id)
                return f"[错误] 命令执行超时（{FOREGROUND_TIMEOUT}秒）；长驻或耗时命令请改用 run_in_background=True 重新执行"
            await asyncio.sleep(0.05)
    except asyncio.CancelledError:
        # 用户按 esc 打断本轮对话时顺手终止前台命令，不留没人管的孤儿进程
        registry.kill(job.id)
        raise

    if job.background:
        return _background_notice(job, f"用户把这条命令转入了后台，它作为 job {job.id} 继续运行")

    output = job.log_path.read_text(encoding="utf-8", errors="replace")
    if job.returncode != 0:
        output += f"\n[错误] exit code {job.returncode}"
    return output or "(无输出)"


def _background_notice(job, lead: str) -> str:
    # 主动放后台和 ctrl+b 转后台共用的回复尾巴
    return (
        f"{lead}\n"
        f"输出日志：{job.log_path}（随时可用 read_file 查看）\n"
        "完成后你会收到 <task-notification> 通知，不要原地等待。"
    )


def job_kill(ctx: RunContext[AgentDeps], job_id: str) -> str:
    """
    终止一个正在运行的后台 job（它的整个进程树都会被终止）。

    Args:
        job_id: 要终止的 job id（如 "b3k9f02qx"）
    """
    registry = ctx.deps.job_registry
    job = registry.get(job_id)
    if job is None:
        raise ModelRetry(f"job {job_id} 不存在")
    if not registry.kill(job_id):
        return f"job {job_id} 已经结束（{job.status}），无需终止"
    return f"job {job_id} 已终止"


# 高危命令的特征：删除文件、提权、直写磁盘
DANGEROUS_PATTERNS = [
    r"\brm\b",
    r"\bsudo\b",
    r"\bdd\b",
    r"\bmkfs\w*\b",
]


# 只读命令白名单
READONLY_COMMANDS = {"ls", "cat", "head", "tail", "grep", "wc", "pwd"}
# 串联、管道、重定向和命令替换都可能夹带写操作
SHELL_META = re.compile(r"[;&|<>`$\n]")


def is_readonly_command(command: str) -> bool:
    """
    保守地判断命令是否只读：必须是白名单里的单条命令，不带任何 shell 元字符。
    """
    # PowerShell 的别名和参数表达式不能用 POSIX 的 shlex 判定。
    if os.name == "nt" or SHELL_META.search(command) or ".env" in command or ".key" in command:
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    return bool(tokens) and tokens[0] in READONLY_COMMANDS


def run_command_self_check(args: dict):
    """
    run_command 的权限自检：命中高危特征就要求审批，确认只读就直接放行，其余交给通用规则。
    """
    command = args.get("command", "")
    if any(re.search(pattern, command) for pattern in DANGEROUS_PATTERNS):
        return "ask"
    if is_readonly_command(command):
        return "allow"
    # 既不危险也不能确认只读，交给通用规则决定
    return None


# 把自检挂到权限模块的注册表上
permissions.register_self_check("run_command", run_command_self_check)
