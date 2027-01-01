"""
权限管控：工具执行前，根据当前权限模式决定放行、询问还是拒绝。
"""
import stat
from dataclasses import dataclass, field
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
from ui.render import console


# 五种权限模式
# default：写文件、跑命令要授权，读文件等只读操作自动放行
DEFAULT = "default"
# acceptEdits：读写文件自动放行，其他工具仍需授权
ACCEPT_EDITS = "acceptEdits"
# plan：文件工具只能改本会话的计划，其他需要审批的操作逐次询问。
PLAN = "plan"
# auto：自动允许文件编辑，把仍需审批的调用交给独立的模型请求审查。
AUTO = "auto"
# bypass：一切放行，不再询问
BYPASS = "bypass"

# 权限模式按 Shift+Tab 循环切换的顺序
MODES = [DEFAULT, ACCEPT_EDITS, PLAN, AUTO, BYPASS]

# 提问直接交给用户回答，避免先弹出“是否允许提问”的审批。回答不改变写入或命令权限。
# enter_plan_mode 只收紧权限，exit_plan_mode 自带计划审批，不套用普通工具审批。
READONLY_TOOLS = {
    "read_file", "load_skill", "ask_user_question", "enter_plan_mode", "exit_plan_mode",
}
# 任务工具只管理本会话的进度记录。执行任务需要的文件、命令工具仍单独判断。
TASK_TOOLS = {"task_create", "task_list", "task_get", "task_update"}
# 子 Agent 的每次操作独立检查。job_kill 只接受本会话的任务 ID。
EXEMPT_TOOLS = READONLY_TOOLS | TASK_TOOLS | {"job_kill", "run_agent"}
# 编辑文件类工具，acceptEdits 模式下自动放行
EDIT_TOOLS = {"write_file", "edit_file"}

# 工具自检注册表：通用权限规则只认工具名，但危不危险往往取决于参数，只有工具自己最懂参数的语义
TOOL_SELF_CHECKS = {}


def register_self_check(tool_name: str, check) -> None:
    """
    工具模块调用它挂上自己的自检函数；自检接收 args，返回 "allow" 表示放行，"ask" 表示要求审批，None 表示交给通用规则。
    """
    TOOL_SELF_CHECKS[tool_name] = check


@dataclass
class PermissionState:
    """
    进程级权限状态：当前模式，加上本会话的放行白名单。
    权限模式是进程级的：跨 /new、/resume 保持，不写进 jsonl，重启程序才回到 default。
    白名单是会话级的：用 /new、/resume 切换会话时会清空。
    """
    # 当前权限模式
    mode: str = DEFAULT
    # 本会话内点过「不再询问」的工具名，后续直接放行
    session_allowed: set[str] = field(default_factory=set)
    # 计划获批后恢复进入时的模式，重复进入时保留原值。
    pre_plan_mode: str = DEFAULT


state = PermissionState()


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


def compute_decision(tool_name: str, args: dict, plan_file: Path | None = None) -> str:
    """返回 allow（执行）、ask（需审批）或 deny（直接拒绝）。"""
    # 用户主动切到 bypass 模式后，跳过自检和审批。
    if state.mode == BYPASS:
        return "allow"
    # 工具自检：直接采用放行或审批结论，优先于会话白名单
    check = TOOL_SELF_CHECKS.get(tool_name)
    verdict = check(args) if check else None
    # 规划期间先于白名单、记忆目录等常规豁免判定。子 Agent 没有 plan_file。
    if state.mode == PLAN:
        if tool_name in EDIT_TOOLS:
            if plan_file is not None and is_plan_file(args.get("path", ""), plan_file):
                return "allow"
            return "deny"
        return "allow" if tool_name in EXEMPT_TOOLS or verdict == "allow" else "ask"
    if verdict is not None:
        return verdict
    # 本会话点过「不再询问」的工具：放行
    if tool_name in state.session_allowed:
        return "allow"
    # 读取、提问和任务管理工具都无需审批。
    if tool_name in EXEMPT_TOOLS:
        return "allow"
    # 项目记忆使用普通文件工具，仍需通过读后再写和版本检查。
    if tool_name in EDIT_TOOLS and store.is_memory_path(args.get("path", "")):
        return "allow"
    # acceptEdits 和 auto 都直接放行文件编辑，不额外发起模型请求。
    if state.mode in (ACCEPT_EDITS, AUTO) and tool_name in EDIT_TOOLS:
        return "allow"
    # ask 由工具执行钩子决定是人工确认，还是先走自动审查。
    return "ask"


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
BULKY_ARGS = {"content", "old_string", "new_string"}


def _format_call(tool_name: str, args: dict) -> str:
    """
    把一次工具调用渲染成审批预览，例如 run_command(command=npm test)。
    """
    def show(key, value):
        # 不折叠命令、路径里的空格和换行，控制字符用可见的转义形式显示。
        text = str(value)
        if key in BULKY_ARGS and len(text) > 60:
            return repr(text[:60]) + f"…（共 {len(text)} 字符）"
        return repr(text)

    inner = ", ".join(f"{key}={show(key, value)}" for key, value in args.items())
    return f"{tool_name}({inner})"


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
    note = "（高风险和复合命令仍需审查）" if tool_name in {"run_command", "monitor"} else ""
    options = [("once", "仅允许本次")]
    if state.mode != PLAN:
        options.append(("always", f"允许，并在本会话放行 {tool_name}{note}"))
    options.append(("deny", "拒绝"))
    async with in_terminal():
        question = f"{requester}是否允许执行 {_format_call(tool_name, args)}？"
        choice = await _ApprovalPicker(question, options).run()
    return choice


async def prompt_plan_approval(plan: str, plan_file: Path) -> tuple[str, str]:
    """展示待审批的计划，返回 approve、keep 或 deny 及可选的修改意见。"""
    options = [
        ("approve", f"批准，回到 {state.pre_plan_mode} 模式开始实现"),
        ("keep", "不批准，继续完善计划"),
    ]
    async with in_terminal():
        console.print(Panel(Markdown(plan), title=Text(str(plan_file)), border_style="magenta"))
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
