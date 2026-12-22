"""
权限管控：工具执行前，根据当前权限模式决定放行、询问还是拒绝。
"""

from dataclasses import dataclass, field
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.application import Application, in_terminal
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style
from rich.markdown import Markdown
from rich.panel import Panel

from cherish_code.memory import store
from cherish_code.ui.render import console

# 五种权限模式
# default：写文件、跑命令要授权，读文件等只读操作自动放行
DEFAULT = "default"
# acceptEdits：读写文件自动放行，其他工具仍需授权
ACCEPT_EDITS = "acceptEdits"
# plan：只读地探索和规划，写文件只放行 plan 文件，其他非只读工具每次都要审批
PLAN = "plan"
# auto：本该弹窗的调用交给 LLM classifier 判定，安全就放行，危险才拦截
AUTO = "auto"
# bypass：一切放行，不再询问
BYPASS = "bypass"

# 权限模式按 Shift+Tab 循环切换的顺序，plan 紧跟在 acceptEdits 后面
MODES = [DEFAULT, ACCEPT_EDITS, PLAN, AUTO, BYPASS]

# 只读工具，任何模式都自动放行（读取不会改动系统，放行没风险）
# task_* 工具只触碰 ~/.cherish-code/tasks/ 下的私有数据目录，不影响用户工程目录和系统状态，按只读工具放行不弹审批
# ask_user_question 工具本身就是问用户，再过审批就套娃，和 read_file 同等放行
# job_kill 只终止 agent 自己启动的后台 job，起进程那一步已经审批过，终止是降级操作，直接放行
# run_agent 本身不改动系统，权限下沉到 sub agent 的每一次工具调用上，派 agent 这一步免审批
# enter_plan_mode 只会收紧权限，直接放行；exit_plan_mode 自己就会弹出计划审批，不再套一层
READONLY_TOOLS = {
    "read_file",
    "load_skill",
    "ask_user_question",
    "task_create",
    "task_list",
    "task_get",
    "task_update",
    "job_kill",
    "run_agent",
    "enter_plan_mode",
    "exit_plan_mode",
}
# 编辑文件类工具，acceptEdits 模式下自动放行
EDIT_TOOLS = {"write_file", "edit_file"}

# 工具自检注册表：通用权限规则只认工具名，但危不危险往往取决于参数，只有工具自己最懂参数的语义
TOOL_SELF_CHECKS = {}


