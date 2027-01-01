"""启动后台监控，按行向主 Agent 发送事件。"""
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelRetry

import permissions
from ..deps import AgentDeps
from .shell import run_command_self_check


async def monitor(
    ctx: RunContext[AgentDeps],
    command: str,
    description: str,
    timeout: int = 300,
    persistent: bool = False,
) -> str:
    """后台运行命令，每条非空输出行会作为 <monitor-event> 送达。启动后继续工作，无需轮询等待。

    需要反复接收事件时使用 monitor。只关心命令何时结束时，用 run_command(run_in_background=True)。
    让每一级管道逐行刷新输出，例如 Python 用 -u，grep 用 --line-buffered。
    需要同时过滤标准错误时，在管道前加 2>&1。筛选时兼顾进度和失败信号，避免无关输出触发限流。

    Args:
        command: 要监控的 shell 命令，末尾无需加 &。
        description: 每条通知中显示的简短监控说明。
        timeout: 超时秒数，必须为正整数，默认 300 秒。
        persistent: 为 True 时忽略本次指定的超时，仍受会话和监控总时限约束。
    """
    if not command.strip() or not description.strip():
        raise ModelRetry("请提供非空的监控命令和描述")
    if timeout <= 0:
        raise ModelRetry("timeout 必须是正整数")
    registry = ctx.deps.job_registry
    if registry is None or getattr(ctx.deps, "subagent_job", None) is not None:
        return "[错误] 当前环境不能启动 monitor"
    try:
        job = await registry.spawn_monitor(command, description, None if persistent else timeout)
    except OSError as exc:
        return f"[错误] 无法启动 monitor ({exc})"
    return (
        f"monitor 已启动，job id: {job.id}\n"
        f"输出日志：{job.log_path}（可用 read_file 查看）\n"
        "非空输出行会通过 <monitor-event> 送达，无需轮询等待。提前停止用 job_kill。"
    )


# 两个工具都通过 command 传入命令。复用自检规则，会话授权仍按工具名分别保存。
permissions.register_self_check("monitor", run_command_self_check)
