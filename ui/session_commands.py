"""会话切换与回退。命令分发和消息渲染由 commands.py 负责。"""
import asyncio
import sys

import questionary
from prompt_toolkit.application import in_terminal
from pydantic_ai import BinaryContent

import compact
import permissions
import plan_mode
import session
import session_recovery
from agent import ReadFileState
from background_jobs import JobRegistry
from file_history import Checkpoint, FileHistory
from memory import recall
from plan_state import Review
from tasks_store import TasksStore
from .render import console
from .session_state import SessionState


def _swap_job_registry(state: SessionState, session_id: str) -> None:
    """日志可保留，运行中的进程和未发送的通知不跨会话。"""
    killed = state.job_registry.shutdown()
    if killed:
        console.print(f"已终止旧会话中 {killed} 个运行中的任务。", style="dim")
    state.job_registry = JobRegistry(session_id)
    state.cache_safe_params = None


def cmd_new(state: SessionState) -> bool:
    """换一个会话 ID，清空内存状态，保留旧会话文件。"""
    try:
        state.flush_history()
    except (OSError, ValueError):
        console.print("仍有未保存的对话，无法安全切换会话。", style="yellow")
        return True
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
    state.history_replaced()
    permissions.revoke()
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
    state.history_replaced()
    # 回退对话时也要忘记之后的临时问答。旧请求即便刚好结束也只会写入旧列表。
    state.btw_exchanges = []
    state.surfaced_memories = surfaced
    state.compact_failures = 0
    state.last_api_calls.clear()
    state.read_file_state = ReadFileState()


async def _load_for_resume(selected: str):
    """修复是显式选择。退出、取消或无法找到完整前缀时不改原文件。"""
    try:
        with session.session_lock(selected):
            return session_recovery.load(selected)
    except ValueError:
        if not sys.stdin.isatty():
            raise
        # 会话本身完好时，故障来自恢复日志。不能把旧的补写记录当作损坏的对话。
        try:
            session.load_history(selected)
        except ValueError:
            pass
        else:
            raise
        original, messages = session_recovery.repair_prefix(selected)
        async with in_terminal():
            confirmed = await questionary.confirm(
                f"会话尾部损坏，备份原件并恢复前 {len(messages)} 条完整消息？", default=False,
            ).ask_async()
        if not confirmed:
            raise
        backup = session_recovery.repair(selected, original, messages)
        console.print(f"已保留损坏原件 {backup}", markup=False)
        return messages, "", ""


async def resume(state: SessionState, print_part) -> bool:
    """选择历史会话，恢复上下文和用量，再回放已经保存的消息。"""
    try:
        state.flush_history()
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
        history, prompt, partial = await _load_for_resume(selected)
        plan_file = plan_mode.plan_file_path(selected)
        review = Review.load(plan_file).check_version(plan_file)
        tasks_store = TasksStore(selected)
        file_history = FileHistory(selected)
        if state.session_id == selected and state.job_registry.busy:
            console.print("本会话还有后台任务，结束后再重新加载。", style="yellow")
            return True
        _replace_history(state, history, session_id=selected)
    except (EOFError, KeyboardInterrupt):
        return True
    except (OSError, ValueError):
        console.print("无法恢复会话，请检查会话文件和后台命令。当前会话未切换。\n", style="bold yellow")
        return True

    state.tasks_store = tasks_store
    state.file_history = file_history
    state.pending_input = prompt
    state.pending_attachments = []
    permissions.revoke()  # 只有成功恢复时才清除会话授权。
    state.restore_review(review)

    console.print(f"\n已恢复会话 {selected[:8]}，共 {len(history)} 条消息\n", markup=False)
    for msg in history:
        if (msg.metadata or {}).get("compact_summary") and msg.kind == "response":
            compact.print_summary(msg.text or "")
            continue
        if (msg.metadata or {}).get("is_meta"):
            continue  # 记忆和其他自动提醒保留在历史里，回放时不当作用户提问。
        for part in msg.parts:
            print_part(part)
    if prompt:
        console.print("上次请求未完成，已回填原问题。工具可能已执行，请核对后再提交。", style="yellow")
    if partial:
        console.print("中断前的部分回复（仅展示）", style="bold yellow")
        console.print(partial, markup=False, highlight=False)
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


def _commit_checkpoint(state: SessionState, cp: Checkpoint):
    """先保存任务和审批快照，再移除后续检查点。失败时与 JSONL 和工程文件一同回滚。"""
    old_tasks = state.tasks_store.snapshot()
    old_review = Review.load(state.plan_file)
    try:
        restored = Review(**cp.review).check_version(state.plan_file) if cp.review is not None else old_review
    except TypeError as exc:
        raise ValueError("计划快照损坏") from exc

    restore_tasks = cp.tasks is not None and cp.tasks != old_tasks
    if restore_tasks:
        try:
            state.tasks_store.restore(cp.tasks)
        except TypeError as exc:
            raise ValueError("任务快照损坏") from exc
    try:
        if restored != old_review:
            restored.save(state.plan_file)
        state.file_history.drop_from(cp)
    except (OSError, ValueError):
        try:
            if restored != old_review:
                old_review.save(state.plan_file)
        finally:
            if restore_tasks:
                state.tasks_store.restore(old_tasks)
        raise


async def rewind(state: SessionState, pick_checkpoint, pick_channel) -> bool:
    """选择提问前的检查点，再确认回退代码、对话或两者。"""
    if state.job_registry.busy:
        console.print("本会话有运行中或待清理的后台任务，请先用 /jobs 查看并等它们结束。", style="yellow")
        return True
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
            save_checkpoints=lambda: _commit_checkpoint(state, cp),
        )

    # 先恢复文件，再截断对话。提交期间不中途切换协程。
    try:
        with session.session_lock(state.session_id):
            if state.job_registry.busy:
                raise ValueError("确认期间新建了后台任务")
            state.flush_history()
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
        permissions.revoke()
    else:
        state.read_file_state = ReadFileState()
        state.compact_failures = 0
    try:
        if channel != "code":
            session.auxiliary_path(state.session_id, "recovery").unlink(missing_ok=True)
        state.restore_review(Review.load(state.plan_file).check_version(state.plan_file))
    except (OSError, ValueError):
        permissions.set_mode(permissions.PLAN)
        console.print("无法核对审批状态，已收紧到 plan 模式。", style="yellow")

    label = {"both": "对话和代码", "conversation": "对话", "code": "代码"}[channel]
    console.print(f"{label}已回退到所选提问之前。\n")
    return True
