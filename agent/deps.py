"""每轮运行的依赖。主 Agent、受委派的子 Agent 和记忆提炼各有一份。"""
from dataclasses import dataclass, field
from pathlib import Path

from pydantic_ai.messages import ModelRequest
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.settings import ModelSettings

from background_jobs import Job, JobRegistry, MonitorBatch
from file_history import FileHistory
from tasks_store import TasksStore
from .file_state import ReadFileState
from .resilience import TurnGuard


@dataclass(frozen=True, repr=False)
class CacheSafeParams:
    """主请求实际使用的模型、设置、指令和工具定义。只在内存中传递。"""
    model: Model
    model_settings: ModelSettings | None
    request_parameters: ModelRequestParameters


@dataclass
class AgentDeps:
    read_file_state: ReadFileState
    tasks_store: TasksStore | None
    # 每轮独立的暂存区，只在本轮第一次模型请求前取出。
    pending_memories: list[ModelRequest] = field(default_factory=list)
    # 后台记忆 Agent 不参与会话的代码回退。
    file_history: FileHistory | None = None
    # 主 Agent 的 shell 工具共享，后台记忆 Agent 不运行命令。
    job_registry: JobRegistry | None = None
    # 每个任务保留本轮最后一份完整快照。成功时一次确认，失败时随本轮依赖一起丢弃。
    job_notifications: dict[str, Job | MonitorBatch] = field(default_factory=dict)
    # 子 Agent 用自己的任务身份发起审批，不继承主 Agent 的历史和通知。
    subagent_job: Job | None = None
    subagent_type: str | None = None
    # 只给主 Agent 注入计划路径。取消审批后，本轮内不再重复弹窗。
    plan_file: Path | None = None
    plan_cancelled: bool = False
    # 每次主请求替换整个快照，已派出的 fork 继续使用它取到的那一份。
    cache_safe_params: CacheSafeParams | None = field(default=None, repr=False)

    guard: TurnGuard = field(default_factory=TurnGuard)

    def collect_job_notifications(self) -> list[Job | MonitorBatch]:
        if self.job_registry is None:
            return []
        outgoing = []
        for update in self.job_registry.pending_updates():
            previous = self.job_notifications.get(update.id)
            if previous is None:
                outgoing.append(update)
            elif isinstance(update, MonitorBatch) and isinstance(previous, MonitorBatch):
                delta = update.since(previous)
                if not delta.events and not delta.dropped:
                    continue
                outgoing.append(delta)
            else:
                continue  # 普通任务在本轮已经通知过。
            update.mark_attempted()
            self.job_notifications[update.id] = update
        return outgoing
