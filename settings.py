"""运行策略统一从 CODING_AGENT_* 读取。不加载项目提供的环境变量文件。"""
import os


def env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        value = int(os.environ.get("CODING_AGENT_" + name, default))
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv("CODING_AGENT_" + name, "").strip().casefold()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return default


def context_window(model: str = "") -> int:
    """模型专用值优先。不同服务商可通过同一机制显式设定实际窗口。"""
    key = "".join(c if c.isalnum() else "_" for c in model.upper())
    default = env_int("CONTEXT_WINDOW", 131_072, 4096)
    return env_int("CONTEXT_WINDOW_" + key, default, 4096) if key else default
