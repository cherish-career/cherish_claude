"""主对话、子任务、自动审批与记忆召回共用百炼的千问客户端。"""

from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from cherish_code.config import BASE_URL, MODEL_NAME, qwen_key

# 使用非流式工具调用。由客户端处理连接中断、限流及服务端错误的重试。
QWEN_OPTIONS = {"enable_thinking": False}
client = AsyncOpenAI(api_key=qwen_key(), base_url=BASE_URL, timeout=90, max_retries=3)
model = OpenAIChatModel(
    MODEL_NAME,
    provider=OpenAIProvider(openai_client=client),
    settings={"extra_body": QWEN_OPTIONS},
)
