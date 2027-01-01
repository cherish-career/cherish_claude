"""主 Agent 用这个工具委派任务。仅返回任务编号，最终报告由通知送回。"""
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelRetry

import permissions
from privacy import redact
from ..deps import AgentDeps
from .shell import _background_notice


async def run_agent(
    ctx: RunContext[AgentDeps],
    description: str,
    prompt: str,
    agent_type: str = "general",
    write_scope: list[str] | None = None,
) -> str:
    """把独立子任务交给后台子 Agent。完成通知的 <result> 是最终报告，无需轮询。

    Args:
        description: 显示在任务列表与审批菜单中的简短任务名。
        prompt: 目标、必要背景、限制和交付要求。fork 继承主对话，只需交代指令和范围。
        agent_type: 只读调查用 explore，方案设计用 plan，通用任务用 general。需要继承当前上下文用 fork。
        write_scope: 并行改代码时显式分配互不重叠的文件或目录。空列表禁止文件写入。
    """
    import subagents

    if not prompt.strip() or not description.strip():
        raise ModelRetry("请提供非空的任务描述和完整的子任务指令")
    parent_deps = ctx.deps
    registry = parent_deps.job_registry
    if registry is None or parent_deps.subagent_job is not None:
        return "[错误] 当前环境不能再启动子 Agent"

    prompt = redact(prompt)
    if agent_type == "fork":
        import fork

        if ctx.agent is None or parent_deps.cache_safe_params is None:
            return "[错误] 当前还没有可用的主对话请求参数"
        try:
            job = await fork.spawn_fork(
                ctx.agent, ctx.messages, prompt, description, parent_deps,
                tool_call_id=ctx.tool_call_id, write_scope=write_scope,
            )
        except (OSError, ValueError) as exc:
            return f"[错误] 无法委派 fork（{redact(str(exc))}）"
        return (
            f"fork 已在后台开始工作，job id: {job.id}。完成通知将附带 <result> 报告。"
            "在收到通知前不要读取它的日志或推测结果。"
        )

    atype = subagents.get_agent_type(agent_type)
    if atype is None:
        available = ", ".join(t.name for t in subagents.list_agent_types())
        raise ModelRetry(f"未知子 Agent 类型 {agent_type}，可用类型：{available}, fork")

    ceiling = permissions.child_policy()

    async def run(job):
        with permissions.use_child_policy(ceiling):
            await subagents.run_subagent(atype, prompt, job, parent_deps)

    try:
        job = await registry.spawn_agent(description, run, write_scope=write_scope)
    except (OSError, ValueError) as exc:
        return f"[错误] 无法委派子 Agent（{redact(str(exc))}）"
    return _background_notice(job, f"已派出子 Agent {atype.name}，完成通知将附带 <result> 报告")
