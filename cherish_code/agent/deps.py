"""
Agent 复合依赖：现在 agent 同时需要 ReadFileState（给文件工具用）和 TasksStore（给 task 工具用），把它们包成一个对象，统一通过 RunContext 注入。
"""

from dataclasses import dataclass
from pathlib import Path

from cherish_code.background_jobs import Job, JobRegistry
from cherish_code.file_history import FileHistory
from cherish_code.tasks_store import TasksStore

from .file_state import ReadFileState


@dataclass
class AgentDeps:
    read_file_state: ReadFileState
    # 后台记忆 agent 的 fork 只挂文件工具，不需要 tasksStore，允许为 None
    tasks_store: TasksStore | None
    # 文件检查点，写文件的工具用它备份改动前内容；默认 None，后台记忆 fork 写的记忆文件不进回退范围
    file_history: FileHistory | None = None
    # 后台 job 注册表，shell 工具的后台模式和 job_kill 用；后台记忆 fork 不挂
    job_registry: JobRegistry | None = None
    # 仅 sub agent 的运行挂上：指向它自己对应的 job，审批请求冒泡给用户时用来标识身份
    subagent_job: Job | None = None
    # 当前会话的 plan 文件，plan 模式下主 agent 唯一可以写入的文件
    plan_file: Path | None = None
