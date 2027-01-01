"""
权限管控：工具执行前，根据当前权限模式决定放行、询问还是拒绝。
"""
import asyncio
import difflib
import json
import os
import stat
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.application import Application, in_terminal
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.input.typeahead import clear_typeahead
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style
from rich.markdown import Markdown
from rich.panel import Panel
from rich.text import Text

from memory import store
from privacy import redact
from settings import env_bool
from ui.render import console
from workspace_access import command_access, path_access, path_allowed


# 五种权限模式
# default：写文件、跑命令要授权，读文件等只读操作自动放行
DEFAULT = "default"
# acceptEdits：读写文件自动放行，其他工具仍需授权
ACCEPT_EDITS = "acceptEdits"
# plan：文件工具只能改本会话的计划，其他需要审批的操作逐次询问。
PLAN = "plan"
# auto：自动允许文件编辑，把仍需审批的调用交给独立的模型请求审查。
AUTO = "auto"
# bypass：跳过常规审批，仍检查敏感路径与工作目录边界。
BYPASS = "bypass"

# 权限模式按 Shift+Tab 循环切换的顺序
MODES = [DEFAULT, ACCEPT_EDITS, PLAN, AUTO, BYPASS]

# 提问直接交给用户回答，避免先弹出“是否允许提问”的审批。回答不改变写入或命令权限。
# enter_plan_mode 只收紧权限，exit_plan_mode 自带计划审批，不套用普通工具审批。
READONLY_TOOLS = {
    "glob", "grep", "read_command_output",
    "read_file", "load_skill", "ask_user_question", "enter_plan_mode", "exit_plan_mode",
}
# 任务工具只管理本会话的进度记录。执行任务需要的文件、命令工具仍单独判断。
TASK_TOOLS = {"task_create", "task_list", "task_get", "task_update"}
# 子 Agent 的每次操作独立检查。job_kill 只接受本会话的任务 ID。
EXEMPT_TOOLS = READONLY_TOOLS | TASK_TOOLS | {"job_kill", "run_agent"}
# 编辑文件类工具，acceptEdits 模式下自动放行
EDIT_TOOLS = {"write_file", "edit_file", "commit_edits"}

# 工具自检注册表：通用权限规则只认工具名，但危不危险往往取决于参数，只有工具自己最懂参数的语义
TOOL_SELF_CHECKS = {}


def register_self_check(tool_name: str, check) -> None:
    """
    工具模块调用它挂上自己的自检函数；自检接收 args，返回 "allow" 表示放行，"ask" 表示要求审批，None 表示交给通用规则。
    """
    TOOL_SELF_CHECKS[tool_name] = check


@dataclass
class PermissionState:
    """每个 CLI 一份。会话切换清除授权，只有父任务和它的 UI 共享可变状态。"""
    mode: str = DEFAULT
    # 列表供 UI 显示。实际审批按路径或完整参数的摘要匹配，不保存可能敏感的参数。
    session_allowed: set[str] = field(default_factory=set)
    pre_plan_mode: str = DEFAULT
    scopes: dict[str, set[bytes]] = field(default_factory=dict, repr=False)
    generation: int = 0
    pending_approvals: deque = field(default_factory=deque, repr=False)


_current: ContextVar[PermissionState | None] = ContextVar("cli_permissions", default=None)
_ceiling: ContextVar[PermissionState | None] = ContextVar("delegated_permissions", default=None)


def start_session() -> PermissionState:
    """在创建 UI 和后台协程之前绑定。另一个 CLI 实例可独立设置模式和授权。"""
    instance = PermissionState()
    _current.set(instance)
    _ceiling.set(None)
    return instance


class _CurrentState:
    """兼容旧的 state.mode 写法，将属性委托到当前上下文。"""

    def __getattr__(self, name):
        return getattr(_current.get() or start_session(), name)

    def __setattr__(self, name, value):
        setattr(_current.get() or start_session(), name, value)


state = _CurrentState()


def child_policy() -> PermissionState:
    """派发时固定权限上限。子任务本身不继承或授予主会话白名单。"""
    return PermissionState(mode=state.mode, generation=state.generation)


@contextmanager
def use_child_policy(policy: PermissionState):
    token = _ceiling.set(policy)
    try:
        yield
    finally:
        _ceiling.reset(token)


def _scope(tool: str, args: dict) -> bytes:
    if tool in {"write_file", "edit_file"} and args.get("path"):
        value = os.path.normcase(str(Path(args["path"]).resolve()))
    else:
        value = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    return sha256(value.encode("utf-8")).digest()


