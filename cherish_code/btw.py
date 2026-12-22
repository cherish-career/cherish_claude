"""
/btw 临时提问：fork 一份主对话的上下文，单独请求一次模型，回答只显示给用户，不写回主对话。
主 agent 正在干活时也能提问，它的工作不受影响。
"""

from pydantic_ai.direct import model_request
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

from cherish_code.agent.hooks import cache_safe_params
from cherish_code.fork import close_pending_tool_calls

# 主 agent 还在执行的工具调用没有结果，fork 时先补上这句占位
STILL_RUNNING = "[还没有结果：这个调用还在主对话里执行]"

BTW_REMINDER = (
    "<system-reminder>这是用户的一个临时提问，你必须在这一次回复里直接回答。\n"
    "\n"
    "背景：\n"
    "- 你是为了回答这一个问题临时派出的轻量 agent\n"
    "- 主 agent 没有被打断，它还在后台独立工作\n"
    "- 你和它共享对话上下文，但你是一个完全独立的实例\n"
    "- 不要提「被打断」或「之前在做什么」，这种说法是错的\n"
    "\n"
    "限制：\n"
    "- 你没有任何可用的工具：不能读文件、执行命令、搜索，也不能采取任何行动\n"
    "- 不要把工具调用或工具输出写成文本，这里写的东西都不会被执行；回答需要读文件、执行命令或搜索时，"
    "就说临时提问查不了，建议回到主对话里问\n"
    "- 这是一次性回复，之后不会再有下一次请求\n"
    "- 只能根据对话上下文里已有的信息回答\n"
    "- 不要说「我来试试」「我现在去查」这类话，也不要承诺采取任何行动\n"
    "- 不知道答案就直说，不要提出去查\n"
    "\n"
    "直接用你已有的信息回答这个问题。</system-reminder>"
)


async def ask_side_question(question: str, messages: list, exchanges: list) -> str:
    """
    回答一个临时提问。messages 是主对话此刻的快照，exchanges 是本会话之前的 /btw 问答，
    回答成功后追加进 exchanges，下一次 /btw 就能看到。
    """
    history = close_pending_tool_calls(messages, lambda call: STILL_RUNNING)
    # 之前的 /btw 问答接在主对话后面，连续追问时模型知道前面问过什么
    for previous_question, previous_answer in exchanges:
        history.append(ModelRequest(parts=[UserPromptPart(content=previous_question)]))
        history.append(ModelResponse(parts=[TextPart(content=previous_answer)]))
    history.append(ModelRequest(parts=[UserPromptPart(content=f"{BTW_REMINDER}\n\n{question}")]))

    # 只请求一次，参数和主对话最近一次请求完全相同；model_request 不会执行工具
    response = await model_request(
        cache_safe_params.model,
        history,
        model_settings=cache_safe_params.model_settings,
        model_request_parameters=cache_safe_params.request_parameters,
    )
    if response.text:
        exchanges.append((question, response.text))
        return response.text
    # 模型没有直接回答，而是调用了工具
    if response.tool_calls:
        return f"（模型想调用 {response.tool_calls[0].tool_name}，没有直接回答。换个问法，或者回到主对话里问）"
    return "（模型没有给出回答）"
