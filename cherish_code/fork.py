"""
fork：把主对话的上下文原样复制一份，在独立的分支上继续跑。/btw 和 fork agent 都建在它上面。

fork 出去的请求要命中主对话已经建好的缓存，请求前缀必须和主对话逐字节一致：
system prompt、工具列表和对话历史都原样复用，只在末尾追加新内容。
"""

import copy
import dataclasses
from collections.abc import Callable

from pydantic_ai import Agent
from pydantic_ai.capabilities import Hooks
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from cherish_code import mcp_servers, subagents
from cherish_code.agent.deps import AgentDeps
from cherish_code.agent.hooks import CacheSafeParams, cache_safe_params
from cherish_code.background_jobs import Job

# 给父 agent 最后一条回复里的工具调用补占位结果：派出这个 fork 的调用填 FORK_IS_YOU，其余填 PARENT_CALL
FORK_IS_YOU = "fork 已启动，这个 fork 就是你。"
PARENT_CALL = "这是父 agent 的调用，不是你的。它可能还没有执行，结果归父 agent。"

# 这些工具要和用户或主对话交互，后台的 fork 用不了。它们留在工具列表里保证缓存命中，执行时一律拒绝
FORK_REFUSED_TOOLS = {
    "ask_user_question",
    "enter_plan_mode",
    "exit_plan_mode",
    "task_create",
    "task_list",
    "task_get",
    "task_update",
    "monitor",
    "job_kill",
}

# fork worker 最多发 200 次请求，到了就停下，交回已有的输出
FORK_MAX_TURNS = 200


def close_pending_tool_calls(messages: list, placeholder_for: Callable[[ToolCallPart], str]) -> list:
    """
    历史的最后一条如果是带工具调用的模型回复，给每个调用补一条占位结果再返回。
    placeholder_for 接收一个工具调用，返回这个调用的占位文字。
    发给模型的请求里，每个工具调用后面都必须跟着它的结果，否则整个请求会被 API 拒绝。
    """
    # 复制一份，不改动主对话的历史
    messages = list(messages)
    last = messages[-1] if messages else None
    # 最后一条回复里的工具调用还没有结果
    if isinstance(last, ModelResponse) and last.tool_calls:
        placeholders = []
        for call in last.tool_calls:
            placeholders.append(
                ToolReturnPart(
                    tool_name=call.tool_name,
                    content=placeholder_for(call),
                    tool_call_id=call.tool_call_id,
                )
            )
        messages.append(ModelRequest(parts=placeholders))
    return messages


def build_fork_directive(directive: str) -> str:
    # 追加在 fork 历史末尾的那条消息：先讲清它是 worker 不是主 agent，再给出具体指令
    return (
        "<fork-boilerplate>\n"
        "你是 fork 出来的 worker。上面的对话是父 agent 的历史，只供你参考，不是你当前的处境，你也不是那个 agent 的延续。"
        "执行完下面这一条指令就结束。\n"
        "\n"
        "硬性规则：\n"
        "- 不要用 run_agent 派出任何 agent。「多用 fork」的建议是给父 agent 的，你就是 fork，直接动手执行。\n"
        "- 只汇报一次就结束：不要追问，不要提议下一步，也不要等用户回复。\n"
        "\n"
        "建议（你的指令可以覆盖其中任何一条）：\n"
        "- 不要越出指令的范围。相邻的工作可能有别的 fork 在做，发现范围外的问题，用一句话提一下就继续。\n"
        "- 报告第一行用一句话复述你的任务，方便父 agent 一眼看出有没有跑偏。\n"
        "- 简洁：答案需要多短就写多短。纯文本，不要开场白，也不要评论自己的做法。\n"
        "- 如果改了文件，在报告里列出改动的文件路径。\n"
        "</fork-boilerplate>\n"
        "\n"
        f"你的指令：{directive}"
    )


def _pin_main_params(saved: CacheSafeParams) -> Hooks:
    """
    fork 每次请求前，把 system prompt、工具定义和模型设置换成派出时存下的那份，对话历史不动。
    """
    hooks = Hooks()

    @hooks.on.before_model_request
    async def _pin(ctx, request_context):
        return dataclasses.replace(
            request_context,
            model_settings=saved.model_settings,
            model_request_parameters=saved.request_parameters,
        )

    return hooks


fork_hooks = Hooks()


@fork_hooks.on.tool_execute
async def _refuse_fork_tools(ctx, *, call, tool_def, args, handler):
    if call.tool_name == "run_agent":
        return "fork 里不能再派 agent，请直接用工具完成任务。"
    if call.tool_name in FORK_REFUSED_TOOLS:
        return f"fork worker 在后台运行，不能使用 {call.tool_name}，请只用读写文件和执行命令完成任务。"
    # 其余工具交给下一层，也就是 sub agent 的权限关卡
    return await handler(args)


async def spawn_fork(
    parent_agent: Agent,
    messages: list,
    directive: str,
    description: str,
    parent_deps: AgentDeps,
    tool_call_id: str | None = None,
) -> Job:
    """
    从主对话 fork 出一个后台 worker：复用主对话的 system prompt、工具列表和完整历史，末尾追加指令。
    tool_call_id 是派出这个 fork 的 run_agent 调用，用户用 /subtask 手动派出时为 None。
    返回它所在的 agent 型 job，跑完后报告会随 <task-notification> 送回主对话。
    """
    # 派出这一刻的参数快照，主对话之后再发请求也不影响这个 fork
    saved = dataclasses.replace(cache_safe_params)
    fork_agent = Agent(
        saved.model,
        # 挂上父 agent 的同一套工具，fork 调用时才执行得了；发给模型的工具定义由 _pin_main_params 换成主对话的
        toolsets=parent_agent.toolsets,
        deps_type=AgentDeps,
        # 排在前面的 hooks 包在外层：先过 fork 的工具拦截，再走 sub agent 的权限审批、重试和 job 通知
        capabilities=[_pin_main_params(saved), fork_hooks, subagents.sub_hooks],
    )

    def placeholder_for(call: ToolCallPart) -> str:
        if call.tool_call_id == tool_call_id:
            return FORK_IS_YOU
        return PARENT_CALL

    history = close_pending_tool_calls(messages, placeholder_for)
    history.append(ModelRequest(parts=[UserPromptPart(content=build_fork_directive(directive))]))

    return await parent_deps.job_registry.spawn_agent(
        description,
        lambda job: subagents.run_agent_job(
            fork_agent,
            job,
            parent_deps,
            title=f"fork {job.id}",
            task=directive,
            agent_type="fork",
            max_turns=FORK_MAX_TURNS,
            # fork 继承了父 agent 读文件的记录，读过的文件不必重读就能直接编辑
            read_file_state=copy.deepcopy(parent_deps.read_file_state),
            message_history=history,
            # MCP 工具同理，挂上才执行得了
            toolsets=mcp_servers.active_toolsets(),
        ),
    )
