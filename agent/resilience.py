"""模型错误和运行预算。重试只覆盖尚未开始输出的单个网络请求。"""
import asyncio
import json
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256

from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, UsageLimitExceeded

from settings import env_int


def explain(error: Exception) -> str:
    if isinstance(error, UsageLimitExceeded):
        return f"本轮已停止，{error}"
    if isinstance(error, TimeoutError):
        return "执行超时，未完成的操作不会自动重放。请核对文件和后台任务。"
    if isinstance(error, ModelHTTPError):
        code = error.status_code
        detail = str(error.provider_error_code or "") + " " + str(error.body or "")
        lowered = detail.lower()
        if code == 402 or any(s in lowered for s in ("insufficient_quota", "insufficient balance", "余额不足")):
            reason = "额度或余额不足，请检查服务商账户"
        elif code == 413 or any(s in lowered for s in ("context_length", "context window", "maximum context", "上下文超")):
            reason = "上下文已超限，请使用 /compact 或缩小本轮引用"
        else:
            reason = {401: "认证失败，请检查密钥配置", 403: "无权访问该模型",
                      429: "服务商限流，请稍后再试"}.get(code, "模型请求失败")
        return f"{reason}（HTTP {code}）"
    if isinstance(error, ModelAPIError):
        return "模型连接中断，请检查连接后继续"
    return f"本轮异常（{type(error).__name__}），请检查输入与配置"


def retry_delay(error, attempt: int) -> float | None:
    if (not isinstance(error, ModelAPIError) or error.in_stream
            or attempt > env_int("RETRIES", 3, 0)):
        return None
    wait = getattr(error, "retry_after", None)
    if isinstance(error, ModelHTTPError):
        if error.status_code != 429 and not 500 <= error.status_code < 600:
            return None
        if "额度或余额" in explain(error):
            return None
        if wait is None:
            header = next((v for k, v in (error.headers or {}).items() if k.lower() == "retry-after"), "")
            try:
                wait = float(header)
            except (TypeError, ValueError):
                try:
                    wait = (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    pass
    if wait and wait > env_int("RETRY_MAX_SECONDS", 60):
        return None  # 服务端要求等待太久时交给用户，不能提前重试。
    base = min(2 ** min(attempt - 1, 6), 32)
    delay = base + (random.uniform(0, base / 4) if attempt > 1 else 0)
    return max(delay, wait or 0)


async def retry_request(request, *args, **kwargs):
    """没有 Hooks 的单次直接请求也使用同一退避策略。"""
    attempt = 1
    while True:
        try:
            return await request(*args, **kwargs)
        except ModelAPIError as error:
            delay = retry_delay(error, attempt)
            if delay is None:
                raise
            await asyncio.sleep(delay)
            attempt += 1


@dataclass
class TurnGuard:
    recent: list[bytes] = field(default_factory=list)
    failed: int = 0

    def entering(self, name, args):
        if self.failed >= env_int("TOOL_FAILURES", 5):
            raise UsageLimitExceeded("工具连续失败，已暂停并保留当前进度。")
        key = json.dumps([name, args], sort_keys=True, default=str).encode()
        self.recent.append(sha256(key).digest())
        count = env_int("REPEAT_LIMIT", 6, 2)
        del self.recent[:-count * 3]
        for size in (1, 2, 3):
            if len(self.recent) >= size * count and self.recent[-size * count:] == self.recent[-size:] * count:
                raise UsageLimitExceeded("工具和参数重复且没有进展，请调整方案后再试。")

    def completed(self, result):
        meta = getattr(result, "metadata", None) or {}
        value = getattr(result, "return_value", result)
        bad = (isinstance(meta, dict) and (meta.get("denied") or meta.get("auto_blocked")))
        bad = bad or (isinstance(value, str) and (
            value.startswith(("错误：", "[错误]", "工具执行失败")) or "\n[错误] exit code" in value
        ))
        self.failed = self.failed + 1 if bad else 0
