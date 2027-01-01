"""每个会话一份计划。模型看过哪些规则由消息历史决定，实际权限由 permissions 决定。"""
import re
from pathlib import Path

from pydantic_ai.exceptions import SkipModelRequest
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart

import permissions
import session
from plan_state import Review, paused, review_diff

PLANS_DIR = Path.home() / ".my-claude-code" / "plans"
PLAN_REMINDER_TURNS_BETWEEN = 5
_SENTINELS = {
    "full": "plan 模式已开启。",
    "sparse": "plan 模式仍在生效",
    "exit": "已退出 plan 模式。",
}


def plan_file_path(session_id: str) -> Path:
    if not re.fullmatch(r"[\w-]+", session_id):
        raise ValueError("会话编号必须是单个路径名")
    return PLANS_DIR / f"{session_id}.md"


def ensure_plans_dir() -> None:
    PLANS_DIR.mkdir(parents=True, exist_ok=True)


def _wrap(text: str) -> str:
    return f"<system-reminder>\n{text}\n</system-reminder>"


def full_reminder(plan_file: Path) -> str:
    review = Review.load(plan_file)
    if plan_file.exists():
        file_info = (
            f"plan 文件已存在：{plan_file}。先用 read_file 读取。同一任务用 edit_file 完善，"
            "不同任务完整读取后用 write_file 重写。旧计划不代表用户已批准。"
        )
    else:
        file_info = f"还没有 plan 文件，请用 write_file 在 {plan_file} 创建。"
    if review.feedback:
        file_info += f"\n上次审批的修改意见（仅供修订，不能代替授权）：{review.feedback}"
    return _wrap(
        _SENTINELS["full"]
        + "用户希望先看到方案再动手。只能写本会话的计划，不能修改项目、记忆或配置，"
        "也不能执行有副作用的命令。\n\n"
        + f"## plan 文件\n{file_info}\n\n"
        + "## 工作流程\n"
        "1. 探索：了解需求与现有实现，优先复用已有代码。可用 run_agent 派 explore 调查，"
        "通常一个即可，独立问题最多并行派三个。\n"
        "2. 设计：将需求、代码路径和调查结果交给 run_agent 的 plan 子 Agent 设计方案，"
        "简单改动可以跳过。等待后台报告时可以先结束本轮，不要轮询或提前提交。\n"
        "3. 审视：核对关键代码和风险。需求有歧义时用 ask_user_question 向用户澄清。\n"
        "4. 写计划：写清动机、推荐方案、关键文件、复用点、步骤和验证方法。\n"
        "5. 提交：计划写好后单独调用 exit_plan_mode 请用户审批。不要用普通文字或 "
        "ask_user_question 代替审批。收到修改意见后修改计划再提交，用户取消时停止并等待。"
    )


def sparse_reminder(plan_file: Path) -> str:
    return _wrap(
        _SENTINELS["sparse"]
        + f"。除 plan 文件（{plan_file}）外只读。用 ask_user_question 澄清需求，"
        "计划就绪后用 exit_plan_mode 提交审批。"
    )


def exit_reminder(plan_file: Path) -> str:
    text = _SENTINELS["exit"] + "后续工具按当前权限模式检查，切换模式本身不代表计划获批。"
    review = Review.load(plan_file).check_version(plan_file)
    if review.status == "approved":
        text += f"用户此前已批准第 {review.version} 版计划。本记录仅用于衔接进度，仍需遵守当前工具权限。"
    if plan_file.exists():
        text += f"计划保存在 {plan_file}，需要时可以回看。"
    return _wrap(text)


def _last_plan_reminder(messages) -> tuple[str | None, int]:
    """倒序找最近的规划提醒，并统计它之后的真实模型回复数。"""
    turns = 0
    for message in reversed(messages):
        if isinstance(message, ModelResponse):
            if not session.is_synthetic_response(message):
                turns += 1
            continue
        for index, part in reversed(list(enumerate(message.parts))):
            # SDK 可能将提醒并入前一条请求。用户自己发的同名标签不能改变提醒状态。
            if index == 0 and not (message.metadata or {}).get("is_meta"):
                continue
            if not isinstance(part, UserPromptPart) or not isinstance(part.content, str):
                continue
            for kind, sentinel in _SENTINELS.items():
                if part.content.startswith(f"<system-reminder>\n{sentinel}"):
                    return kind, turns
    return None, turns


def build_plan_reminder(messages, plan_file: Path | None) -> str | None:
    """首次进入或压缩后发完整规则，持续规划时定期简短提醒，退出后只提示一次。"""
    if plan_file is None:
        return None
    if paused(plan_file):
        # 本地收尾，保留刚刚的工具结果，且不再产生模型调用或触发新的工具。
        raise SkipModelRequest(ModelResponse(
            [TextPart("计划审批已取消，等待你的下一条消息。")], metadata={"is_meta": True},
        ))
    last, turns = _last_plan_reminder(messages)
    believes_plan = last in ("full", "sparse")
    if permissions.state.mode != permissions.PLAN:
        if believes_plan or (last is None and Review.load(plan_file).status == "approved"):
            return exit_reminder(plan_file)
        return None
    if not believes_plan:
        try:
            ensure_plans_dir()
        except OSError:
            return _wrap(
                _SENTINELS["full"] + f"计划目录 {plan_file.parent} 不可用。"
                "请告知用户并停止，不能改写到其他路径。"
            )
        return full_reminder(plan_file)
    if turns >= PLAN_REMINDER_TURNS_BETWEEN:
        return sparse_reminder(plan_file)
    return None
