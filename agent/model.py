"""主 Agent、子 Agent 和辅助请求共用同一个模型客户端和密钥配置。"""
import os
from pathlib import Path

from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.alibaba import AlibabaProvider
from pydantic_ai.providers.deepseek import DeepSeekProvider


def qwen_key() -> str:
    """沿用 Cherish Code 的密钥位置，无需将密钥复制进项目。"""
    key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if key:
        return key
    for folder in (".cherish-code", ".cherish"):
        path = Path.home() / folder / "qwen.key"
        if path.is_file():
            key = path.read_text(encoding="utf-8-sig").strip()
            if key:
                return key
    raise RuntimeError("请设置千问的 DASHSCOPE_API_KEY 或 DeepSeek 的 API_KEY")


# 保留原来的 DeepSeek 入口。千问密钥只用于百炼的国内接口。
requested_model = os.getenv("MODEL", "").strip()
if os.getenv("API_KEY"):
    MODEL_NAME = requested_model or "deepseek-flash"
    model = OpenAIChatModel(MODEL_NAME, provider=DeepSeekProvider(api_key=os.environ["API_KEY"]))
else:
    MODEL_NAME = requested_model or "qwen3.8-flash"
    model = OpenAIChatModel(
        MODEL_NAME,
        provider=AlibabaProvider(
            api_key=qwen_key(),
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        ),
        settings={"extra_body": {"enable_thinking": False}},
    )
