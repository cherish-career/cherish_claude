"""
挂在 Agent 上的 hooks：
1. API 调用元数据记录（/api-detail 命令用）
2. reminder 注入（每次 model 请求前，把 plan 模式提醒、过期文件提醒、task 提醒和后台 job 通知追加进 messages）
3. 请求失败时按 1、2、4 秒退避重试（model_request_error）
4. 工具执行异常的兜底处理（on_tool_execute_error）
5. 保存主对话最近一次请求的参数，fork 出去的请求原样复用
"""

import dataclasses
from asyncio import sleep
from dataclasses import dataclass, field
from typing import Any

from pydantic_ai.capabilities import Hooks
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, RetryModelRequest
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.settings import ModelSettings

from cherish_code import classifier, permissions, plan_mode
from cherish_code.ui.render import console, print_step, print_system_text

from .reminders import build_job_notifications, build_reminder_text, build_task_reminder_text

MAX_RETRIES = 3

# task_reminder 触发阈值
# 距上次 task_create / task_update 调用 >= 这么多轮才考虑提醒
TASK_REMINDER_TURNS_SINCE_WRITE = 6
# 距上次 task_reminder 注入 >= 这么多轮，避免连续刷屏
TASK_REMINDER_TURNS_BETWEEN = 4

# 哪些工具算"task 管理动作"——调过它们就重置 since_write 计数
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
    # response 侧（after hook 填充）
    finish_reason: str = ""
    parts_kinds: list = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0


# 主循环在每轮 agent.iter() 之前清空它
api_call_log: list[ApiCall] = []

hooks = Hooks()


# ---------- API 调用记录 ----------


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
    api_call_log.append(
        ApiCall(
            model=request_context.model.model_name,
            messages_count=len(msgs),
            last_part=last_part,
            tools=tool_names,
        )
    )
    return request_context


@hooks.on.after_model_request
async def _record_response(ctx, *, request_context, response):
    """
    每次 model 调用返回后，填充上面这条 ApiCall 的 response 字段。
    """
    if api_call_log:
        call = api_call_log[-1]
        call.finish_reason = str(response.finish_reason) if response.finish_reason else "unknown"
        call.parts_kinds = [p.part_kind for p in response.parts]
        call.input_tokens = response.usage.input_tokens
        call.output_tokens = response.usage.output_tokens
    return response


# ---------- 保存请求参数 ----------


@dataclass
class CacheSafeParams:
    """
    主对话最近一次请求的参数：模型、模型设置、system prompt 和工具定义。
    fork 出去的请求原样复用它们，请求前缀才能和主对话逐字节一致，命中主对话已经建好的缓存。
    """

    # 主 agent 发第一次请求前都是 None
    model: Model | None = None
    model_settings: ModelSettings | None = None

    # 渲染好的 system prompt 和工具定义，大致长这样：
    # ModelRequestParameters(
    #     instruction_parts=[
    #         InstructionPart(content="你是一个编程助手……"),
    #         InstructionPart(content="下面是一些环境信息……", dynamic=True),
    #     ],
    #     function_tools=[ToolDefinition(name="read_file", parameters_json_schema={...}), ...],
    # )
    request_parameters: ModelRequestParameters | None = None


cache_safe_params = CacheSafeParams()


# 只挂在主 agent 上，每次请求前都覆盖成这次请求的参数
@hooks.on.before_model_request
async def _save_cache_safe_params(ctx, request_context):
    cache_safe_params.model = request_context.model
    cache_safe_params.model_settings = request_context.model_settings
    cache_safe_params.request_parameters = request_context.model_request_parameters
    return request_context


# ---------- system-reminder 注入 ----------