def grant(tool: str, args: dict) -> None:
    """只有用户明确选择会话内放行时调用。"""
    policy = _ceiling.get() or state
    check = TOOL_SELF_CHECKS.get(tool)
    if (state.mode == PLAN or policy.mode == PLAN or requires_manual(tool, args)
            or (check and check(args) == "ask")):
        return
    policy.scopes.setdefault(tool, set()).add(_scope(tool, args))
    policy.session_allowed.add(tool)


def revoke(tool: str = "") -> None:
    """撤销后，已派出的子任务也不能继续复用旧授权。"""
    if tool:
        state.scopes.pop(tool, None)
        state.session_allowed.discard(tool)
    else:
        state.scopes.clear()
        state.session_allowed.clear()
    state.generation += 1


def is_plan_file(path: str | Path, target: Path) -> bool:
    """只接受当前会话的计划路径。允许新建，已有文件必须是无链接的普通文件。"""
    if not isinstance(path, (str, Path)) or not path:
        return False
    try:
        candidate = Path(path)
        if ".." in candidate.parts or candidate.absolute() != target.absolute():
            return False
        # 不能让 plans 目录通过软链接或 Windows 目录联接指向别处。
        directory = target.parent
        if directory.resolve() != directory.parent.resolve() / directory.name:
            return False
        try:
            info = target.lstat()
        except FileNotFoundError:
            return True
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    except (OSError, RuntimeError, ValueError):
        return False


def _access(tool: str, args: dict, plan_file: Path | None) -> str:
    """目录边界和敏感路径检查优先于模式、会话授权和自动审查。"""
    if tool in {"run_command", "monitor"}:
        return command_access(args.get("command", ""))
    if tool == "commit_edits":
        for change in args.get("files", []):
            path = change.get("path") if isinstance(change, dict) else change.path
            if not path_allowed(path):
                return "deny"
    if tool in {"read_file", "edit_file", "write_file", "glob", "grep"} and "path" in args:
        path = args["path"]
        if (plan_file is not None and is_plan_file(path, plan_file)) or store.is_memory_path(path):
            return "allow"
        result = path_access(path)
        if result != "allow" and tool in {"glob", "grep"}:
            return "deny"
        return result
    return "allow"


def requires_manual(tool_name: str, args: dict, plan_file: Path | None = None) -> bool:
    """外部路径只能逐次人工审批。派出时未启用 auto 的子任务不能自动升级。"""
    child = _ceiling.get()
    return (_access(tool_name, args, plan_file) != "allow"
            or (child is not None and child.mode not in {AUTO, BYPASS} and state.mode == AUTO))


def denial_message(tool_name: str, args: dict, plan_file: Path | None = None) -> str:
    if _access(tool_name, args, plan_file) == "deny":
        return f"路径受保护或不在允许的搜索、事务范围内。拒绝 {tool_name}，未执行。"
    return (
        f"当前处于 plan 模式，仅可写入本会话的计划文件（{plan_file}）。"
        f"这次 {tool_name} 调用没有执行。请继续只读调查并完善计划。"
    )


def _decide(mode, policy, tool_name, args, plan_file, access):
    if mode == PLAN and tool_name in EDIT_TOOLS:
        if tool_name != "commit_edits" and plan_file is not None and is_plan_file(args.get("path", ""), plan_file):
            return "allow"
        return "deny"
    if mode == BYPASS:
        return access
    check = TOOL_SELF_CHECKS.get(tool_name)
    verdict = check(args) if check else None
    if mode == PLAN and env_bool("PLAN_STRICT"):
        if tool_name in READONLY_TOOLS | {"task_list", "task_get", "run_agent"}:
            return access
        if tool_name == "run_command" and verdict == "allow" and not args.get("run_in_background"):
            return access
        return "deny"
    if access != "allow":
        return access
    if mode == PLAN:
        return "allow" if tool_name in EXEMPT_TOOLS or verdict == "allow" else "ask"
    if verdict is not None:
        return verdict
    if tool_name in policy.session_allowed:
        keys = policy.scopes.get(tool_name)
        # 兼容由宿主明确预置的工具名。交互菜单只会写入带范围的授权。
        if keys is None or _scope(tool_name, args) in keys:
            return "allow"
    if tool_name in EXEMPT_TOOLS:
        return "allow"
    if tool_name in EDIT_TOOLS and store.is_memory_path(args.get("path", "")):
        return "allow"
    if mode in (ACCEPT_EDITS, AUTO) and tool_name in EDIT_TOOLS:
        return "allow"
    return "ask"


