import asyncio
import difflib
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

import questionary
from prompt_toolkit.application import in_terminal
from pydantic_ai import BinaryContent
from pydantic_ai.run import AgentRun
from rich.markdown import Heading, Markdown
from rich.markup import escape
from rich.padding import Padding

import btw
import compact
import fork
import images
import mcp_servers
import permissions
import plan_mode
import session
import subagents
from agent import AgentDeps, ReadFileState, agent
from agent.deps import CacheSafeParams
from background_jobs import JobRegistry
from file_history import Checkpoint, FileHistory
from memory import background, recall, store
from tasks_store import TasksStore
from .render import console, print_step, print_welcome_banner
from .rewind import pick_channel, pick_checkpoint


class LeftAlignedHeading(Heading):
    """
    rich 默认把 Markdown 标题渲染成居中对齐，宽终端里看着像错位，覆盖成左对齐。
    """
    def __rich_console__(self, console, options):
        text = self.text
        text.justify = "left"
        yield text


# 全局替换 Markdown 的标题渲染元素
Markdown.elements["heading_open"] = LeftAlignedHeading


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

    def __post_init__(self):
        # dataclass 先生成 session_id，再用它找到同一会话的任务目录。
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


@dataclass
class Command:
    name: str
    description: str
    # handler 返回 False 表示主循环应当退出
    handler: Callable[..., bool | Awaitable[bool]]
    takes_args: bool = False


def _truncate(text, limit: int = 120) -> str:
    """
    截断并 escape，用于 tool 参数 / 返回值 / 用户输入这类可能过长的内容。
    """
    text = str(images.describe(text)).strip()
    text = text if len(text) <= limit else text[:limit] + "..."
    return escape(text)


def _full(text) -> str:
    """
    完整显示，只做 escape 不截断，用于 thinking 和 assistant text 这种用户关心的内容。
    """
    return escape(str(text).strip())


def _file_error(part) -> bool:
    """部分文件错误按普通字符串交给模型，终端仍要显示失败。"""
    if not isinstance(part.content, str):
        return False
    return part.tool_name in ("read_file", "edit_file", "write_file") and part.content.startswith(
        ("错误：", "警告：", f"工具 {part.tool_name} 执行出错")
    )


def _task_result(name: str, content) -> str | None:
    """压缩终端里的任务结果，模型和会话保留完整的结构化数据。"""
    if name == "task_list" and isinstance(content, list):
        tasks = content
    elif isinstance(content, dict):
        if content.get("deleted"):
            return f"已删除任务 #{content['task_id']}"
        tasks = [content.get("task", content)]
    else:
        return None
    lines = []
    for task in tasks:
        if not isinstance(task, dict) or "id" not in task or "subject" not in task:
            return None
        status = task.get("status", "pending")
        lines.append(f"#{task['id']} [{status}] {task['subject']}")
        if name == "task_get":
            lines.append(f"  {task.get('description', '')}")
        for field, label in (("blocked_by", "前置任务"), ("blocks", "后续任务")):
            if task.get(field):
                lines.append(f"  {label} " + "、".join(f"#{tid}" for tid in task[field]))
    return "\n".join(lines) or "当前会话没有任务"


