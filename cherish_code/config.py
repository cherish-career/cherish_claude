"""Cherish Code 的千问配置。只加载安装目录的 .env，不搜索当前工作区。"""

import os
from pathlib import Path

from dotenv import dotenv_values

BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
SOURCE_DIR = Path(__file__).resolve().parents[1]
_env = (
    dotenv_values(SOURCE_DIR / ".env", encoding="utf-8-sig", interpolate=False)
    if (SOURCE_DIR / "pyproject.toml").is_file()
    else {}
)


def setting(name: str, default: str = "") -> str:
    return (os.environ.get(name) or _env.get(name) or default).strip()


MODEL_NAME = setting("CHERISH_MODEL", "qwen3.8-flash")
REVIEW_MODEL = setting("CHERISH_REVIEW_MODEL", "qwen3.7-plus")


class ConfigurationError(ValueError):
    pass


def qwen_key() -> str:
    key = setting("DASHSCOPE_API_KEY")
    if key:
        return key
    for folder in (".cherish-code", ".cherish"):
        path = Path.home() / folder / "qwen.key"
        if path.is_file():
            try:
                key = path.read_text(encoding="utf-8-sig").strip()
            except (OSError, UnicodeError) as error:
                raise ConfigurationError(f"无法读取千问密钥文件 {path}") from error
            if key:
                return key
    raise ConfigurationError(
        "未找到千问密钥。请设置 DASHSCOPE_API_KEY，或将密钥保存在 ~/.cherish-code/qwen.key。"
    )


def child_env() -> dict[str, str]:
    """后台命令无需继承用于连接千问的密钥。"""
    return {k: v for k, v in os.environ.items() if k.upper() != "DASHSCOPE_API_KEY"}


def is_private_file(path: str) -> bool:
    """避免文件工具或 @ 引用把本地密钥带入对话。"""
    name = Path(path).resolve().name.casefold().split(":")[0].rstrip(". ")
    return (
        name == ".env"
        or name.startswith(".env.")
        and name != ".env.example"
        or name.endswith((".key", ".pem", ".pfx", ".p12"))
        or name in {".mcp.json", "credentials.json", "id_rsa", "id_ed25519"}
    )
