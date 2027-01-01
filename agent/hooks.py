"""
注入记忆、规划、文件与任务提醒，记录模型请求，处理 API 重试、工具授权和意外工具错误。

主循环在每轮 agent.iter() 之前清空 api_call_log，跑完后快照到 SessionState 里，
/api-detail 命令再把这一轮的所有调用展示给用户。
"""
from asyncio import sleep, to_thread
from dataclasses import dataclass, field
from typing import Any
from pathlib import Path

from pydantic_ai.capabilities import Hooks
from pydantic_ai.exceptions import AgentRunError, ModelAPIError, ModelHTTPError, RetryModelRequest
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturn, UserPromptPart
from rich.markup import escape

import classifier
import permissions
import plan_mode
import session
from privacy import redact
from settings import env_int
from .resilience import explain, retry_delay
from .context_budget import bound_request
from ui.render import console, print_step
from .deps import CacheSafeParams
from .reminders import (
    TASK_REMINDER_PREFIX, build_job_notifications, build_reminder_text, build_task_reminder_text,
)


MAX_RETRIES = env_int("RETRIES", 3, 0)
TASK_REMINDER_TURNS_SINCE_WRITE = 6
TASK_REMINDER_TURNS_BETWEEN = 4
_TASK_MANAGEMENT_TOOLS = {"task_create", "task_update"}


@dataclass
class ApiCall:
    """
    一次 model API 调用的元数据。before_model_request 创建并填充上半部分，
    after_model_request 填充下半部分。
    """
    # request 侧
    model: str
    messages_count: int
    # 这次发送给模型的 messages 中最后一条消息的最后一个 part
    last_part: Any
    tools: list
    attempts: int = 1
    last_is_meta: bool = False
    # response 侧（after hook 填充）
    finish_reason: str = ""
    parts_kinds: list = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0


# 主循环在每轮 agent.iter() 之前清空它
api_call_log: list[ApiCall] = []

hooks = Hooks()


def _scan_task_turn_counters(messages) -> tuple[int, int]:
    """逆序数模型回复，分别计算距上次任务写操作、任务提醒的回复数。"""
    turns = 0
    since_write = since_reminder = None
    for msg in reversed(messages):
        if isinstance(msg, ModelResponse):
            if session.is_synthetic_response(msg):
                continue
            if since_write is None and any(
                isinstance(p, ToolCallPart) and p.tool_name in _TASK_MANAGEMENT_TOOLS for p in msg.parts
            ):
                since_write = turns
            turns += 1
        elif since_reminder is None:
            # SDK 可能将提醒并入上一条请求，合并后仍能从独立的 part 识别它。
            for i, part in enumerate(msg.parts):
                if (
                    isinstance(part, UserPromptPart) and isinstance(part.content, str)
                    and (i > 0 or (msg.metadata or {}).get("is_meta"))
                    and part.content.startswith(f"<system-reminder>\n{TASK_REMINDER_PREFIX}")
                ):
                    since_reminder = turns
                    break
        if since_write is not None and since_reminder is not None:
            break
    return (
        turns if since_write is None else since_write,
        turns if since_reminder is None else since_reminder,
    )


def _build_task_reminder(ctx, messages) -> str | None:
    if permissions.state.mode == permissions.PLAN:
        return None
    since_write, since_reminder = _scan_task_turn_counters(messages)
    if since_write < TASK_REMINDER_TURNS_SINCE_WRITE or since_reminder < TASK_REMINDER_TURNS_BETWEEN:
        return None
    return build_task_reminder_text(ctx.deps.tasks_store)


@hooks.on.before_model_request
async def _inject_reminders(ctx, request_context):
    """先注入，再由 _record_request 记录。一次模型请求的网络重试复用同一条提醒。"""
    file_text = await to_thread(build_reminder_text, ctx.deps.read_file_state)
    plan_text = plan_mode.build_plan_reminder(request_context.messages, ctx.deps.plan_file)
    task_text = _build_task_reminder(ctx, request_context.messages)
    job_text = build_job_notifications(ctx.deps.collect_job_notifications())
    # 召回按用户输入做一次。工具执行后再次请求模型时，历史里已有这些记忆。
    appended = ctx.deps.pending_memories
    ctx.deps.pending_memories = []
    for text in (plan_text, file_text, task_text, job_text):
        if text:
            appended.append(ModelRequest(parts=[UserPromptPart(text)], metadata={"is_meta": True}))
            preview = text if len(text) <= 250 else text[:250] + "…"
            print_step("[dim]◇ system[/]", f"[dim]{escape(preview)}[/]")
    if appended:
        # 当前请求和持久化历史各加一次。SDK 会镜像原列表的 append，因此先构造新列表。
        request_context.messages = [*request_context.messages, *appended]
        ctx.messages.extend(appended)
    return request_context


hooks.on.before_model_request(bound_request)


@hooks.on.before_model_request
async def _save_cache_safe_params(ctx, request_context):
    """模型已选好，动态指令和工具已展开。分支只读本轮快照，不重新计算这些内容。"""
    ctx.deps.cache_safe_params = CacheSafeParams(
        request_context.model,
        request_context.model_settings,
        request_context.model_request_parameters,
    )
    return request_context


@hooks.on.before_model_request
async def _record_request(ctx, request_context):
    """
    每次发起 model 调用之前，创建一条 ApiCall 记录。
    """
    msgs = list(request_context.messages)
    last_part = msgs[-1].parts[-1] if msgs and msgs[-1].parts else None
    try:
        tool_names = [t.name for t in request_context.model_request_parameters.function_tools]
    except AttributeError:
        tool_names = []
    api_call_log.append(ApiCall(
        model=request_context.model.model_name,
        messages_count=len(msgs),
        last_part=last_part,
        last_is_meta=bool(msgs and (msgs[-1].metadata or {}).get("is_meta")),
        tools=tool_names,
    ))
    return request_context