def _scan_task_turn_counters(messages) -> tuple[int, int]:
    """
    一次反向扫描历史，同时算出 (距上次 task 管理工具多少轮, 距上次 task_reminder 多少轮)。两个结果都拿到就早退，避免长 history 下扫两遍。
    """
    since_mgmt = 0
    since_reminder = 0
    found_mgmt = False
    found_reminder = False
    for msg in reversed(messages):
        if isinstance(msg, ModelResponse):
            if not found_mgmt:
                for part in msg.parts:
                    if isinstance(part, ToolCallPart) and part.tool_name in _TASK_MANAGEMENT_TOOLS:
                        found_mgmt = True
                        break
                if not found_mgmt:
                    since_mgmt += 1
            if not found_reminder:
                since_reminder += 1
        elif isinstance(msg, ModelRequest) and not found_reminder:
            for part in msg.parts:
                if (
                    isinstance(part, UserPromptPart)
                    and isinstance(part.content, str)
                    and _REMINDER_SENTINELS["task"] in part.content
                ):
                    found_reminder = True
                    break
        if found_mgmt and found_reminder:
            break
    return since_mgmt, since_reminder


def _build_plan_reminder(ctx, messages) -> str | None:
    return plan_mode.build_plan_reminder(messages, ctx.deps.plan_file)


def _build_file_reminder(ctx, messages) -> str | None:
    # 单次扫描的 readFileState 变更检测；只看 state，不看 messages
    return build_reminder_text(ctx.deps.read_file_state)


def _build_task_reminder(ctx, messages) -> str | None:
    # task reminder 的两道阈值都过了才发：沉默够久 + 上次提醒也够久了
    since_mgmt, since_reminder = _scan_task_turn_counters(messages)
    if since_mgmt < TASK_REMINDER_TURNS_SINCE_WRITE:
        return None
    if since_reminder < TASK_REMINDER_TURNS_BETWEEN:
        return None
    return build_task_reminder_text(ctx.deps.tasks_store)


def _build_job_reminder(ctx, messages) -> str | None:
    # turn 进行中完成的后台 job、以及 monitor 期间攒下的事件，都在下一次 model 请求前顺路通知
    return build_job_notifications(ctx.deps.job_registry)


# 注册要在 before_model_request 触发的 reminder builder：每条 (sentinel, builder)，sentinel 仅用于回扫识别（task reminder 复用）
_REMINDER_SENTINELS = {
    # task reminder 的识别串就是它正文里 builder 必定带的那句话，不再单独嵌一个 marker
    "task": "task 工具最近没有被使用",
}
_REMINDER_BUILDERS = (
    _build_plan_reminder,
    _build_file_reminder,
    _build_task_reminder,
    _build_job_reminder,
)


@hooks.on.before_model_request
async def _inject_reminders(ctx, request_context):
    """
    依次跑每个注册过的 reminder builder：返回非 None 的就拼到 request_context.messages 末尾。当前四条：plan 模式提醒（看历史 + 当前模式）+ 过期文件提醒（看 readFileState）+ task 提醒（看 turn 计数 + tasks_store）+ job 通知，包含完成通知和 monitor 事件（看 job_registry）。要再加新 reminder 时只需多写一个 builder，不必再复制一次 hook 框架。
    """
    messages = list(request_context.messages)
    appended = []
    for builder in _REMINDER_BUILDERS:
        text = builder(ctx, messages + appended)
        if text is None:
            continue
        # is_meta 标记系统注入的消息，/resume 回放时跳过
        appended.append(ModelRequest(parts=[UserPromptPart(content=text)], metadata={"is_meta": True}))
        print_system_text(text)
    if not appended:
        return request_context
    # 同时追加进对话历史
    ctx.messages.extend(appended)
    return dataclasses.replace(request_context, messages=messages + appended)


# ---------- API 请求重试 ----------


@hooks.on.model_request_error
async def _retry_on_error(ctx, *, request_context, error):
    """主对话和子任务共享退避策略。每次重试只重新发送当前模型请求。"""
    if isinstance(error, ModelHTTPError):
        if error.status_code < 500:
            raise error
        reason = f"HTTP {error.status_code}"
    elif isinstance(error, ModelAPIError):
        reason = "网络连接失败"
    else:
        raise error

    # Pydantic AI 2.81 的 wrap handler 只能调用一次。attempt 从 1 开始。
    attempt = request_context.attempt
    if attempt > MAX_RETRIES:
        console.print(f"[bold red]✗ {reason}，重试 {MAX_RETRIES} 次后仍失败[/]")
        raise error
    wait = 2 ** (attempt - 1)
    console.print(f"[bold yellow]⟳ {reason}，{wait}s 后重试 ({attempt}/{MAX_RETRIES})...[/]")
    await sleep(wait)
    raise RetryModelRequest() from error