def register_self_check(tool_name: str, check) -> None:
    """
    工具模块调用它挂上自己的自检函数；自检接收 args，返回 "ask" 表示要求审批，返回 "allow" 表示确认安全、直接放行，返回 None 表示交给通用规则。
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
    # 进入 plan 模式之前的模式，计划批准后切回这里
    pre_plan_mode: str = DEFAULT
    # 本会话内点过「不再询问」的工具名，后续直接放行
    session_allowed: set = field(default_factory=set)


state = PermissionState()


def compute_decision(tool_name: str, args: dict, plan_file: Path | None = None) -> str:
    """
    纯规则判定：在当前模式下，对给定的工具调用返回 "allow"、"ask" 或 "deny"。
    """
    # bypass 模式：全部放行，连工具自检都不再过问（用户主动选择了这个模式，后果自负）
    if state.mode == BYPASS:
        return "allow"
    # 工具自检看参数下结论：高危调用要求审批，确认安全的直接放行
    check = TOOL_SELF_CHECKS.get(tool_name)
    verdict = check(args) if check else None
    # plan 模式单独判定，不走后面的会话白名单，点过「不再询问」也不能在规划阶段改动系统
    if state.mode == PLAN:
        # 写文件只放行 plan 文件，其余一律拒绝
        if tool_name in EDIT_TOOLS:
            if plan_file and _is_same_file(args.get("path", ""), plan_file):
                return "allow"
            return "deny"
        # 只读工具和自检确认安全的调用（比如 ls、grep 这类只读命令）放行，其余每次都问
        return "allow" if tool_name in READONLY_TOOLS or verdict == "allow" else "ask"
    # 自检的结论优先于会话白名单：要求审批的调用，点过「不再询问」也盖不过
    if verdict:
        return verdict
    # 本会话点过「不再询问」的工具：放行
    if tool_name in state.session_allowed:
        return "allow"
    # 只读工具：任何模式都自动放行
    if tool_name in READONLY_TOOLS:
        return "allow"
    # 写记忆目录自动放行：那是 agent 自己的数据目录，不碰用户工程和系统状态，弹审批只会打断记忆的自动积累
    if tool_name in EDIT_TOOLS and store.is_memory_path(str(args.get("path", ""))):
        return "allow"
    # acceptEdits 和 auto 模式：编辑文件放行，命令等其他工具仍走后面的判定
    # auto 模式包含这条是个 fast path——文件编辑用现成规则就能判，不值得多花一次 classifier 请求
    if state.mode in (ACCEPT_EDITS, AUTO) and tool_name in EDIT_TOOLS:
        return "allow"
    # default 模式，或没命中任何放行规则：询问用户
    return "ask"


def _is_same_file(path: str, target: Path) -> bool:
    return bool(path) and Path(path).resolve() == target.resolve()


def set_mode(mode: str) -> None:
    # 切进 plan 模式时记下原来的模式，计划批准后切回去
    if mode == PLAN and state.mode != PLAN:
        state.pre_plan_mode = state.mode
    state.mode = mode


def cycle_mode() -> str:
    """
    按 MODES 的顺序切到下一个模式，到末尾后回到开头。
    """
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
        text = " ".join(str(value).split())
        if key in BULKY_ARGS and len(text) > 60:
            return text[:60] + "..."
        return text

    inner = ", ".join(f"{key}={show(key, value)}" for key, value in args.items())
    return f"{tool_name}({inner})"


_STYLE = Style.from_dict(
    {
        "question": "bold",
        "label-current": "#3b82f6 bold",
        "label": "",
        "footer": "#6b7280",
    }
)


class _ApprovalPicker:
    """
    手绘单选审批 picker，视觉对齐 ask_user_question 的 picker。
    """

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
            is_cursor = i == self.cursor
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
        def _(event):
            self.app.exit()

        # always_hide_cursor 藏掉终端光标，否则会落在左上角压住问句首字
        layout = Layout(
            HSplit(
                [
                    Window(
                        FormattedTextControl(self._render_question),
                        wrap_lines=True,
                        dont_extend_height=True,
                        always_hide_cursor=True,
                    ),
                    Window(
                        FormattedTextControl(self._render_options),
                        dont_extend_height=True,
                        always_hide_cursor=True,
                    ),
                    Window(FormattedTextControl(self._render_footer), height=1, always_hide_cursor=True),
                ]
            )
        )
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
        await self.app.run_async()
        return self.result if self.result is not None else "deny"


async def prompt_approval(tool_name: str, args: dict, requester: str = "") -> str:
    """
    工具执行前弹出审批 picker，返回 "once" / "always" / "deny"。请求来自 sub agent 时用 requester 前缀标明身份。
    """
    options = [
        ("once", "允许"),
        ("always", f"允许，且本会话不再询问 {tool_name}"),
        ("deny", "拒绝"),
    ]
    async with in_terminal():
        question = f"{requester}是否允许执行 {_format_call(tool_name, args)}？"
        choice = await _ApprovalPicker(question, options).run()
    return choice


async def prompt_plan_approval(plan: str, plan_file: Path) -> tuple[str, str]:
    """
    展示计划并弹出审批 picker，返回（选择, 反馈）：选择是 "approve"、表示继续规划的 "keep"，或按 Esc 取消时的 "deny"。
    """
    options = [
        ("approve", f"批准，回到 {state.pre_plan_mode} 模式开始实现"),
        ("keep", "不批准，继续完善计划"),
    ]
    feedback = ""
    async with in_terminal():
        console.print(Panel(Markdown(plan), title=str(plan_file), border_style="magenta"))
        choice = await _ApprovalPicker("是否批准这份计划，开始动手？", options).run()
        if choice == "keep":
            feedback = await PromptSession().prompt_async("告诉模型要改什么（直接回车跳过）：")
    return choice, feedback.strip()