def _format_part_line(part) -> Optional[str]:
    """
    把一条消息里的单个 part 格式化为带 Rich markup 的字符串。
    版式：图标 + role 标签独占一行，内容换行到下一行，不用「|」分隔。
    """
    # 内容行统一缩进 2 格，和图标（占 2 格：图标 + 空格）后的 role 名对齐
    kind = part.part_kind
    if kind == "user-prompt":
        return f"[cyan]❯ user[/]\n  {_truncate(part.content)}"
    if kind == "thinking":
        # thinking 整块 dim，弱化视觉权重；不截断，完整保留思考过程
        return f"[dim]✻ thinking[/]\n  [dim]{_full(part.content)}[/]"
    if kind == "text":
        content = (part.content or "").strip()
        if not content:
            return None
        # assistant 是用户最关心的最终回答，完整显示
        return f"[green]● assistant[/]\n  {_full(content)}"
    if kind == "tool-call":
        if part.tool_name == "ask_user_question":
            return "[cyan]? 主动提问[/]\n  [dim]ask_user_question[/]"
        if part.tool_name == "read_file" and part.tool_call_id.startswith("mention_"):
            return f"[cyan]@ 引用文件[/]\n  {_truncate(part.args_as_dict().get('path', ''), 500)}"
        # 命令、路径动辄上百字符，参数放宽到 500 字符再截断
        return f"[yellow]⏺ tool_call[/]\n  [yellow dim]{part.tool_name}({_truncate(part.args, 500)})[/]"
    if kind == "tool-return" and part.metadata == {"denied": True}:
        return f"[yellow]✘ 已拒绝[/]\n  {part.tool_name}（未执行）"
    if kind == "tool-return" and part.metadata == {"auto_blocked": True}:
        return f"[red]✘ 自动拦截[/]\n  {_truncate(part.content)}"
    if kind == "tool-return" and part.outcome == "retried":
        # 工具抛 ModelRetry 后，SDK 把错误作为 outcome 为 retried 的工具结果反馈给模型
        return f"[yellow]✘ tool_retry[/]\n  [yellow dim]{part.tool_name} -> {_truncate(part.content)}[/]"
    if kind == "tool-return" and (part.outcome != "success" or _file_error(part)):
        return f"[red]✘ tool_return[/]\n  {part.tool_name} -> {_truncate(part.content)}"
    if kind == "tool-return" and part.tool_name in permissions.TASK_TOOLS:
        summary = _task_result(part.tool_name, part.content)
        if summary is not None:
            return f"[magenta]✔ {part.tool_name}[/]\n  {_full(summary)}"
    if kind == "tool-return" and part.tool_name == "ask_user_question":
        content = str(part.content)
        if content.startswith("用户取消了提问"):
            return "[yellow]已取消提问[/]\n  未提交答案"
        if content.startswith("用户回答如下："):
            answers = content.removeprefix("用户回答如下：\n").removesuffix("\n请基于这些回答继续。")
            return f"[cyan]✔ 已提交回答[/]\n  {_full(answers)}"
    if kind == "tool-return":
        return f"[magenta]✔ tool_return[/]\n  [magenta dim]{part.tool_name} -> {_truncate(part.content)}[/]"
    return None


def print_assistant_markdown(content: str) -> None:
    """
    模型的回复天然是 Markdown 格式，整块渲染出来，而不是打印原始文本。
    """
    console.print("[green]● assistant[/]")
    # Markdown 是块级渲染对象，没法跟在行内前缀后面，所以另起一行渲染；左缩进 2 格和 role 名对齐
    console.print(Padding(Markdown(content), (0, 0, 0, 2)))


_PREVIEW_MAX_LINES = 8


def _preview_numbered(content: str, *, numbered: bool = False) -> str:
    """只折叠终端预览。读取结果已有真实行号，写入预览从 1 开始编号。"""
    lines = content.splitlines()
    width = len(str(len(lines)))
    out = []
    for i, line in enumerate(lines[:_PREVIEW_MAX_LINES], 1):
        if numbered:
            out.append(f"[dim]{escape(line)}[/]")
        else:
            out.append(f"[green]{i:>{width}}[/] {escape(line)}")
    if len(lines) > _PREVIEW_MAX_LINES:
        out.append(f"[dim]… +{len(lines) - _PREVIEW_MAX_LINES} 行[/]")
    return "\n".join(out) or "[dim](空文件)[/]"


def _preview_diff(old: str, new: str) -> str:
    """显示提议的改动。跳过 ndiff 自带的字符级提示行。"""
    before, after = old.splitlines(), new.splitlines()
    if old != new and before == after:
        # 仅换行符改变时，保留可见的转义字符，否则预览看起来没有变化。
        before, after = [repr(old)], [repr(new)]
    colors = {"- ": "red", "+ ": "green", "  ": "dim"}
    out = []
    for line in difflib.ndiff(before, after):
        tag = line[:2]
        if tag in colors:
            out.append(f"[{colors[tag]}]{tag}{escape(line[2:])}[/]")
    return "\n".join(out)


