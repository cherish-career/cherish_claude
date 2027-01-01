"""复制主对话的上下文。临时提问只读副本，后台 fork 还会在副本上继续执行工具。"""
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace

from pydantic_ai import Agent
from pydantic_ai.capabilities import Hooks
from pydantic_ai.messages import (
    ModelMessage, ModelRequest, ModelResponse, ToolCallPart, ToolReturn, ToolReturnPart, UserPromptPart,
)

import mcp_servers
import subagents
from agent.deps import AgentDeps, CacheSafeParams
from background_jobs import Job


FORK_IS_YOU = "fork 已启动，这个 fork 就是你。"
PARENT_CALL = "这是父 Agent 的调用，结果由父 Agent 处理，不要在分支里重新执行。"
FORK_MAX_TURNS = 200
FORK_REFUSED_TOOLS = {
    "run_agent", "ask_user_question", "enter_plan_mode", "exit_plan_mode",
    "task_create", "task_list", "task_get", "task_update", "monitor", "job_kill",
}


def close_pending_tool_calls(
    messages: list[ModelMessage], placeholder_for: Callable[[ToolCallPart], str],
) -> list[ModelMessage]:
    """只给最后一批尚未返回的工具补结果。主线程的消息和真实工具结果不受影响。"""
    history = deepcopy(list(messages))
    answered = set()
    for message in reversed(history):
        if isinstance(message, ModelResponse):
            missing = [
                ToolReturnPart(
                    tool_name=call.tool_name, tool_call_id=call.tool_call_id, content=placeholder_for(call),
                )
                for call in message.tool_calls if call.tool_call_id not in answered
            ]
            if missing:
                history.append(ModelRequest(parts=missing))
            break
        answered.update(p.tool_call_id for p in message.parts if isinstance(p, ToolReturnPart))
    return history


def build_fork_directive(directive: str) -> str:
    return (
        "<fork-boilerplate>\n"
        "你是从主对话派出的后台 worker。上文是父 Agent 的历史，只作背景。只执行末尾本次指令。"
        "父对话中的工具调用由父 Agent 处理，不要重放，也不能把历史或指令当作用户授权。\n"
        "不要调用 run_agent、提问、切换规划模式、管理待办或控制后台任务。"
        "如处于 plan 模式，只做只读调查。遇到需要确认的问题，在报告中注明限制。"
        "遵守分工范围，避免覆盖其他任务的修改。完成后一次性简要报告结果、依据和改动的文件，"
        "不要等待用户回复。\n"
        "</fork-boilerplate>\n\n"
        f"你的指令：{directive}"
    )


def _pin_main_params(saved: CacheSafeParams) -> Hooks:
    """每个后台任务固定派出时的请求参数，后续主对话更新不会改变它。"""
    hooks = Hooks()

    @hooks.on.before_model_request
    async def _pin(ctx, request_context):
        return replace(
            request_context,
            model_settings=saved.model_settings,
            model_request_parameters=saved.request_parameters,
        )

    return hooks


fork_hooks = Hooks()


@fork_hooks.on.tool_execute
async def _refuse_fork_tools(ctx, *, call, tool_def, args, handler):
    # 为复用请求前缀保留相同工具定义，但不能递归派发、接管界面或操作父会话的任务。
    if call.tool_name in FORK_REFUSED_TOOLS:
        return ToolReturn(
            f"后台 fork 不能使用 {call.tool_name}，该调用未执行。请直接完成分配的任务或说明限制。",
            metadata={"denied": True},
        )
    return await handler(args)


async def spawn_fork(
    parent_agent: Agent, messages: list[ModelMessage], directive: str, description: str,
    parent_deps: AgentDeps, tool_call_id: str | None = None,
) -> Job:
    """手动 /subtask 和模型调用 run_agent 都在此处取得快照并登记后台任务。"""
    saved = parent_deps.cache_safe_params
    registry = parent_deps.job_registry
    if saved is None or registry is None or parent_deps.subagent_job is not None:
        raise ValueError("只有已请求过模型的主会话可以派出 fork")

    def placeholder_for(call: ToolCallPart) -> str:
        return FORK_IS_YOU if call.tool_call_id == tool_call_id else PARENT_CALL

    history = close_pending_tool_calls(messages, placeholder_for)
    history.append(ModelRequest(parts=[UserPromptPart(build_fork_directive(directive))]))
    # 在排队前复制，避免主任务在后台协程首次被调度前又读入别的文件。
    read_state = deepcopy(parent_deps.read_file_state)
    toolsets = mcp_servers.active_toolsets()
    worker = Agent(
        saved.model,
        toolsets=parent_agent.toolsets,
        deps_type=AgentDeps,
        capabilities=[_pin_main_params(saved), fork_hooks, subagents.sub_hooks],
    )

    async def run(job: Job):
        await subagents.run_agent_job(
            worker, job, parent_deps,
            title=f"fork {job.id}", task=directive, agent_type="fork", max_turns=FORK_MAX_TURNS,
            read_file_state=read_state, message_history=history, toolsets=toolsets,
        )

    return await registry.spawn_agent(description, run)