# ---------- 工具调用权限检查 ----------


@hooks.on.tool_execute
async def _check_permission(ctx, *, call, tool_def, args, handler):
    """
    工具执行前的权限关卡。allow 就调用 handler 真正执行；
    ask 就弹审批列表；deny 则把拒绝原因当作工具结果回填，让模型自行纠正。
    auto 模式下，ask 不直接弹窗，先交给 LLM classifier 判定。
    """
    decision = permissions.compute_decision(call.tool_name, args, ctx.deps.plan_file)
    if decision == "allow":
        # 放行，handler(args) 才是真正执行工具的那一步
        return await handler(args)
    if decision == "deny":
        # plan 模式下写了 plan 文件以外的文件：不执行，把规则和 plan 文件位置告诉模型
        return f"当前处于 plan 模式，除了 plan 文件（{ctx.deps.plan_file}）不能修改任何文件，这次 {call.tool_name} 调用没有执行。请继续只读地探索，把方案写进 plan 文件。"

    # decision == "ask" 且当前是 auto 模式：让 classifier 替用户做决定
    if permissions.state.mode == permissions.AUTO:
        # 审查过程对齐成和 thinking、tool_call 一样的「图标 + 标签独占一行、内容换行」格式，用蓝色让用户一眼看到 classifier 在工作
        print_step("[blue]◆ auto_check[/]", f"[blue dim]正在请 LLM 审查 {call.tool_name}...[/]")
        verdict = await classifier.classify(ctx.messages, call.tool_name, args)

        if verdict.get("error"):
            # classifier 自己出错，回退到下面的人工审批弹窗，不能因为审查失败就放行
            print_step("[yellow]⚠ auto_check[/]", f"[yellow]{verdict['reason']}[/]")
        elif not verdict["should_block"]:
            # classifier 判定安全，放行执行，并把理由打出来让用户随时能审计；标签用 ✔ 表示放行
            print_step("[blue]✔ auto_check[/]", f"[blue dim]放行：{verdict['reason']}[/]")
            return await handler(args)
        else:
            # classifier 判定危险：和人工拒绝一样回填给模型，多带上一句拦截理由；标签用 ✘ 表示拦截
            print_step("[red]✘ auto_check[/]", f"[red]拦截：{verdict['reason']}[/]")
            return (
                f"安全检查拦截了这次 {call.tool_name} 调用，没有执行。拦截理由：{verdict['reason']}。"
                "不要尝试绕过拦截，请停下来向用户说明情况，由用户决定接下来怎么做。"
            )

    # default / acceptEdits 模式的 ask，或 auto 模式下 classifier 出错的回退：弹审批让用户决定
    choice = await permissions.prompt_approval(call.tool_name, args)
    if choice == "once":
        return await handler(args)
    if choice == "always":
        # 记进会话白名单，本会话内这个工具不再询问
        permissions.state.session_allowed.add(call.tool_name)
        return await handler(args)

    # 拒绝：不执行工具，把拒绝原因回填给模型，让它停下来等用户发话，而不是自作主张绕过去
    return f"用户拒绝了对 {call.tool_name} 的调用，这次调用没有执行。请停下手上的事，等用户告诉你接下来该怎么做。"


# ---------- 工具执行异常兜底 ----------


@hooks.on.tool_execute_error
async def _handle_tool_error(ctx, *, call, tool_def, args, error):
    """
    工具函数抛出未捕获异常时，不让进程崩溃，
    而是把错误信息作为 tool result 返回给模型，让它自行纠正。
    """
    console.print(f"[bold red]✗ 工具 {call.tool_name} 出错：{error}[/]")
    return f"工具执行出错：{type(error).__name__}: {error}"