def compute_decision(tool_name: str, args: dict, plan_file: Path | None = None) -> str:
    """取当前模式和派发时模式中更严的一项。执行前可多次检查。"""
    access = _access(tool_name, args, plan_file)
    if access == "deny":
        return "deny"
    child = _ceiling.get()
    if child is None:
        return _decide(state.mode, state, tool_name, args, plan_file, access)
    if child.generation != state.generation:
        child.scopes.clear()
        child.session_allowed.clear()
        child.generation = state.generation
    decisions = {
        _decide(mode, child, tool_name, args, None, access) for mode in {state.mode, child.mode}
    }
    return "deny" if "deny" in decisions else "ask" if "ask" in decisions else "allow"


def set_mode(mode: str) -> None:
    """快捷键与工具共用入口，避免重复进入时把恢复模式覆盖成 plan。"""
    if mode == PLAN and state.mode != PLAN:
        state.pre_plan_mode = state.mode
    state.mode = mode


def cycle_mode() -> str:
    """按 MODES 中的顺序循环切换。"""
    index = MODES.index(state.mode)
    set_mode(MODES[(index + 1) % len(MODES)])
    return state.mode


# 可能装着整份文件内容的参数，预览里只留开头；命令、路径等参数完整展示
BULKY_ARGS = {"content", "old_string", "new_string", "files"}


def _format_call(tool_name: str, args: dict) -> str:
    """
    把一次工具调用渲染成审批预览，例如 run_command(command=npm test)。
    """
    def show(key, value):
        # 不折叠命令、路径里的空格和换行，控制字符用可见的转义形式显示。
        text = redact(str(value))
        if key in BULKY_ARGS and len(text) > 60:
            return repr(text[:60]) + f"…（共 {len(text)} 字符）"
        return repr(text)

    inner = ", ".join(f"{key}={show(key, value)}" for key, value in args.items())
    return f"{tool_name}({inner})"


def _change_diff(change: dict) -> str:
    """只在信任目录内读取预览。大文件退化为改动片段，避免审批界面长时间卡住。"""
    if not change.get("path") or not ({"content", "old_string"} & change.keys()):
        return ""
    path = Path(change["path"])
    if not path_allowed(path):
        return f"{path!s} 位于项目外，未读取预览。"
    try:
        if path.exists():
            with path.open("rb") as stream:
                data = stream.read(256 * 1024 + 1)
            if len(data) > 256 * 1024:
                return f"{path!s} 超过 256 KiB，仅展示调用参数。"
            before = data.decode("utf-8-sig").replace("\r\n", "\n")
        else:
            before = ""
    except (OSError, UnicodeError):
        return f"无法预览 {path!s}。"
    if "old_string" in change:
        old = change["old_string"].replace("\r\n", "\n")
        if not old or old not in before:
            return f"{path!s} 没有原文片段，将在实际写入前重新校验。"
        after = before.replace(old, change["new_string"], -1 if change.get("replace_all") else 1)
    else:
        after = change["content"]
    if max(len(before), len(after)) > 256 * 1024:
        return f"{path!s} 内容过长，未展开预览。"
    diff = difflib.unified_diff(
        before.splitlines(), after.splitlines(), fromfile=str(path), tofile=str(path), lineterm="",
    )
    lines = []
    for i, line in enumerate(diff):
        if i >= 150:
            lines.append("… 预览已截断")
            break
        lines.append(line)
    if not lines:
        lines.append(f"{path!s} 内容相同或仅修改行尾。")
    return redact("\n".join(lines))[:12_000]


def preview_diff(tool_name: str, args: dict) -> str:
    changes = args.get("files", []) if tool_name == "commit_edits" else [args]
    return "\n".join(_change_diff(item) for item in changes[:12])


_STYLE = Style.from_dict({
    "question": "bold",
    "label-current": "#3b82f6 bold",
    "label": "",
    "footer": "#6b7280",
})