@hooks.on.after_model_request
async def _record_response(ctx, *, request_context, response):
    """
    每次 model 调用返回后，填充上面这条 ApiCall 的 response 字段。
    """
    if api_call_log:
        call = api_call_log[-1]
        call.attempts = request_context.attempt
        call.finish_reason = str(response.finish_reason) if response.finish_reason else "unknown"
        call.parts_kinds = [p.part_kind for p in response.parts]
        call.input_tokens = response.usage.input_tokens
        call.output_tokens = response.usage.output_tokens
    return response


@hooks.on.model_request_error
async def _retry_on_error(ctx, *, request_context, error):
    """让框架重试当前请求。每次 attempt 从 1 起算，已开始的流不能重放。"""
    attempt = request_context.attempt
    delay = retry_delay(error, attempt)
    if delay is None:
        raise error
    console.print(f"⟳ {explain(error)}，{delay:.2g} 秒后重试 ({attempt}/{MAX_RETRIES})", style="yellow")
    await sleep(delay)
    raise RetryModelRequest() from error


@hooks.on.tool_execute
async def _check_permission(ctx, *, call, tool_def, args, handler):
    """参数校验完成后检查权限，只有调用 handler 才会实际执行工具。"""
    guard = getattr(ctx.deps, "guard", None)
    if guard:
        guard.entering(call.tool_name, args)
    result = await _authorize(ctx, call=call, args=args, handler=handler)
    if guard:
        guard.completed(result)
    return result


async def _authorize(ctx, *, call, args, handler):
    name = call.tool_name
    plan_file = ctx.deps.plan_file
    if getattr(ctx.deps, "plan_cancelled", False) or (plan_file and plan_mode.paused(plan_file)):
        return ToolReturn("用户已取消本轮审批，请停止并等待用户的下一条消息。", metadata={"denied": True})
    if name in permissions.EDIT_TOOLS and getattr(ctx.deps, "job_registry", None):
        changes = args.get("files", []) if name == "commit_edits" else [args]
        for job in ctx.deps.job_registry.running():
            if not job.write_scope:
                continue
            if any(Path(item["path"]).resolve().is_relative_to(folder)
                   for item in changes for folder in job.write_scope):
                return ToolReturn(f"此路径正在由子任务 {job.id} 处理，暂不重复写入。", metadata={"denied": True})
    decision = permissions.compute_decision(name, args, plan_file)
    # 只有本地规则要求审批的调用，才会在 auto 模式下多发一次审查请求。
    if (decision == "ask" and permissions.state.mode == permissions.AUTO
            and not permissions.requires_manual(name, args, plan_file)):
        print_step("[blue]◆ auto_check[/]", f"正在审查 {name}…")
        verdict = await classifier.classify(
            ctx.messages, name, args, model=ctx.model, tool_call_id=call.tool_call_id
        )
        reason = verdict["reason"]
        if permissions.state.mode != permissions.AUTO or permissions.requires_manual(name, args, plan_file):
            # 等待模型期间可按 Shift+Tab。旧的审查结论不能代替新模式的授权。
            decision = permissions.compute_decision(name, args, plan_file)
        elif verdict.get("error"):
            print_step("[yellow]⚠ auto_check[/]", escape(reason))
            # 审查服务不可用，继续走下面的人工审批。
        elif verdict["should_block"]:
            print_step("[red]✘ auto_check[/]", f"拦截：{escape(reason)}")
            return ToolReturn(
                f"安全检查拦截了这次 {name} 调用，没有执行。拦截理由：{reason}。"
                "请停止操作，向用户说明情况，等待下一步指示。",
                metadata={"auto_blocked": True},
            )
        else:
            print_step("[blue]✔ auto_check[/]", f"放行：{escape(reason)}")
            decision = "allow"

    if decision == "allow":
        return await handler(args)
    if decision == "deny":
        return ToolReturn(
            permissions.denial_message(name, args, plan_file),
            metadata={"denied": True},
        )
    choice = await permissions.prompt_approval(name, args)
    if permissions.compute_decision(name, args, plan_file) == "deny":
        return ToolReturn(f"已切换到 plan 模式，未执行 {name}。", metadata={"denied": True})
    if choice == "always" and permissions.state.mode != permissions.PLAN:
        permissions.grant(name, args)
    if choice in ("once", "always"):
        return await handler(args)

    # 拒绝也要给模型返回对应的工具结果，避免它当作参数错误重试。
    return ToolReturn(
        f"用户拒绝了对 {name} 的调用，这次调用没有执行。请停止操作，等待用户下一步指示。",
        metadata={"denied": True},
    )


@hooks.on.tool_execute_error
async def _handle_tool_error(ctx, *, call, tool_def, args, error):
    """将意外工具错误反馈给模型，保留框架对重试次数等限制的处理。"""
    if isinstance(error, AgentRunError):
        raise error
    guard = getattr(getattr(ctx, "deps", None), "guard", None)
    if guard:
        guard.failed += 1
    # MCP 客户端的异常正文可能带有连接凭据，不回显给终端或模型。
    message = f"工具 {call.tool_name} 执行出错：{type(error).__name__}"
    if not call.tool_name.startswith("mcp__"):
        message += f": {redact(str(error))}"
    console.print(f"✗ {message}", style="bold red", markup=False)
    return message
