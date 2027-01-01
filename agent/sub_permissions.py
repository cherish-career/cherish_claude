"""子 Agent 共用会话权限，人工审批交给空闲的主界面。"""
import asyncio
from collections import deque
from dataclasses import dataclass

from pydantic_ai.messages import ModelResponse, ToolReturn

import classifier
import permissions
from background_jobs import Job
from .tools.shell import run_command_self_check


@dataclass(eq=False)
class PendingApproval:
    job: Job
    tool_name: str
    args: dict
    future: asyncio.Future[str]


PENDING_APPROVALS: deque[PendingApproval] = deque()


async def _request_user_approval(job: Job, tool_name: str, args: dict) -> str:
    future = asyncio.get_running_loop().create_future()
    request = PendingApproval(job, tool_name, args, future)
    PENDING_APPROVALS.append(request)
    try:
        return await future
    finally:
        # 等待期间可能被 job_kill 或会话切换取消，及时释放参数中的文件内容。
        if request in PENDING_APPROVALS:
            PENDING_APPROVALS.remove(request)


def pop_pending_approval() -> PendingApproval | None:
    """主界面按提交顺序取出仍有效的审批。终止的任务不能再得到授权。"""
    while PENDING_APPROVALS:
        request = PENDING_APPROVALS.popleft()
        if request.future.done():
            continue
        if request.job.status != "running":
            request.future.cancel()
            continue
        # 排队期间可能切进 plan。不能执行的写入直接唤醒子任务，不再向用户弹窗。
        if permissions.compute_decision(request.tool_name, request.args) == "deny":
            request.future.set_result("deny")
            continue
        return request
    return None


def _explore_allows(name: str, args: dict) -> bool:
    if name == "read_file":
        return True
    return name == "run_command" and run_command_self_check(args, strict=True) == "allow"


async def check_sub_permission(ctx, *, call, tool_def, args, handler):
    """参数校验后执行。只有通过角色限制和会话权限的调用才能进入 handler。"""
    job = ctx.deps.subagent_job
    name = call.tool_name
    if job.status != "running":
        raise asyncio.CancelledError
    role = ctx.deps.subagent_type
    if role in {"explore", "plan"} and not _explore_allows(name, args):
        return ToolReturn(
            f"{role} 只允许 read_file 和简单的只读命令。这次调用没有执行，请在报告中说明限制。",
            metadata={"denied": True},
        )
    # 子 Agent 不传主会话的 plan_file，连计划文件也不能代写。
    decision = permissions.compute_decision(name, args)
    if decision == "ask" and permissions.state.mode == permissions.AUTO:
        # 子 Agent 的首条 user-prompt 由主模型生成，不能当作用户本人授权。
        history = [message for message in ctx.messages if isinstance(message, ModelResponse)]
        verdict = await classifier.classify(
            history, name, args, model=ctx.model, tool_call_id=call.tool_call_id
        )
        if job.status != "running":
            raise asyncio.CancelledError
        if permissions.state.mode != permissions.AUTO:
            # 等待自动审查时主会话可能切换模式，旧模式的审查不能授权本次调用。
            decision = permissions.compute_decision(name, args)
        elif not verdict.get("error"):
            if verdict["should_block"]:
                return ToolReturn(
                    f"安全检查拦截了这次 {name} 调用，理由为{verdict['reason']}。请在报告中说明。",
                    metadata={"auto_blocked": True},
                )
            return await handler(args)

    if decision == "allow":
        return await handler(args)
    if decision == "ask":
        choice = await _request_user_approval(job, name, args)
        if job.status != "running":
            raise asyncio.CancelledError
        # 用户看到菜单之后到协程恢复之间也可能切进 plan，执行前再检查一次。
        decision = permissions.compute_decision(name, args)
        if decision != "deny" and choice in ("once", "always"):
            if choice == "always" and permissions.state.mode != permissions.PLAN:
                permissions.state.session_allowed.add(name)
            return await handler(args)
    if decision == "deny":
        return ToolReturn(
            f"当前处于 plan 模式，子 Agent 不能修改文件。这次 {name} 没有执行，请把建议写进最终报告。",
            metadata={"denied": True},
        )
    return ToolReturn(
        f"用户拒绝了这次 {name} 调用。请在报告中说明这一步没有执行。",
        metadata={"denied": True},
    )
