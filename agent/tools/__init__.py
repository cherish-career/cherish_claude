"""集中注册模型可用的工具。保留原来的 agent.tools 导入方式。"""
from pydantic_ai import Tool

from skills import load_skill
from .agents import run_agent
from .ask_user import ask_user_question
from .file import edit_file, read_and_register, read_file, write_file
from .monitor import monitor
from .plan import enter_plan_mode, exit_plan_mode
from .search import glob, grep
from .shell import job_kill, read_command_output, run_command
from .tasks import task_create, task_get, task_list, task_update
from .transaction import commit_edits


# 交互菜单独占终端。写入、命令和提问都串行执行，避免同批调用抢占输入。
TOOLS = [
    read_file,
    glob,
    grep,
    read_command_output,
    load_skill,
    Tool(edit_file, sequential=True),
    Tool(write_file, sequential=True),
    Tool(commit_edits, sequential=True),
    Tool(run_command, sequential=True),
    Tool(monitor, sequential=True),
    Tool(job_kill, sequential=True),
    run_agent,
    # 同一批里先创建再查询或更新时，保持模型指定的顺序和任务编号。
    Tool(task_create, sequential=True),
    Tool(task_list, sequential=True),
    Tool(task_get, sequential=True),
    Tool(task_update, sequential=True),
    Tool(ask_user_question, sequential=True),
    # 先完成模式变更或用户审批，再判断同一批中的后续调用。
    Tool(enter_plan_mode, sequential=True),
    Tool(exit_plan_mode, sequential=True),
]

__all__ = [
    "TOOLS", "read_and_register", "read_file", "load_skill", "edit_file", "write_file",
    "run_command", "monitor", "job_kill", "run_agent", "ask_user_question",
    "task_create", "task_list", "task_get", "task_update",
    "enter_plan_mode", "exit_plan_mode",
    "glob", "grep", "read_command_output", "commit_edits",
]
