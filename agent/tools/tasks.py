"""提供给模型的任务工具。任务只属于当前会话。"""
from dataclasses import asdict
from typing import Literal

from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelRetry

from ..deps import AgentDeps


TaskUpdateStatus = Literal["pending", "in_progress", "completed", "deleted"]


def task_create(
    ctx: RunContext[AgentDeps],
    subject: str,
    description: str,
    active_form: str | None = None,
) -> dict:
    """创建一个待办任务，返回编号和标题。一个步骤建一条，避免重复创建。

    Args:
        subject: 简短的任务标题，例如“编写登录测试”。
        description: 目标和完成条件。
        active_form: 进行中显示的短语，例如“正在编写登录测试”。
    """
    try:
        task_id = ctx.deps.tasks_store.create(subject, description, active_form)
    except ValueError as exc:
        raise ModelRetry(str(exc)) from exc
    return {"id": task_id, "subject": subject}


def task_list(ctx: RunContext[AgentDeps]) -> list[dict]:
    """按编号列出当前会话的任务摘要。查看完整描述请用 task_get。"""
    return [
        {"id": t.id, "subject": t.subject, "status": t.status, "blocked_by": list(t.blocked_by)}
        for t in ctx.deps.tasks_store.list()
    ]


def task_get(ctx: RunContext[AgentDeps], task_id: str) -> dict:
    """用任务编号查询完整内容，包括描述、进度和依赖关系。"""
    task = ctx.deps.tasks_store.get(task_id)
    if task is None:
        raise ModelRetry(f"任务 #{task_id} 不存在，请先用 task_list 查看当前任务")
    return asdict(task)


def task_update(
    ctx: RunContext[AgentDeps],
    task_id: str,
    status: TaskUpdateStatus | None = None,
    subject: str | None = None,
    description: str | None = None,
    active_form: str | None = None,
    add_blocks: list[str] | None = None,
    add_blocked_by: list[str] | None = None,
) -> dict:
    """更新任务，省略的字段保持原值。遇到阻碍时保留 in_progress 并说明原因。

    Args:
        task_id: task_create 返回的字符串编号。
        status: 待办 pending，开工 in_progress，完成 completed，删除记录 deleted。
        subject: 新标题。
        description: 新描述。
        active_form: 进行中显示的短语。
        add_blocks: 追加需要等待本任务的任务编号。
        add_blocked_by: 追加本任务需要等待的任务编号。
    """
    store = ctx.deps.tasks_store
    fields = {
        "status": status,
        "subject": subject,
        "description": description,
        "active_form": active_form,
        "add_blocks": add_blocks,
        "add_blocked_by": add_blocked_by,
    }
    fields = {key: value for key, value in fields.items() if value is not None}
    if not fields:
        raise ModelRetry("task_update 至少需要提供一个要改的字段，例如 status")
    try:
        if status == "deleted":
            store.delete(task_id)
            return {"success": True, "task_id": task_id, "deleted": True}
        updated = store.update(task_id, **fields)
    except KeyError as exc:
        raise ModelRetry(f"任务 #{task_id} 不存在，请先用 task_list 查看当前任务") from exc
    except ValueError as exc:
        raise ModelRetry(str(exc)) from exc
    return {"success": True, "task_id": task_id, "updated_fields": list(fields), "task": asdict(updated)}