def _print_file_op(part) -> bool:
    """工具请求先展示计划，实际是否成功以后续 tool-return 为准。"""
    if part.part_kind == "tool-call" and part.tool_name in ("edit_file", "write_file"):
        args = part.args_as_dict()
        is_edit = part.tool_name == "edit_file"
        fields = ("path", "old_string", "new_string") if is_edit else ("path", "content")
        # 工具参数此时尚未经过框架校验。无效参数保留原始显示，交给框架纠错。
        if not all(isinstance(args.get(key), str) for key in fields):
            return False
        path = escape(args["path"])
        if is_edit:
            preview = _preview_diff(args["old_string"], args["new_string"])
            if args.get("replace_all") is True:
                path += ", replace_all=true"
        else:
            preview = _preview_numbered(args["content"])
        print_step("[yellow]⏺ tool_call[/]", f"[yellow dim]{part.tool_name}({path})[/]\n{preview}")
        return True
    if part.part_kind == "tool-return" and part.tool_name == "read_file":
        if part.outcome != "success" or part.metadata or _file_error(part):
            return False
        preview = _preview_numbered(str(images.describe(part.content)), numbered=True)
        print_step("[magenta]✔ tool_return[/]", f"[magenta dim]read_file[/]\n{preview}")
        return True
    return False


def print_part(part) -> None:
    """实时输出与历史回放共用同一套 Markdown、文件预览和工具状态展示。"""
    if part.part_kind == "text":
        content = (part.content or "").strip()
        if content:
            print_assistant_markdown(content)
            # 每个 role block 末尾留一个空行，块与块之间不那么挤
            console.print()
        return
    if _print_file_op(part):
        return
    line = _format_part_line(part)
    if line:
        label, _, body = line.partition("\n")
        # body 形如 "  [markup]…"，去掉字面前导 2 空格，交给 print_step 用 Padding 缩进（折行续行也保持缩进）
        print_step(label, body[2:])


def cmd_exit(state: SessionState) -> bool:
    console.print("再见 👋")
    return False


def cmd_help(state: SessionState) -> bool:
    console.print("可用命令：")
    for cmd in COMMANDS.values():
        console.print(f"  /{cmd.name:<10} {cmd.description}")
    console.print()
    return True


def _swap_job_registry(state: SessionState, session_id: str) -> None:
    """日志可保留，运行中的进程和未发送的通知不跨会话。"""
    killed = state.job_registry.shutdown()
    if killed:
        console.print(f"已终止旧会话中 {killed} 个运行中的任务。", style="dim")
    state.job_registry = JobRegistry(session_id)
    state.cache_safe_params = None


def cmd_new(state: SessionState) -> bool:
    """换一个会话 ID，清空内存状态，保留旧会话文件。"""
    session_id = session.new_session_id()
    tasks_store = TasksStore(session_id)
    file_history = FileHistory(session_id)
    _swap_job_registry(state, session_id)
    state.tasks_store = tasks_store
    state.file_history = file_history
    state.pending_input = ""
    state.pending_attachments = []
    state.compact_failures = 0
    state.session_id = session_id
    state.read_file_state = ReadFileState()
    state.btw_exchanges = []
    state.history.clear()
    state.surfaced_memories.clear()
    state.input_tokens = 0
    state.output_tokens = 0
    state.last_api_calls.clear()
    permissions.state.session_allowed.clear()
    console.print("已开启新会话\n")
    return True


def _summary_line(mtime, prompt: str) -> str:
    prompt = " ".join(prompt.split())
    if len(prompt) > 50:
        prompt = prompt[:50] + "..."
    return f"{mtime:%m-%d %H:%M}  {prompt}"


def _replace_history(state: SessionState, history: list, *, session_id: str | None = None) -> None:
    """恢复会话或回退对话后，从保留的消息重建派生状态。"""
    tokens = compact.total_tokens(history)
    surfaced = recall.surfaced_in(history)
    if session_id is not None:
        # 先校验目标历史，旧命令顺利终止后才切换。/rewind 沿用本会话的注册表。
        _swap_job_registry(state, session_id)
        state.session_id = session_id
    state.input_tokens, state.output_tokens = tokens
    state.history = history
    # 回退对话时也要忘记之后的临时问答。旧请求即便刚好结束也只会写入旧列表。
    state.btw_exchanges = []
    state.surfaced_memories = surfaced
    state.compact_failures = 0
    state.last_api_calls.clear()
    state.read_file_state = ReadFileState()


