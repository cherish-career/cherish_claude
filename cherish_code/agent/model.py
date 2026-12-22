"""主对话、子任务、自动审批与记忆召回共用百炼的千问客户端。"""

from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from cherish_code.config import BASE_URL, MODEL_NAME, qwen_key

# 主对话与子任务的退避重试由 hooks.py 控制，关闭 SDK 内层重试。
QWEN_OPTIONS = {"enable_thinking": False}
client = AsyncOpenAI(api_key=qwen_key(), base_url=BASE_URL, timeout=90, max_retries=0)
model = OpenAIChatModel(
    MODEL_NAME,
    provider=OpenAIProvider(openai_client=client),
    settings={"extra_body": QWEN_OPTIONS},
)
