"""同一供应商内切换模型。不读取新的凭据，不改环境变量，不预先发起计费请求。"""
import re

from pydantic_ai.models.openai import OpenAIChatModel

from privacy import redact
from ui.render import console


def _valid_name(name: str) -> bool:
    """仅接受模型 ID，可带一个命名空间，不接受 URL、密钥或供应商切换指令。"""
    return (
        len(name) <= 128
        and bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*(?:/[a-zA-Z0-9][a-zA-Z0-9._-]*)?", name))
        and not name.casefold().startswith(("sk-", "ghp_", "github_pat_"))
        and redact(name) == name
    )


def cmd_model(state, args: str = "") -> bool:
    """展示或切换当前 CLI 模型，确保所有新请求使用同一配置。"""
    # 命令注册发生在主 Agent 初始化期间，延迟导入可避免循环依赖。
    import agent as package
    import agent.core as core
    import agent.model as config
    import compact
    import subagents
    from memory import background

    name = args.strip()
    current = config.model
    if not name or name == current.model_name:
        console.print(f"当前模型为 {redact(current.model_name)}，可用 /model <模型名> 切换。", markup=False)
        return True
    if not _valid_name(name):
        console.print("请只输入当前供应商的模型名，不要输入地址或凭据。", style="yellow")
        return True
    if (state.live_run is not None or state.job_registry.busy or getattr(state, "side_request_running", False)
            or any(not task.done() for task in background._background_tasks)):
        console.print("还有请求或后台任务正在运行，请等结束后再切换模型。", style="yellow")
        return True
    try:
        selected = OpenAIChatModel(name, provider=current.provider, settings=current.settings)
    except (TypeError, ValueError, RuntimeError) as exc:
        console.print(f"无法创建新模型（{type(exc).__name__}）。原模型保持不变。", style="yellow")
        return True
    # 通过 Pydantic AI 公开属性更新现有 Agent，保留已注册的工具和钩子。
    # 无 await 的同步更新不会中途调度另一个请求。后续新加载的子 Agent 也读新的模型引用。
    targets = [core.agent, compact.summarizer, background.fork_agent]
    targets.extend(item.agent for item in subagents.list_agent_types())
    for target in targets:
        target.model = selected
    config.model = core.model = compact.model = background.model = subagents.model = selected
    config.MODEL_NAME = core.MODEL_NAME = package.MODEL_NAME = state.model_name = name
    state.cache_safe_params = None
    state.compact_failures = 0
    console.print(
        f"已切换到 {name}。仅本次运行生效，下一次请求会验证服务端可用性。", markup=False,
    )
    return True