async def cmd_resume(state: SessionState) -> bool:
    """选择历史会话，恢复上下文和用量，再回放已经保存的消息。"""
    try:
        sessions = session.list_sessions()
        if not sessions:
            console.print("当前项目没有可恢复的历史会话\n")
            return True
        choices = [
            questionary.Choice(title=f"{sid[:8]}  {_summary_line(mtime, prompt)}", value=sid)
            for sid, mtime, prompt in sessions
        ]
        # 暂停常驻输入框，把键盘交给会话菜单。
        async with in_terminal():
            selected = await questionary.select(
                "选择会话", choices=choices, instruction="（↑↓ 移动，回车恢复，Ctrl+C 取消）"
            ).ask_async()
        if selected is None:
            return True
        # 读取和校验都成功后才切换，取消或文件损坏时保留当前会话。
        history = session.load_history(selected)
        tasks_store = TasksStore(selected)
        file_history = FileHistory(selected)
        _replace_history(state, history, session_id=selected)
    except (EOFError, KeyboardInterrupt):
        return True
    except (OSError, ValueError):
        console.print("无法恢复会话，请检查会话文件和后台命令。当前会话未切换。\n", style="bold yellow")
        return True

    state.tasks_store = tasks_store
    state.file_history = file_history
    state.pending_input = ""
    state.pending_attachments = []
    permissions.state.session_allowed.clear()  # 只有成功恢复时才清除会话授权。

    console.print(f"\n已恢复会话 {selected[:8]}，共 {len(history)} 条消息\n", markup=False)
    for msg in history:
        if (msg.metadata or {}).get("compact_summary") and msg.kind == "response":
            compact.print_summary(msg.text or "")
            continue
        if (msg.metadata or {}).get("is_meta"):
            continue  # 记忆和其他自动提醒保留在历史里，回放时不当作用户提问。
        for part in msg.parts:
            print_part(part)
    return True


def _pasted_images(message, cp: Checkpoint) -> list[BinaryContent]:
    """只回填当时粘贴的附件，@ 路径在再次提交时从磁盘读取。"""
    meta = message.metadata or {}
    # 失败的提问和下一轮成功提问可能具有相同的历史下标，不能取走下一轮的图片。
    if meta.get("checkpoint_timestamp") != cp.timestamp or meta.get("is_meta"):
        return []
    indices = meta.get("pasted_image_indices")
    if not isinstance(indices, list) or not message.parts or message.parts[0].part_kind != "user-prompt":
        return []
    content = message.parts[0].content
    if not isinstance(content, (list, tuple)):
        return []
    attachments = []
    for number, position in enumerate(indices, 1):
        if type(position) is not int or not 0 <= position < len(content):
            return []
        image = content[position]
        if not isinstance(image, BinaryContent) or not image.is_image or f"[Image #{number}]" not in cp.prompt:
            return []
        attachments.append(image)
    return attachments


async def _history_before(state: SessionState, cp: Checkpoint) -> tuple[list, list[BinaryContent]]:
    """从当前段或存档中截取目标前缀，并在截断前取出提问里的粘贴附件。"""
    source = state.history
    if cp.archive_name is not None:
        source = await asyncio.to_thread(
            session.load_archive, state.session_id, cp.archive_name, cp.archive_digest,
        )
    index = cp.history_index
    if not 0 <= index <= len(source):
        raise ValueError("检查点与会话历史不一致")
    # 工具调用也是 response，在这里截断会丢掉与它配对的工具结果。
    if index and (source[index - 1].kind != "response" or source[index - 1].tool_calls):
        raise ValueError("检查点位于未完成的对话中")
    attachments = _pasted_images(source[index], cp) if index < len(source) else []
    return source[:index], attachments


