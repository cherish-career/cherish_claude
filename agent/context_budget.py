"""对请求副本压缩。磁盘历史、工具配对、真实用户输入和审批凭据始终保留。"""
from dataclasses import replace
from hashlib import sha256

from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import BinaryContent

import images
from settings import context_window, env_int


def estimate(value) -> int:
    if isinstance(value, str):
        # 离线估计，给非 ASCII 文本和代码多留余量，避免加载远程词表。
        return (len(value.encode("utf-8")) + 1) // 2
    if isinstance(value, BinaryContent):
        return 2048
    if isinstance(value, (tuple, list)):
        return sum(estimate(item) for item in value)
    if value is None:
        return 0
    return estimate(str(value))


def part_size(part):
    return 8 + estimate(getattr(part, "content", "")) + estimate(getattr(part, "args", ""))


def fit(messages, window: int, *, overhead=0, reads=None, reserve=None):
    """按工具输出、旧回复的顺序缩减。超预算仍装不下时在发送前终止。"""
    rows = images.deduplicate(messages)
    if reserve is None:
        reserve = min(env_int("OUTPUT_RESERVE", 8192), window // 4)
    remaining = window - overhead - reserve
    seen = set()
    paths = {}
    replaceable = []
    for row in rows:
        for part in row.parts:
            if part.part_kind == "tool-call" and part.tool_name == "read_file":
                try:
                    paths[part.tool_call_id] = part.args_as_dict().get("path")
                except (ValueError, TypeError):
                    pass

    for i in reversed(range(len(rows))):
        row = rows[i]
        parts = list(row.parts)
        for j, part in enumerate(parts):
            text = getattr(part, "content", None)
            if (part.part_kind == "tool-return" and part.tool_name not in
                    {"ask_user_question", "enter_plan_mode", "exit_plan_mode"}):
                if isinstance(text, str) and len(text) > 500:
                    key = (part.tool_name, str(paths.get(part.tool_call_id)), sha256(text.encode()).digest())
                    if key in seen:
                        parts[j] = replace(part, content="[相同工具输出已保留在后续消息中]")
                    else:
                        seen.add(key)
                        replaceable.append((0, i, j))
                elif part_size(part) > 500:
                    replaceable.append((0, i, j))
            elif (part.part_kind == "text" and not (row.metadata or {}).get("is_meta")
                  and isinstance(text, str) and len(text) > 1200):
                replaceable.append((1, i, j))
            remaining -= part_size(parts[j])
        rows[i] = replace(row, parts=parts)

    if remaining >= 0:
        return rows
    for _, i, j in sorted(replaceable):
        p = rows[i].parts[j]
        text = p.content
        excerpt = text[:160] if isinstance(text, str) else ""
        reduced = replace(p, content=excerpt + "\n[本轮上下文压缩，必要时重新读取原文]")
        remaining += part_size(p) - part_size(reduced)
        rows[i].parts[j] = reduced
        if p.part_kind == "tool-return" and reads is not None:
            path = paths.get(p.tool_call_id)
            if isinstance(path, str) and path:
                reads.forget(path)
        if remaining >= 0:
            return rows
    raise UsageLimitExceeded("当前请求超过上下文预算，请缩小附件、输入或执行 /compact。")


async def bound_request(ctx, request_context):
    params = request_context.model_request_parameters
    tools = [(tool.name, tool.description, tool.parameters_json_schema) for tool in params.function_tools]
    instructions = getattr(params, "instructions", None) or [
        m.instructions for m in request_context.messages if getattr(m, "instructions", None)
    ]
    overhead = estimate(tools) + estimate(instructions)
    request_context.messages = fit(
        request_context.messages, context_window(request_context.model),
        overhead=overhead, reads=ctx.deps.read_file_state,
    )
    return request_context
