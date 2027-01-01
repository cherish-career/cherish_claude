"""主 Agent 进入规划和提交审批的两个工具。"""
from asyncio import to_thread

from pydantic_ai import RunContext

import permissions
from plan_state import Review, read_plan
from ..deps import AgentDeps


def enter_plan_mode(ctx: RunContext[AgentDeps]) -> str:
    """进入 plan 模式，先调研和设计，计划获批后再实施。请单独调用。

    适用于用户要求先看方案，或有多种实现路径、涉及多个模块的复杂任务。
    简单问答、明确的局部修改无需规划。
    """
    if permissions.state.mode == permissions.PLAN:
        return "当前已经处于 plan 模式。"
    permissions.set_mode(permissions.PLAN)
    if ctx.deps.plan_file is not None:
        Review.load(ctx.deps.plan_file).start(ctx.deps.plan_file)
    return "已进入 plan 模式。请先探索代码、设计方案，在用户批准计划之前不要修改项目文件。"


async def exit_plan_mode(ctx: RunContext[AgentDeps]) -> str:
    """计划写好后单独调用，展示本会话计划文件，请用户审批。不要传入正文或文件路径。

    只有批准后才能实施。收到反馈后先修改计划再提交。纯调研任务无需提交。
    """
    if permissions.state.mode != permissions.PLAN:
        return "当前不在 plan 模式。"
    if ctx.deps.plan_cancelled:
        return "用户已取消本轮审批，请停止并等待用户的下一条消息。"
    plan_file = ctx.deps.plan_file
    if plan_file is None:
        return "当前没有可用的计划文件，请交给主 Agent 提交计划。"
    try:
        plan = await to_thread(read_plan, plan_file)
    except (OSError, UnicodeError):
        return f"无法安全读取计划文件 {plan_file}，请检查路径、读取权限和 UTF-8 编码。仍处于 plan 模式。"
    if not plan:
        return f"plan 文件 {plan_file} 还是空的，先写入计划，再调用 exit_plan_mode。"

    try:
        review = await to_thread(Review.load(plan_file).submit, plan_file, plan)
        if review is None:
            return "这份计划与上次退回的版本相同，没有重复弹窗。请先根据反馈修改计划。"
        choice, feedback = await permissions.prompt_plan_approval(plan, plan_file)
        # 在修改权限之前单独提交审批记录。下一次模型请求即使失败，也能恢复这一决定。
        decided = await to_thread(review.decide, plan_file, choice, feedback)
    except (OSError, ValueError):
        ctx.deps.plan_cancelled = True
        return "审批记录无法安全保存，仍处于 plan 模式。请停止，等待用户核对会话存储。"
    if choice == "approve":
        if decided.status != "approved":
            return "审批期间计划已变更或无法读取，仍处于 plan 模式。请重新读取、核对并提交。"
        permissions.set_mode(permissions.state.pre_plan_mode)
        return (
            "用户批准了你的计划，现在可以开始实施。步骤较多时先用 task_create 拆分任务。\n\n"
            f"计划保存在 {plan_file}，实施过程中可以随时回看。\n\n## 批准的计划\n{plan}"
        )
    if decided.status == "rejected":
        return (
            f"用户没有批准这份计划，仍处于 plan 模式。用户的修改意见：\n{feedback}\n"
            "请据此修改 plan 文件，再调用 exit_plan_mode 重新提交。"
        )
    ctx.deps.plan_cancelled = True
    return "用户已取消审批，仍处于 plan 模式。请停止并等待用户的下一条消息。"
