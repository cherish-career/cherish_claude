"""主会话的内存状态与跨轮次边界。落盘、恢复和计划审批分别交给独立模块。"""
from dataclasses import asdict, dataclass, field, replace

from pydantic_ai import BinaryContent
from pydantic_ai.run import AgentRun

import permissions
import plan_mode
import session
from agent import AgentDeps, ReadFileState
from agent.deps import CacheSafeParams
from background_jobs import JobRegistry
from file_history import FileHistory
from plan_state import ACTIVE, Review
from session_recovery import TurnStore
from tasks_store import TasksStore
from .render import console


@dataclass
class SessionState:
    """
    跨命令共享的会话状态，主循环把它传给每个命令处理函数。
    """
    history: list = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    model_name: str = ""
    # 最近一轮 user input 触发的所有 model API 调用记录
    last_api_calls: list = field(default_factory=list)
    session_id: str = field(default_factory=session.new_session_id)
    # 仅供当前会话内的文件工具共享，不持久化，也不在打印状态时展开文件内容。
    read_file_state: ReadFileState = field(default_factory=ReadFileState, repr=False)
    tasks_store: TasksStore = field(init=False, repr=False, compare=False)
    job_registry: JobRegistry = field(init=False, repr=False, compare=False)
    # 文件按项目保存，是否已注入则按会话去重。
    surfaced_memories: set[str] = field(default_factory=set)
    file_history: FileHistory = field(init=False, repr=False, compare=False)
    pending_input: str = ""
    pending_attachments: list[BinaryContent] = field(default_factory=list, repr=False)
    compact_failures: int = 0
    # 分支只使用当前会话的上下文。运行对象、请求快照和临时问答均不写入主会话。
    live_run: AgentRun | None = field(default=None, repr=False, compare=False)
    cache_safe_params: CacheSafeParams | None = field(default=None, repr=False, compare=False)
    btw_exchanges: list[tuple[str, str]] = field(default_factory=list, repr=False)

    storage: TurnStore = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        # dataclass 先生成 session_id，再用它找到同一会话的任务目录。
        self.storage = TurnStore(self.session_id)
        self.tasks_store = TasksStore(self.session_id)
        self.job_registry = JobRegistry(self.session_id)
        self.file_history = FileHistory(self.session_id)

    def agent_deps(self) -> AgentDeps:
        """主对话和手动 /subtask 从同一份会话状态出发。每轮的通知、记忆等暂存区独立。"""
        return AgentDeps(
            read_file_state=self.read_file_state,
            tasks_store=self.tasks_store,
            file_history=self.file_history,
            job_registry=self.job_registry,
            plan_file=plan_mode.plan_file_path(self.session_id),
            cache_safe_params=self.cache_safe_params,
        )

    @property
    def plan_file(self):
        return plan_mode.plan_file_path(self.session_id)

    def flush_history(self):
        self.storage.flush(self.history)

    def history_replaced(self):
        """压缩、恢复和回退重建对话后，重置已保存的消息数。"""
        if self.storage.session_id != self.session_id:
            self.storage = TurnStore(self.session_id)
        try:
            self.storage.rebased(self.history)
        except (ValueError, OSError):
            console.print("恢复记录更新失败，本轮中断后可能无法自动回填。", style="yellow")

    def begin_turn(self, prompt: str, *, is_system: bool = False) -> bool:
        if is_system and plan_mode.paused(self.plan_file):
            return False
        try:
            self.storage.begin(self.history, prompt, is_system)
            saved = Review.load(self.plan_file)
            checked = saved.check_version(self.plan_file)
            if checked != saved:
                checked.save(self.plan_file)
                permissions.set_mode(permissions.PLAN)
            if permissions.state.mode == permissions.PLAN:
                checked.start(self.plan_file, user_input=not is_system)
            return True
        except (OSError, ValueError):
            self.storage.release()
            console.print(
                "会话正在使用、已变化或暂时无法安全保存。请检查存储权限，必要时重新 /resume 后再试。",
                style="bold yellow",
            )
            if not is_system:
                self.pending_input = prompt
            return False

    def make_checkpoint(self, prompt):
        self.file_history.make_checkpoint(
            len(self.history), prompt, tasks=self.tasks_store.snapshot(),
            review=asdict(Review.load(self.plan_file)),
        )

    def finish_turn(self, partial_text: str | None = None) -> bool:
        try:
            self.storage.finish(self.history, partial_text)
        except (OSError, ValueError):
            console.print("无法更新中断恢复记录，请保留当前会话。", style="yellow")
            return self.storage.saved == len(self.history)
        return True

    def interrupt_turn(self, partial_text: str = ""):
        self.finish_turn(partial_text)

    def restore_review(self, record: Review):
        if record.status in ACTIVE:
            permissions.set_mode(permissions.PLAN)
            console.print(f"已恢复计划状态 {record.status}，继续按 plan 模式检查工具。", style="yellow")
        elif record.status == "approved":
            console.print(f"已保留第 {record.version} 版计划的批准记录，当前工具权限保持不变。", style="dim")

    def leave_plan_manually(self):
        try:
            record = Review.load(self.plan_file)
            replace(record, status="closed").save(self.plan_file)
        except (OSError, ValueError):
            permissions.set_mode(permissions.PLAN)
            console.print("无法保存手动切换记录，仍处于 plan 模式。", style="yellow")
            return
        console.print(
            f"已手动切换到 {permissions.state.mode}，计划未获批。后续文件编辑可能自动放行。",
            style="bold yellow",
        )