async def cmd_rewind(state: SessionState) -> bool:
    """选择提问前的检查点，再确认回退代码、对话或两者。"""
    fh = state.file_history
    if not fh.checkpoints:
        console.print("暂无检查点，发送普通消息时会自动创建。\n")
        return True
    cp = await pick_checkpoint(fh)
    if cp is None:
        return True
    try:
        plan = await asyncio.to_thread(fh.diff_stats, cp)
    except (OSError, ValueError):
        plan = None  # 备份不可读时仍可只退对话。
    conversation_available = True
    if cp.archive_name is not None:
        # 只检查选中的存档。即使存档丢失，独立保存的文件版本仍然可用。
        try:
            digest = await asyncio.to_thread(session.archive_digest, state.session_id, cp.archive_name)
            conversation_available = digest == cp.archive_digest
        except (OSError, ValueError):
            conversation_available = False
    channel = await pick_channel(cp, plan, conversation_available=conversation_available)
    if channel is None or (channel != "code" and not conversation_available):
        return True

    if channel in ("conversation", "both"):
        try:
            # 菜单确认期间存档可能变化，先重新校验并读取，再动工作区文件。
            remaining, attachments = await _history_before(state, cp)
        except (OSError, ValueError):
            console.print("检查点与会话或存档不一致，已取消回退。仍可尝试只退代码。\n", style="yellow")
            return True

    def save_conversation():
        session.rewrite_messages(
            state.session_id, remaining, expected=state.history,
            save_checkpoints=lambda: fh.drop_from(cp),
        )

    # 先恢复文件，再截断对话。提交期间不中途切换协程。
    try:
        if channel == "conversation":
            save_conversation()
        elif channel in ("code", "both") and plan is not None:
            fh.rewind_files(cp, plan, finish=save_conversation if channel == "both" else None)
        else:
            return True
    except (OSError, ValueError):
        console.print("回退失败，请检查文件、会话是否已变化及存储权限。当前对话未截断。\n", style="yellow")
        return True
    if channel in ("conversation", "both"):
        _replace_history(state, remaining)
        state.pending_input = cp.prompt
        state.pending_attachments = attachments
    else:
        state.read_file_state = ReadFileState()
        state.compact_failures = 0

    label = {"both": "对话和代码", "conversation": "对话", "code": "代码"}[channel]
    console.print(f"{label}已回退到所选提问之前。\n")
    return True


async def cmd_compact(state: SessionState, args: str = "") -> bool:
    """允许用户指定本次摘要要保留的内容。"""
    try:
        await compact.run_compact(state, custom_instructions=args)
    except Exception as exc:
        # 不把可能含有对话正文或凭据的服务端报错打印出来。
        console.print(f"压缩失败（{type(exc).__name__}），保留原对话。\n", style="bold red")
    return True


def cmd_status(state: SessionState) -> bool:
    console.print(f"模型：           {state.model_name}")
    console.print(f"权限模式：       {permissions.state.mode}")
    allowed = ", ".join(sorted(permissions.state.session_allowed)) or "无"
    plan_file = plan_mode.plan_file_path(state.session_id)
    if permissions.state.mode == permissions.PLAN:
        console.print(f"计划获批后恢复： {permissions.state.pre_plan_mode}")
        allowed += "（规划期间不生效）"
    if permissions.state.mode == permissions.PLAN or plan_file.exists():
        console.print(f"计划文件：       {plan_file}", markup=False)
    console.print(f"本会话放行工具： {allowed}", markup=False)
    console.print(f"会话 ID：        {state.session_id}", markup=False)
    console.print(f"历史消息条数：    {len(state.history)}")
    checkpoints = state.file_history.checkpoints
    archived = sum(cp.archive_name is not None for cp in checkpoints)
    console.print(f"回退检查点：      {len(checkpoints)}（当前 {len(checkpoints) - archived}，压缩前 {archived}）")
    used = compact.context_tokens(state.history)
    threshold = compact.compact_threshold()
    if used:
        console.print(f"当前上下文估算：  {used:,} / {threshold:,} tokens（自动压缩阈值的 {used * 100 // threshold}%）")
    else:
        console.print(f"当前上下文估算：  暂无数据（自动压缩阈值 {threshold:,} tokens）")
    if state.compact_failures >= compact.MAX_COMPACT_FAILURES:
        console.print("自动压缩已暂停，可用 /compact 手动重试。", style="yellow")
    tasks = state.tasks_store.list()
    if tasks:
        completed = sum(t.status == "completed" for t in tasks)
        console.print(f"任务进度：       {completed}/{len(tasks)} 已完成")
    console.print(f"累计输入 tokens：{state.input_tokens}")
    console.print(f"累计输出 tokens：{state.output_tokens}\n")
    return True


