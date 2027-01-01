"""共用的敏感文件识别和日志、记忆、分支副本脱敏。原始会话不就地修改。"""
import os
import re
from dataclasses import is_dataclass, replace
from pathlib import Path


def is_sensitive(path: str | Path) -> bool:
    name = Path(path).name.casefold()
    return (
        name in {".env", ".netrc", "_netrc", "credentials", "credentials.json",
                 "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".npmrc", ".pypirc"}
        or name.startswith(".env.")
        or name.endswith((".key", ".pem", ".p12", ".pfx", ".ppk", ".jks", ".kdbx"))
    )


_MASK = "[REDACTED]"
_FIELD = re.compile(
    r"(?i)(?:^|[_-])(?:api[_-]?key|access[_-]?key|password|passwd|secret|token|authorization)$"
)
_PAIRS = re.compile(
    r"""(?i)(\b(?:[\w-]*?(?:api[_-]?key|access[_-]?key|password|passwd|secret|token)|authorization)"""
    r"""['"]?\s*[:=]\s*['"]?(?:bearer\s+)?)(?!\[REDACTED\])([^\s'",&;}\]]{4,})"""
)
_TOKEN = re.compile(
    r"(?i)(?<![\w-])(?:sk-[\w-]{15,}|gh[pousr]_[\w-]{15,}|github_pat_[\w-]{15,}|"
    r"bearer\s+[a-z\d._~+/=-]{8,}|AKIA[A-Z0-9]{16})"
)
_KEY = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)", re.S)
_URL = re.compile(r"(https?://)[^/\s:@]+:[^@\s/]+@")


def redact(text: str) -> str:
    for name in ("API_KEY", "DASHSCOPE_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN"):
        value = os.environ.get(name, "").strip()
        if len(value) >= 12:
            text = text.replace(value, _MASK)
    text = _KEY.sub(_MASK, text)
    text = _URL.sub(r"\1[REDACTED]@", text)
    return _PAIRS.sub(r"\1[REDACTED]", _TOKEN.sub(_MASK, text))


def sanitize(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: _MASK if _FIELD.search(str(k)) else sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(sanitize(x) for x in value)
    if is_dataclass(value):
        fields = {k: sanitize(getattr(value, k)) for k in (
            "parts", "content", "args", "instructions", "metadata", "provider_details",
        ) if hasattr(value, k) and value.__dataclass_fields__.get(k)
                  and value.__dataclass_fields__[k].init}
        return replace(value, **fields) if fields else value
    return value


def sanitize_messages(messages) -> list:
    """遮盖工具参数和敏感文件的整个返回内容，包括无法用正则识别的值。"""
    private = set()
    result = []
    for message in messages:
        clean = sanitize(message)
        for i, part in enumerate(message.parts):
            if getattr(part, "tool_name", None) != "read_file":
                continue
            if part.part_kind == "tool-call":
                try:
                    if is_sensitive(part.args_as_dict().get("path", "")):
                        private.add(part.tool_call_id)
                except (TypeError, ValueError):
                    private.add(part.tool_call_id)
            elif part.part_kind == "tool-return" and part.tool_call_id in private:
                clean.parts[i] = replace(clean.parts[i], content=_MASK)
        result.append(clean)
    return result
