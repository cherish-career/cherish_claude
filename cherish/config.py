import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    root: Path
    home: Path
    provider: str = "demo"
    model: str = "offline-script"
    key: str = field(default="", repr=False)
    url: str | None = None
    review_model: str = ""
    compact_at: int = 48000
    auto_memory: bool = False

    @classmethod
    def load(cls, root: Path, demo: bool = False):
        # Only trust the application installation, never source a target repo's .env.
        load_dotenv(Path(__file__).resolve().parents[1] / ".env", interpolate=False)
        env = os.environ
        home = Path(env.get("CHERISH_HOME") or "~/.cherish").expanduser().resolve()
        default_provider = "demo"
        if env.get("DASHSCOPE_API_KEY") or (home / "qwen.key").is_file():
            default_provider = "qwen"
        elif env.get("DEEPSEEK_API_KEY") or env.get("API_KEY"):
            default_provider = "deepseek"
        provider = "demo" if demo else env.get("CHERISH_PROVIDER", default_provider).lower()
        root = root.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("工作区必须是目录")
        if provider == "demo":
            return cls(root, home)
        providers = {
            "qwen": (
                "qwen3.8-flash",
                "DASHSCOPE_API_KEY",
                "https://dashscope.aliyuncs.com/compatible-mode/v1",
            ),
            "deepseek": ("deepseek-flash", "DEEPSEEK_API_KEY", "https://api.deepseek.com"),
            "openai": ("", "OPENAI_API_KEY", "https://api.openai.com/v1"),
            "anthropic": ("", "ANTHROPIC_API_KEY", None),
            "local": ("", "", "http://127.0.0.1:11434/v1"),
        }
        if provider not in providers:
            raise ValueError(
                "CHERISH_PROVIDER 请选择 qwen / demo / deepseek / openai / anthropic / local"
            )
        default, key_name, url = providers[provider]
        model = env.get("CHERISH_MODEL") or default
        key = (
            env.get(key_name) or env.get("API_KEY")
            if key_name
            else env.get("CHERISH_LOCAL_KEY", "local")
        )
        if provider == "qwen":
            key = env.get(key_name)
            if not key and (home / "qwen.key").is_file():
                key = (home / "qwen.key").read_text(encoding="utf-8").strip()
            if env.get("CHERISH_BASE_URL", url).rstrip("/") != url:
                raise ValueError("qwen 配置只向阿里云百炼官方地址发送密钥")
        if not key or not model:
            raise ValueError(
                f"请检查 CHERISH_MODEL 和 {key_name or '本地服务'} 配置。离线试用请加 --demo"
            )
        return cls(
            root,
            home,
            provider,
            model,
            key,
            env.get("CHERISH_BASE_URL") or url,
            env.get("CHERISH_REVIEW_MODEL", model),
            max(512, int(env.get("CHERISH_COMPACT_AT", 48000))),
            env.get("CHERISH_AUTO_MEMORY") == "1",
        )


def child_env():
    return {
        k: v
        for k, v in os.environ.items()
        if not k.upper().endswith(("KEY", "TOKEN", "SECRET", "PASSWORD"))
    }