def cmd_jobs(state: SessionState) -> bool:
    """列出本会话的后台命令、子 Agent 和监控，保留已结束任务的日志位置。"""
    jobs = [job for job in state.job_registry.list() if job.background]
    if not jobs:
        console.print("本会话还没有后台任务。\n")
    for job in jobs:
        command = " ".join(job.description.splitlines())
        code = f"（exit code {job.returncode}）" if job.returncode is not None else ""
        console.print(f"  {job.id} [{job.status}] {job.kind}  {command}{code}", markup=False)
        console.print(f"    日志：{job.log_path}\n", markup=False)
    return True


def cmd_agents(state: SessionState) -> bool:
    """打印当前进程已注册的类型，不请求模型。"""
    for item in subagents.list_agent_types():
        source = "内置" if item.source == "built-in" else item.source
        limit = f" · 最多 {item.max_turns} 次模型请求" if item.max_turns else ""
        console.print(f"  {item.name}（{source}）{limit}", style="bold", markup=False)
        console.print(f"    {item.description}", markup=False)
        console.print(f"    工具：{', '.join(item.tool_names)}\n", markup=False)
    console.print(f"  fork（继承主对话） · 最多 {fork.FORK_MAX_TURNS} 次模型请求", style="bold")
    console.print("    用 /subtask 或 run_agent 派出，仅报告结果。文件、命令和 MCP 仍需经过权限检查。\n")
    return True


def cmd_mcp(state: SessionState) -> bool:
    """读取进程内的连接记录，不重新连接或请求模型。"""
    if not mcp_servers.RECORDS:
        console.print(
            f"未配置 MCP 服务。请在项目 .mcp.json 或 {mcp_servers.USER_CONFIG} 中添加。\n",
            markup=False,
        )
    for record in mcp_servers.RECORDS:
        console.print(f"{record.name}  {record.transport}", style="bold", markup=False)
        if record.status == "connected":
            console.print(f"  已连接，{len(record.tool_names)} 个工具", style="green")
            for name in record.tool_names:
                console.print(f"    - {name}", markup=False)
        elif record.status == "failed":
            console.print(f"  连接失败：{record.error}", style="red", markup=False)
        else:
            label = {"pending": "连接中", "closed": "已断开", "skipped": "已跳过"}
            console.print(f"  {label[record.status]} {record.error}", style="yellow", markup=False)
        console.print()
    return True


def cmd_memory(state: SessionState) -> bool:
    """查看当前项目的记忆清单和索引，不请求模型。"""
    console.print(f"记忆目录：{store.memory_dir()}\n", markup=False)
    headers = store.scan_memory_files()
    if not headers:
        console.print("还没有任何记忆。\n")
    for header in headers:
        age = store.age_text(store.age_days(header.mtime))
        console.print(f"  [{header.type or '?'}] {header.filename}（{age}）", markup=False)
        console.print(f"      {header.description}", style="dim", markup=False)
    index = store.read_index()
    if index:
        console.print("\nMEMORY.md 索引")
        console.print(Padding(Markdown(index), (0, 0, 0, 2)))
    console.print()
    return True


async def cmd_dream(state: SessionState) -> bool:
    """手动整理跳过时间和会话数门槛，等待后台 Agent 返回结果。"""
    if permissions.state.mode == permissions.PLAN:
        console.print("plan 模式下暂停写入长期记忆，退出规划后可再运行 /dream。")
        return True
    console.print("开始整理记忆…")
    try:
        await background.dream(list(state.history), force=True, session_id=state.session_id)
    except Exception as exc:
        console.print(f"整理失败（{type(exc).__name__}）。", style="bold red")
    console.print()
    return True


