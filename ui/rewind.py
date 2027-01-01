"""回退菜单。先看每轮改动并选检查点，再看累计差异并选择回退范围。"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from prompt_toolkit.application import Application, in_terminal
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.input.typeahead import clear_typeahead
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Dimension, HSplit, Layout, ScrollOffsets, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style

if TYPE_CHECKING:
    from file_history import Checkpoint, FileChange, FileHistory


_STYLE = Style.from_dict({
    "question": "bold",
    "current": "#3b82f6 bold",
    "desc": "#808080",
    "plus": "#10b981",
    "minus": "#ef4444",
    "warning": "ansiyellow bold",
})


def _one_line(prompt: str) -> str:
    text = " ".join(prompt.split())
    if not text.isprintable():
        text = repr(text)
    return text if len(text) <= 64 else text[:63] + "…"


def _age_text(timestamp: float) -> str:
    seconds = max(0, time.time() - timestamp)
    for unit, name in ((86400, "天"), (3600, "小时"), (60, "分钟")):
        if seconds >= unit:
            return f"{int(seconds // unit)} {name}前"
    return "刚刚"


def _counts(plus: int, minus: int) -> list[tuple[str, str]]:
    return [("class:plus", f" +{plus}"), ("class:minus", f" -{minus}")]


def _summary(changes: list[FileChange]) -> list[tuple[str, str]]:
    if not changes:
        return [("class:desc", "无代码改动")]
    name = Path(changes[0].path).name if len(changes) == 1 else f"{len(changes)} 个文件"
    plus = sum(c.insertions for c in changes)
    minus = sum(c.deletions for c in changes)
    return [("class:desc", name if name.isprintable() else repr(name)), *_counts(plus, minus)]


class _ListPicker:
    """上下选择操作，左右查看长文件清单。菜单只返回选择，实际回退由命令处理。"""

    def __init__(self, question, options, *, header=None, files=None):
        # 每个选项保存 (返回值, 标题, 可选的改动摘要)。
        self.options = options
        self.files = files or []
        self.cursor = self.file_cursor = 0
        windows = [Window(FormattedTextControl(question), style="class:question", height=1)]
        if header:
            windows.append(Window(FormattedTextControl(header), wrap_lines=True, dont_extend_height=True))
        footer = "  ↑↓ 选择 · Enter 确认 · Esc 取消"
        if self.files:
            windows.append(Window(
                FormattedTextControl(self._render_files), wrap_lines=True,
                height=Dimension(min=1, max=8), dont_extend_height=True,
            ))
            if len(self.files) > 1:
                footer += " · ←→ 查看文件"
        options_control = FormattedTextControl(self._render_options, focusable=True, show_cursor=False)
        windows.extend([
            Window(
                options_control, wrap_lines=True, dont_extend_height=True,
                scroll_offsets=ScrollOffsets(bottom=1),
            ),
            Window(FormattedTextControl(footer), style="class:desc", height=1),
        ])
        self.app = Application(
            layout=Layout(HSplit(windows)), key_bindings=self._bindings(),
            style=_STYLE, full_screen=False, erase_when_done=True,
        )

    def _render_options(self):
        lines = FormattedText()
        for index, (_, label, detail) in enumerate(self.options):
            if index:
                lines.append(("", "\n"))
            selected = index == self.cursor
            if selected:
                # 让 Window 自动滚动到当前选项，光标本身隐藏。
                lines.append(("[SetCursorPosition]", ""))
            style = "class:current" if selected else ""
            lines.append((style, f" {'❯' if selected else ' '}  {index + 1}. {label}"))
            if detail:
                lines.append(("", "\n       "))
                lines.extend(detail)
        return lines

    def _render_files(self):
        lines = FormattedText()
        for index, change in enumerate(self.files):
            if index:
                lines.append(("", "\n"))
            if index == self.file_cursor:
                lines.append(("[SetCursorPosition]", ""))
            if len(self.files) > 1:
                style = "class:current" if index == self.file_cursor else "class:desc"
                lines.append((style, f" {index + 1}. "))
            if change.conflict:
                lines.append(("class:warning", "冲突 "))
            action = "删除" if change.action == "delete" else "恢复"
            path = str(change.path)
            lines.append(("", f"{action} {path if path.isprintable() else repr(path)}"))
            lines.extend(_counts(change.insertions, change.deletions))
        return lines

    def _bindings(self):
        kb = KeyBindings()

        @kb.add("up")
        @kb.add("down")
        @kb.add("j")
        @kb.add("k")
        def _(event):
            delta = -1 if event.key_sequence[0].key in ("up", "k") else 1
            self.cursor = (self.cursor + delta) % len(self.options)

        @kb.add("left")
        @kb.add("right")
        def _(event):
            if self.files:
                delta = -1 if event.key_sequence[0].key == "left" else 1
                self.file_cursor = (self.file_cursor + delta) % len(self.files)

        @kb.add("enter")
        def _(event):
            event.app.exit(result=self.options[self.cursor][0])

        @kb.add("escape")
        @kb.add("c-c")
        @kb.add("c-d")
        def _(event):
            event.app.exit()

        return kb

    async def run(self):
        async with in_terminal():
            clear_typeahead(self.app.input)
            try:
                return await self.app.run_async()
            except (KeyboardInterrupt, EOFError):
                return None
            finally:
                # 在第一层连按两次回车时，不能把第二次当成回退确认。
                clear_typeahead(self.app.input)


def _checkpoint_label(cp: Checkpoint) -> str:
    """两层菜单显示同一存档标记，短编号区分同一分钟内的多次压缩。"""
    prompt = _one_line(cp.prompt)
    archive = getattr(cp, "archive_name", None)
    if not archive:
        return prompt
    stem = Path(archive).stem
    try:
        _, day, clock, suffix = stem.rsplit("-", 3)
        saved = datetime.strptime(day + clock, "%Y%m%d%H%M%S")
        label = f"{saved:%m-%d %H:%M} · {suffix[:4]}"
    except ValueError:
        label = stem[-12:]
    return f"[压缩前 · {_one_line(label)}] {prompt}"


def _checkpoint_options(file_history: FileHistory) -> list:
    options = []
    for cp in reversed(file_history.checkpoints):
        try:
            detail = _summary(file_history.turn_stats(cp))
        except (OSError, ValueError):
            detail = [("class:warning", "无法读取文件或备份")]
        options.append((cp, _checkpoint_label(cp), detail))
    return options


async def pick_checkpoint(file_history: FileHistory) -> Checkpoint | None:
    # 逐轮比较可能需要读取许多备份，放到线程里，保持终端可响应。
    options = await asyncio.to_thread(_checkpoint_options, file_history)
    if not options:
        return None
    return await _ListPicker("回退到哪条消息之前？", options).run()


async def pick_channel(
    cp: Checkpoint,
    plan: list[FileChange] | None,
    *,
    conversation_available: bool = True,
) -> str | None:
    """plan 为 None 表示无法确定代码改动，空列表表示确定没有改动。"""
    label = _checkpoint_label(cp)
    header = FormattedText([("class:desc", f"{label}（{_age_text(cp.timestamp)}）\n")])
    if plan is not None:
        header.extend([("", "累计回退  "), *_summary(plan), ("", "\n")])
    if getattr(cp, "tasks", None) is None:
        header.append(("class:desc", "旧检查点的任务、长期记忆和未跟踪文件保持不变。"))
    else:
        header.append(("class:desc", "回退对话会同时恢复待办和计划审批。长期记忆和未跟踪文件保持不变。"))
    if not conversation_available:
        header.append(("class:warning", "\n会话存档不可用，无法回退对话。"))
    code_available = plan is not None and not any(change.conflict for change in plan)
    if plan is None:
        header.append(("class:warning", "\n无法读取文件或备份，无法回退代码。"))
    elif not code_available:
        header.append(("class:warning", "\n检测到外部修改，为避免覆盖，无法回退代码。"))

    choices = []
    if conversation_available and code_available:
        choices.append(("both", "对话和代码都回退", None))
    if conversation_available:
        choices.append(("conversation", "只回退对话", None))
    if code_available:
        choices.append(("code", "只回退代码", None))
    choices.append((None, "取消", None))
    return await _ListPicker("将回退到以下消息之前", choices, header=header, files=plan).run()
