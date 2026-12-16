"""Provider adapters, deterministic offline model, request instrumentation."""

import asyncio
import json
import re
from typing import Any

from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.wrapper import WrapperModel


def offline(messages, info):
    """The offline grammar only interprets explicit commands, never file content."""
    parts = []
    for message in reversed(messages):
        if isinstance(message, ModelResponse):
            break
        parts = [*message.parts, *parts]
    for p in reversed(parts):
        if isinstance(p, ToolReturnPart):
            return ModelResponse(parts=[TextPart("离线工具结果 · " + str(p.content)[:800])])
    prompt = next((p.content for p in parts if isinstance(p, UserPromptPart)), "")
    if not isinstance(prompt, str):
        prompt = next((p for p in prompt if isinstance(p, str)), "")
    if prompt.startswith("!") and info.function_tools:
        name, _, args = prompt[1:].partition(" ")
        try:
            return ModelResponse(parts=[ToolCallPart(name, json.loads(args or "{}"))])
        except ValueError:
            return ModelResponse(parts=[TextPart("参数应为 JSON 对象")])
    return ModelResponse(
        parts=[TextPart("离线演示 · " + prompt[:300] + "（不执行自然语言推理，输入 /help 查看示例）")]
    )


def build_model(config, review=False):
    model = config.review_model if review and config.review_model else config.model
    if config.provider == "demo":
        return FunctionModel(offline, model_name=model)
    if config.provider == "anthropic":
        from anthropic import AsyncAnthropic
        from pydantic_ai.models.anthropic import AnthropicModel
        from pydantic_ai.providers.anthropic import AnthropicProvider

        client = AsyncAnthropic(api_key=config.key, base_url=config.url, timeout=90, max_retries=0)
        return AnthropicModel(
            model, provider=AnthropicProvider(anthropic_client=client), settings={"max_tokens": 8192}
        )
    from openai import AsyncOpenAI
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    client = AsyncOpenAI(api_key=config.key, base_url=config.url, timeout=90, max_retries=0)
    opts = {"qwen": {"enable_thinking": False}, "deepseek": {"thinking": {"type": "disabled"}}}.get(
        config.provider
    )
    return OpenAIChatModel(
        model,
        provider=OpenAIProvider(openai_client=client),
        settings={"extra_body": opts} if opts else None,
    )


def scrub(text, key=""):
    if key and len(key) > 6:
        text = text.replace(key, "[密钥已隐藏]")
    text = re.sub(r"(?i)\b(sk-[\w-]{10,}|bearer\s+[\w.-]+)", "[密钥已隐藏]", text)
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)


def visible(obj: Any):
    if isinstance(obj, dict):
        return {
            k: (
                "[图片]"
                if k == "data" and obj.get("kind") == "binary"
                else "[已隐藏]"
                if k in ("signature", "reasoning_content", "thinking", "authorization")
                or k == "content"
                and obj.get("part_kind") == "thinking"
                else visible(v)
            )
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [visible(v) for v in obj]
    return obj


def transient(exc):
    import httpx2 as httpx

    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status in (408, 409, 425, 429) or status >= 500
    return (
        isinstance(exc, (TimeoutError, ConnectionError, httpx.TransportError))
        or type(exc).__name__ in ("APIConnectionError", "APITimeoutError")
        or exc.__cause__ is not None
        and transient(exc.__cause__)
    )


class Requests:
    def __init__(self, config, journal, say, model=None):
        self.config = config
        self.journal = journal
        self.say = say
        self.model = model or build_model(config)
        self.review_model = model or build_model(config, True)
        self.details = []
        self.verbose = False

    def clean(self, value):
        return scrub(str(value), self.config.key)

    async def auxiliary(self, kind, instructions, prompt, history=(), review=False):
        model = TracedModel(self.review_model if review else self.model, self, kind)
        agent = Agent(model, instructions=instructions)
        result = await agent.run(prompt, message_history=list(history))
        return result.output


class TracedModel(WrapperModel):
    # Retry only the underlying provider request. An SDK hook handler is single-use.
    def __init__(self, model, recorder, label):
        super().__init__(model)
        self.recorder = recorder
        self.request_name = label

    async def request(self, messages, model_settings, model_request_parameters):
        params = model_request_parameters
        log = self.recorder
        for attempt in range(3):
            item = {
                "用途": self.request_name,
                "模型": self.model_name,
                "尝试": attempt + 1,
                "消息": visible(json.loads(ModelMessagesTypeAdapter.dump_json(messages))),
                "工具": [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters_json_schema,
                    }
                    for tool in params.function_tools
                ],
            }
            log.details.append(item)
            del log.details[:-50]
            if log.verbose:
                log.say(log.clean(json.dumps(item, ensure_ascii=False, indent=2)))
            try:
                response = await self.wrapped.request(messages, model_settings, params)
            except Exception as e:
                item["错误"] = log.clean(e)[:500]
                if attempt == 2 or not transient(e):
                    raise
                log.say(f"请求暂时失败 · {type(e).__name__}，重试 {attempt + 1}/2")
                await asyncio.sleep(0.5 * 2**attempt)
                continue
            usage = response.usage
            cost = [1, usage.input_tokens, usage.output_tokens]
            log.journal.record("cost", usage=cost)
            item["输入/输出 token"] = cost[1:]
            item["缓存读取"] = getattr(usage, "cache_read_tokens", 0)
            item["响应"] = visible(json.loads(ModelMessagesTypeAdapter.dump_json([response])))
            return response