def cmd_api_detail(state: SessionState) -> bool:
    """
    显示最近一轮 user input 触发的所有 model API 调用元数据。
    """
    if not state.last_api_calls:
        console.print("(还没有任何模型调用记录，先发一条消息再来看)\n")
        return True

    console.print(f"最近完成的一轮有 {len(state.last_api_calls)} 个模型请求（重试合并显示）\n")

    for i, call in enumerate(state.last_api_calls, 1):
        console.print(f"[bold]Call #{i}[/]")
        console.print(f"  Request:")
        console.print(f"    model:        {call.model}")
        console.print(f"    attempts:     {call.attempts} 次（含首次）")
        console.print(f"    messages:     {call.messages_count} 条")
        if call.last_is_meta:
            console.print(f"    last_message: [dim]◇ system[/]\n  {_truncate(call.last_part.content)}")
        elif call.last_part is not None:
            preview = _format_part_line(call.last_part)
            if preview:
                console.print(f"    last_message: {preview}")
        console.print(f"    tools:        {', '.join(call.tools)}")
        console.print(f"  Response:")
        console.print(f"    finish_reason: {call.finish_reason}")
        console.print(f"    parts:         {', '.join(call.parts_kinds)}")
        console.print(f"    usage:         input={call.input_tokens}, output={call.output_tokens}")
        console.print()
    return True


async def cmd_btw(state: SessionState, args: str = "") -> bool:
    """在主任务执行中也能追问。只显示临时回答，不调用主循环的 apply_result。"""
    question = args.strip()
    if not question:
        console.print("用法：/btw <问题>\n")
        return True
    run = state.live_run
    if run is not None:
        messages = run.all_messages()
        saved = run.ctx.deps.user_deps.cache_safe_params
    else:
        messages = state.history
        saved = state.cache_safe_params
    if not messages or saved is None:
        console.print("当前会话还没有可复用的模型请求，请先正常发一条消息。\n")
        return True
    exchanges = state.btw_exchanges
    answer = await btw.ask_side_question(question, messages, exchanges, saved)
    if exchanges is state.btw_exchanges:
        console.print("[magenta]✦ btw[/]")
        console.print(Padding(Markdown(answer), (0, 0, 0, 2)))
        console.print()
    return True


async def cmd_subtask(state: SessionState, args: str = "") -> bool:
    """在当前对话的副本上启动后台任务。完成后由后台通知机制回传报告。"""
    task = args.strip()
    if not task:
        console.print("用法：/subtask <任务>\n")
        return True
    if not state.history or state.cache_safe_params is None:
        console.print("当前会话还没有可复用的模型请求，请先正常发一条消息。\n")
        return True
    description = " ".join(task.split())[:30]
    job = await fork.spawn_fork(agent, state.history, task, description, state.agent_deps())
    console.print(f"已 fork 出 {job.id}，在后台执行：{task}\n", markup=False)
    return True


COMMANDS = {
    "new": Command("new", "开启新会话", cmd_new),
    "resume": Command("resume", "恢复历史会话", cmd_resume),
    "rewind": Command("rewind", "选择提问（含压缩前），回退对话、代码或两者", cmd_rewind),
    "compact": Command("compact", "压缩上下文并保留回退点，可附加保留重点", cmd_compact, takes_args=True),
    "btw": Command("btw", "临时提问，不打断主任务，不写回主对话", cmd_btw, takes_args=True),
    "subtask": Command("subtask", "派出继承当前上下文的后台 fork", cmd_subtask, takes_args=True),
    "status": Command("status", "显示当前会话状态", cmd_status),
    "jobs": Command("jobs", "查看后台命令、子 Agent 和 monitor 的状态及日志路径", cmd_jobs),
    "agents": Command("agents", "查看子 Agent 类型、来源和可用工具", cmd_agents),
    "mcp": Command("mcp", "查看 MCP 服务状态和工具", cmd_mcp),
    "memory": Command("memory", "查看当前项目的长期记忆", cmd_memory),
    "dream": Command("dream", "立即整理合并长期记忆", cmd_dream),
    "api-detail": Command("api-detail", "显示最近一轮 model API 调用详情", cmd_api_detail),
    "help": Command("help", "显示可用命令", cmd_help),
    "exit": Command("exit", "退出程序", cmd_exit),
}