class _ApprovalPicker:
    """临时接管终端的单选审批菜单。"""

    def __init__(self, question: str, options: list[tuple[str, str]]):
        # options 是 (value, label) 列表
        self.question = question
        self.options = options
        self.cursor = 0
        # 选中项的 value；取消时保持 None，run() 据此返回 deny
        self.result = None
        self.app = self._build_app()

    def _render_question(self):
        return FormattedText([("class:question", self.question)])

    def _render_options(self):
        lines: list[tuple[str, str]] = []
        for i, (_value, label) in enumerate(self.options):
            is_cursor = (i == self.cursor)
            pointer = "❯" if is_cursor else " "
            cls_label = "class:label-current" if is_cursor else "class:label"
            lines.append((cls_label, f" {pointer}  {i + 1}. {label}"))
            lines.append(("", "\n"))
        return FormattedText(lines)

    def _render_footer(self):
        return FormattedText([("class:footer", "  ↑↓ 选择 · Enter 确认 · Esc 取消")])

    def _move(self, delta: int):
        self.cursor = (self.cursor + delta) % len(self.options)

    def _build_app(self) -> Application:
        kb = KeyBindings()

        # 堆叠装饰器让一个回调绑定多个键（kb.add 多参数是「按键序列」而非「任选其一」）
        @kb.add("up")
        @kb.add("k")
        def _(event):
            self._move(-1)

        @kb.add("down")
        @kb.add("j")
        def _(event):
            self._move(1)

        @kb.add("enter")
        def _(event):
            self.result = self.options[self.cursor][0]
            self.app.exit()

        @kb.add("escape")
        @kb.add("c-c")
        @kb.add("c-d")
        def _(event):
            self.app.exit()

        # always_hide_cursor 藏掉终端光标，否则会落在左上角压住问句首字
        layout = Layout(HSplit([
            Window(FormattedTextControl(self._render_question), wrap_lines=True, dont_extend_height=True, always_hide_cursor=True),
            Window(FormattedTextControl(self._render_options), wrap_lines=True, dont_extend_height=True, always_hide_cursor=True),
            Window(FormattedTextControl(self._render_footer), height=1, always_hide_cursor=True),
        ]))
        return Application(
            layout=layout,
            key_bindings=kb,
            style=_STYLE,
            full_screen=False,
            mouse_support=False,
            # 选完擦掉整个 picker，滚动区里不留下选项
            erase_when_done=True,
        )

    async def run(self) -> str:
        # 多次审批之间不能沿用上一个菜单里多按的一次回车。
        clear_typeahead(self.app.input)
        try:
            await self.app.run_async()
        except (KeyboardInterrupt, EOFError):
            return "deny"
        finally:
            clear_typeahead(self.app.input)
        return self.result if self.result is not None else "deny"


async def prompt_approval(tool_name: str, args: dict, requester: str = "") -> str:
    """
    工具执行前弹出审批 picker，返回 "once" / "always" / "deny"。
    """
    options = [("once", "仅允许本次")]
    check = TOOL_SELF_CHECKS.get(tool_name)
    if state.mode != PLAN and not requires_manual(tool_name, args) and not (check and check(args) == "ask"):
        scope = "相同路径" if tool_name in {"write_file", "edit_file"} else "完全相同的参数"
        options.append(("always", f"在本会话中允许 {tool_name} 使用{scope}"))
    options.append(("deny", "拒绝"))
    async with in_terminal():
        if tool_name in EDIT_TOOLS:
            diff = await asyncio.to_thread(preview_diff, tool_name, args)
            if diff:
                console.print(Panel(Text(diff), title="文件修改预览"))
        question = f"{requester}是否允许执行 {_format_call(tool_name, args)}？"
        choice = await _ApprovalPicker(question, options).run()
    return choice


async def prompt_plan_approval(plan: str, plan_file: Path) -> tuple[str, str]:
    """展示待审批的计划，返回 approve、keep 或 deny 及可选的修改意见。"""
    import plan_mode

    options = [
        ("approve", f"批准，回到 {state.pre_plan_mode} 模式开始实现"),
        ("keep", "不批准，继续完善计划"),
    ]
    async with in_terminal():
        console.print(Panel(Markdown(plan), title=Text(str(plan_file)), border_style="magenta"))
        diff = plan_mode.review_diff(plan_file, plan)
        if diff:
            console.print(Panel(Text(redact(diff)), title="相较上次退回的计划"))
        choice = await _ApprovalPicker("是否批准这份计划，开始动手？", options).run()
        if choice != "keep":
            return choice, ""

        kb = KeyBindings()

        @kb.add("escape")
        def cancel(event):
            event.app.exit(exception=EOFError)

        prompt = PromptSession(key_bindings=kb)
        try:
            feedback = await prompt.prompt_async("告诉模型要改什么（直接回车跳过，Esc 取消）：")
        except (KeyboardInterrupt, EOFError):
            return "deny", ""
        finally:
            clear_typeahead(prompt.app.input)
        return "keep", feedback.strip()
