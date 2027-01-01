"""临时追问仅发送一次模型请求。主 Agent 的消息、用量、工具循环都不受影响。"""
from pydantic_ai.direct import model_request
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart

from agent.context_budget import estimate, fit
from agent.deps import CacheSafeParams
from agent.resilience import retry_request
from fork import close_pending_tool_calls
from settings import context_window, env_int

STILL_RUNNING = "[还没有结果：这个调用还在主对话里执行]"
BTW_REMINDER = (
    "<system-reminder>这是用户的临时提问，主 Agent 仍独立工作。"
    "只根据对话里已有的信息直接回答这一问。你无法执行任何工具，不要模拟调用或代替主 Agent 执行任务。"
    "如果需要读取新文件或执行命令，请说明临时提问无法查证，建议回到主对话提问。"
    "只回复一次，不要承诺后续操作。</system-reminder>"
)


def _recent(exchanges: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """按完整问答对取最近几轮，超出总字符预算时不切断问题和答案。"""
    remaining = env_int("BTW_HISTORY_CHARS", 16000)
    selected = []
    for question, answer in reversed(exchanges[-env_int("BTW_HISTORY_TURNS", 8):]):
        remaining -= len(question) + len(answer)
        if remaining < 0:
            break
        selected.append((question, answer))
    return selected[::-1]


async def ask_side_question(
    question: str, messages: list[ModelMessage], exchanges: list[tuple[str, str]],
    saved: CacheSafeParams,
) -> str:
    """本会话之前成功的临时问答放在主对话副本后面，供用户连续追问。"""
    history = close_pending_tool_calls(messages, lambda call: STILL_RUNNING)
    for previous_question, previous_answer in _recent(exchanges):
        history.append(ModelRequest(parts=[UserPromptPart(previous_question)]))
        history.append(ModelResponse(parts=[TextPart(previous_answer)]))
    history.append(ModelRequest(parts=[UserPromptPart(f"{BTW_REMINDER}\n\n{question}")]))

    # 复用工具定义以保持请求前缀稳定。direct API 只拿响应，不调度模型返回的工具。
    params = saved.request_parameters
    tools = [(tool.name, tool.description, tool.parameters_json_schema) for tool in params.function_tools]
    history = fit(
        history, context_window(saved.model.model_name),
        overhead=estimate(tools) + estimate(getattr(params, "instructions", None)),
    )
    response = await retry_request(
        model_request, saved.model, history,
        model_settings=saved.model_settings,
        model_request_parameters=saved.request_parameters,
    )
    if response.text and response.text.strip():
        exchanges[:] = _recent([*exchanges, (question, response.text)])
        return response.text
    if response.tool_calls:
        return f"模型请求调用 {response.tool_calls[0].tool_name}，临时提问不会执行工具。请在主对话中提问。"
    return "模型没有给出回答。"
