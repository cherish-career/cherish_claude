import asyncio
import platform
import re
import time
from functools import partial
from pathlib import Path

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer, Completion, ThreadedCompleter
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import HTML, FormattedText
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.containers import ConditionalContainer, Float, FloatContainer, HSplit, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.layout import Layout
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.patch_stdout import patch_stdout
from rich.markup import escape

import images
import permissions
from mentions import format_mention_path, list_candidate_files
from .render import console, print_step

# 常驻输入区：输入框整个会话期间挂在屏幕底部不消失，Agent 输出通过 patch_stdout 打印在它上方，请求期间按 ESC / Ctrl+C 能立刻打断。

# working 指示器的转圈动画帧
_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

# 只处理光标前还没结束的 @路径。邮箱中间的 @ 和已经闭合的双引号都不会触发。
_AT_TOKEN = re.compile(r'(?<!\S)@("[^"\r\n]*|[\w./~\\:-]*)\Z')
_MENU_ROWS = 8
_TASK_STYLES = {
    "pending": ("☐", "fg:ansibrightblack"),
    "in_progress": ("▶", "fg:ansiyellow bold"),
    "completed": ("✔", "fg:ansigreen strike"),
}


class AtFileCompleter(Completer):
    """按路径子串补全，连续输入时在当前目录复用一秒内的候选列表。"""

    def __init__(self):
        self._directory = None
        self._expires = 0.0
        self._files = []

    def get_completions(self, document, complete_event):
        match = _AT_TOKEN.search(document.text_before_cursor)
        if not match:
            return
        directory = Path.cwd()
        if directory != self._directory or time.monotonic() >= self._expires:
            self._files = list_candidate_files()
            self._directory = directory
            self._expires = time.monotonic() + 1
        token = match.group(1)
        query = token.removeprefix('"').replace("\\", "/").removeprefix("./").casefold()
        for path in self._files:
            if query in path.replace("\\", "/").casefold():
                # 只替换 @ 后已经输入的字符，保留 @ 和前面的提问。
                yield Completion(format_mention_path(path), start_position=-len(token), display=path)


class Repl:
    # 常驻输入区，由 main 注入 on_submit 回调来处理每一行输入

    def __init__(self, state):
        self.state = state
        # on_submit 由 main 注入，处理一行输入（命令或交给 Agent）
        self._on_submit = None
        self._on_system = None
        # 当前处理输入的后台任务，ESC / Ctrl+C 据此打断；None 表示空闲
        self._task = None
        # /btw 在主任务旁边独立运行。换会话时，旧提问随原问答列表一起失效。
        self._side_task = None
        self._side_exchanges = None
        # 是否正在请求模型，决定上方 working... 指示器的显隐
        self.working = False
        self._work_start = 0.0
        self._frame = 0
        self._partial = ""
        # 占位符对应正在读取的任务，或 /rewind 还原的图片。系统通知不消费这份草稿。
        self._pending_images = {}
        self._buffer = Buffer(
            multiline=False,
            history=InMemoryHistory(),
            on_text_changed=self._discard_empty_draft,
            completer=ThreadedCompleter(AtFileCompleter()),
            complete_while_typing=Condition(
                lambda: _AT_TOKEN.search(self._buffer.document.text_before_cursor) is not None
            ),
        )
        self.app = self._build_app()

    def _prompt_prefix(self, line_number, wrap_count):
        return HTML("<ansicyan>❯ </ansicyan>")

    def _running_jobs(self, *, background: bool):
        registry = getattr(self.state, "job_registry", None)
        return registry.running(background=background) if registry is not None else []

    def _working_line(self):
        # 输入框上方那行：转圈帧 + 已耗时 + 打断提示，只在请求期间显示
        frame = _SPINNER[self._frame % len(_SPINNER)]
        elapsed = int(time.monotonic() - self._work_start)
        hint = " · Ctrl+B 转后台" if self._running_jobs(background=False) else ""
        return HTML(
            f"<ansigreen>{frame}</ansigreen> <b>Working…</b>"
            f"<ansibrightblack>（已耗时 {elapsed}s · 按 esc 打断{hint}）</ansibrightblack>"
        )

    def _mode_line(self):
        # 输入框下方那行：当前权限模式 + 切换提示
        mode = permissions.state.mode
        allowed = permissions.state.session_allowed
        if mode == permissions.BYPASS:
            hint = "全部工具免审批"
        elif mode == permissions.AUTO:
            hint = "自动写入 · 待审批命令由模型审查"
        elif mode == permissions.PLAN:
            hint = "仅可写本会话计划 · 非只读命令逐次审批"
        else:
            if mode == permissions.ACCEPT_EDITS or permissions.EDIT_TOOLS <= allowed:
                hint = "自动写入和编辑"
            elif "edit_file" in allowed:
                hint = "局部编辑已放行 · 整体写入需授权"
            elif "write_file" in allowed:
                hint = "整体写入已放行 · 局部编辑需授权"
            else:
                hint = "普通文件写入需授权 · 记忆免审批"
            hint += " · 普通命令已放行" if "run_command" in allowed else " · 普通命令需授权"
        color = "ansired" if mode == permissions.BYPASS else "ansimagenta"
        running = self._running_jobs(background=True)
        jobs = "<ansicyan> · /btw 回答中</ansicyan>" if self._side_task is not None else ""
        for kind in ("shell", "agent", "monitor"):
            count = sum(getattr(job, "kind", "shell") == kind for job in running)
            if count:
                jobs += f"<ansicyan> · {count} {kind}</ansicyan>"
        paste_hint = "Alt+V" if platform.system() == "Windows" else "Ctrl+V"
        return HTML(
            f"  <{color}><b>▶▶ {mode}</b></{color}>{jobs}<{color}><b> · {hint}</b></{color}>"
            f"<ansibrightblack>（Shift+Tab 切换 · {paste_hint} 贴图）</ansibrightblack>"
        )

    def show_partial(self, text: str):
        """末尾尚未换行的正文随界面一起重绘，避免被 Working 行覆盖。"""
        self._partial = text
        self.app.invalidate()

    def _divider(self):
        # 一条横向分割线
        return Window(height=1, char="─", style="fg:ansibrightblack")

    def _free_rows(self):
        # 两条分隔线、输入框、权限栏各占一行，工作提示和流式输出出现时也要留出空间。
        rows = self.app.output.get_size().rows
        return max(0, rows - 4 - int(self.working) - int(bool(self._partial)))

    def _menu_height(self):
        # 常驻区平时只有几行。菜单打开时，给浮层留出空间，避免盖住权限提示。
        state = self._buffer.complete_state
        rows = min(_MENU_ROWS, len(state.completions), self._free_rows()) if state else 0
        return Dimension(min=0, preferred=rows, max=rows)

    def _task_lines(self):
        """每帧读取当前会话的任务缓存。切换会话后直接显示新列表。"""
        store = getattr(self.state, "tasks_store", None)
        tasks = store.list() if store else []
        if not tasks:
            return FormattedText()

        available = self._free_rows()
        limit = min(8, (available + 1) // 2, available - self._menu_height().preferred)
        if limit <= 0:
            return FormattedText()
        # 任务过多时优先保留进行中和待办项，完整列表仍可用 task_list 查看。
        hidden = 0
        if len(tasks) > limit:
            priority = {"in_progress": 0, "pending": 1, "completed": 2}
            count = max(1, limit - 1)
            hidden = len(tasks) - count
            tasks = sorted(tasks, key=lambda t: priority[t.status])[:count]

        lines = FormattedText()
        for task in tasks:
            mark, style = _TASK_STYLES[task.status]
            title = task.active_form if task.status == "in_progress" and task.active_form else task.subject
            # 直接传纯文本片段，保留 <、& 等字面字符，换行和终端控制字符不能挤占其他行。
            title = "".join(c if c.isprintable() else " " for c in title)
            if lines:
                lines.append(("", "\n"))
            lines.append((style, f"  {mark} #{task.id} {title}"))
        if hidden:
            prefix = "\n  " if limit > 1 else " · "
            lines.append(("fg:ansibrightblack", f"{prefix}另有 {hidden} 项任务"))
        return lines

    def _build_app(self):
        # 一帧只取一次任务列表，避免计算窗口高度、判断显隐时反复排序。
        panel = FormattedTextControl()

        def refresh_tasks(app):
            panel.text = self._task_lines()

        # 从上到下：未完成的正文行、working 指示器、任务面板、输入框、模式行
        body = HSplit(
            [
                ConditionalContainer(
                    Window(
                        FormattedTextControl(lambda: self._partial),
                        wrap_lines=True, dont_extend_height=True,
                    ),
                    filter=Condition(lambda: bool(self._partial)),
                ),
                ConditionalContainer(
                    Window(FormattedTextControl(self._working_line), height=1),
                    filter=Condition(lambda: self.working),
                ),
                ConditionalContainer(
                    Window(panel, height=Dimension(min=0), dont_extend_height=True),
                    filter=Condition(lambda: bool(panel.text)),
                ),
                self._divider(),
                # 输入行只占内容高度，多行自动换行撑开
                Window(
                    BufferControl(buffer=self._buffer),
                    get_line_prefix=self._prompt_prefix,
                    height=Dimension(min=1),
                    wrap_lines=True,
                    dont_extend_height=True,
                ),
                Window(height=self._menu_height),
                self._divider(),
                Window(FormattedTextControl(self._mode_line), height=1),
            ]
        )
        menu = CompletionsMenu(max_height=_MENU_ROWS, scroll_offset=1)
        popup = Float(xcursor=True, ycursor=True, content=menu, height=lambda: self._menu_height().preferred)
        layout = Layout(FloatContainer(content=body, floats=[popup]))
        return Application(layout=layout, key_bindings=self._build_key_bindings(), before_render=refresh_tasks)

    def _build_key_bindings(self):
        kb = KeyBindings()

        @kb.add("enter")
        def _(event):
            self._on_enter()

        @kb.add("c-c")
        def _(event):
            # 请求中打断当前 Agent loop；空闲时退出程序
            if self._task is not None:
                self._task.cancel()
            else:
                event.app.exit()

        @kb.add("escape")
        def _(event):
            # 请求中打断。空闲时先关补全菜单，再按一次才清空输入行。
            if self._task is not None:
                self._task.cancel()
            elif self._buffer.complete_state:
                self._buffer.cancel_completion()
            else:
                self._clear_input()

        @kb.add("c-d")
        def _(event):
            # 空闲且输入为空时退出
            if self._task is None and not self._buffer.text:
                event.app.exit()

        @kb.add("s-tab")
        def _(event):
            # 循环切换权限模式
            was_plan = permissions.state.mode == permissions.PLAN
            permissions.cycle_mode()
            if was_plan and self.state is not None:
                self.state.leave_plan_manually()

        # 只有存在前台命令时才接管 Ctrl+B，平时保留它向左移动光标的行为。
        @kb.add("c-b", filter=Condition(lambda: bool(self._running_jobs(background=False))))
        def _(event):
            self.state.job_registry.move_to_background()

        # Windows 终端的 Alt+V 产生 Escape、v 两个键，保留 Ctrl+V 粘贴文字。
        paste_keys = ("escape", "v") if platform.system() == "Windows" else ("c-v",)

        @kb.add(*paste_keys)
        def _(event):
            # 先固定光标位置。即便剪贴板较慢，后续输入也不会跑到图片前面。
            number = len(self._pending_images) + 1
            while f"[Image #{number}]" in self._buffer.text:
                number += 1
            marker = f"[Image #{number}]"
            self._pending_images[marker] = self.app.create_background_task(self._read_image())
            self._buffer.insert_text(marker)

        @kb.add("backspace", filter=Condition(lambda: self._image_at_cursor(-1) is not None))
        @kb.add("delete", filter=Condition(lambda: self._image_at_cursor(0) is not None))
        def _(event):
            offset = -1 if event.key_sequence[-1].key == Keys.Backspace else 0
            self._remove_image(self._image_at_cursor(offset))

        return kb

    def _image_at_cursor(self, offset):
        if not self._pending_images:
            return None
        pos = self._buffer.cursor_position + offset
        for match in images.IMAGE_PLACEHOLDER.finditer(self._buffer.text):
            if match.start() <= pos < match.end() and match.group() in self._pending_images:
                return match
        return None

    def _discard_empty_draft(self, buffer):
        # Ctrl+U 剪空输入行后，手动输入同编号文字也不能重新带上之前的图。
        if not buffer.text:
            self._pending_images.clear()

    async def _read_image(self):
        image = await asyncio.to_thread(images.read_clipboard_image)
        if image is None:
            console.print("未能从剪贴板读取图片。", style="yellow")
            # 这次读取结束前草稿可能已提交、清空或重新编号，只移除属于本次的标记。
            for match in images.IMAGE_PLACEHOLDER.finditer(self._buffer.text):
                if self._pending_images.get(match.group()) is asyncio.current_task():
                    self._remove_image(match)
                    self.app.invalidate()
                    break
        return image

    def _remove_image(self, match):
        # 读取失败时，光标可能已越过占位符。只减去光标之前被移除的长度。
        cursor = self._buffer.cursor_position
        cursor -= max(0, min(cursor, match.end()) - match.start())
        text = self._buffer.text[:match.start()] + self._buffer.text[match.end():]
        text, self._pending_images = self._number_images(text, self._pending_images)
        self._buffer.document = Document(text, cursor_position=min(cursor, len(text)))

    @staticmethod
    def _number_images(text, pending):
        """按可见顺序重新绑定，删掉或被剪切的占位符不携带附件。"""
        kept = {}
        numbers = {}
        for match in images.IMAGE_PLACEHOLDER.finditer(text):
            marker = match.group()
            if pending.get(marker) is not None and marker not in numbers:
                numbers[marker] = f"[Image #{len(kept) + 1}]"
                kept[numbers[marker]] = pending[marker]

        def replace(match):
            marker = match.group()
            if marker in numbers:
                return numbers[marker]
            if marker in pending:
                return ""
            # 用户手打的文字或恢复历史中的旧编号，不能指向刚重排的图片。
            if marker in kept:
                return f"[未附图 #{match[1]}]"
            return marker

        return images.IMAGE_PLACEHOLDER.sub(replace, text), kept

    def _clear_input(self):
        self._pending_images = {}
        self._buffer.reset()

    async def _submit_images(self, text, *, pending):
        # 回车可能比读取图片更早。等这轮附件就绪，不占用下一轮草稿。
        for marker, item in pending.items():
            if isinstance(item, asyncio.Task):
                pending[marker] = await item
        text, pending = self._number_images(text, pending)
        text = text.strip()
        if not text:
            return
        # 上下键只翻文字。旧标记不能绑定到新草稿里同编号的图片。
        history = images.IMAGE_PLACEHOLDER.sub(
            lambda m: "[已发送图片]" if m.group() in pending else f"[未附图 #{m[1]}]", text
        )
        self._buffer.history.append_string(history)
        if not self._buffer.text:
            # 上次重绘时历史可能还没包含本轮。按 ↑ 前刷新，不覆盖读取期间的新草稿。
            self._buffer.reset()
            self._buffer.load_history_if_not_yet_loaded()
        self._echo_input(text)
        if pending:
            await self._on_submit(text, attachments=list(pending.values()))
        else:
            await self._on_submit(text)

    def _on_enter(self):
        # ↑↓ 高亮后第一次回车只采纳文件名，下一次回车才提交。
        state = self._buffer.complete_state
        if state and state.current_completion:
            self._buffer.apply_completion(state.current_completion)
            if not self._buffer.document.text_after_cursor:
                self._buffer.insert_text(" ")
            return
        text = self._buffer.text.strip()
        # 先检查命令名，再判断主任务是否空闲。/subtask 等其他命令仍需等到本轮结束。
        if text and text.split(maxsplit=1)[0] == "/btw":
            self._submit_side_question(text)
            return
        if self._task is not None:
            return
        if not text:
            self._clear_input()
            return
        if self._pending_images:
            text, pending = self._number_images(text, self._pending_images)
            if pending:
                self._clear_input()
                self._start_turn(text, partial(self._submit_images, pending=pending))
                return
        self._buffer.history.append_string(images.IMAGE_PLACEHOLDER.sub(r"[未附图 #\1]", text))
        self._clear_input()
        # 把这行回显到上方滚动区，留下记录（输入框常驻，不回显的话提交后这行就没了）
        self._echo_input(text)
        self._start_turn(text, self._on_submit)

    def _submit_side_question(self, text):
        if self._side_task is not None:
            console.print("上一个 /btw 还没回答完，请稍后再提交。", style="yellow")
            return
        if self._pending_images:
            # 只移除这份草稿里真正粘贴的图。临时提问不等待剪贴板，也不把图交给下一轮。
            plain_text = images.IMAGE_PLACEHOLDER.sub(
                lambda m: "" if m.group() in self._pending_images else m.group(), text,
            ).strip()
            if plain_text != text:
                text = plain_text
                console.print("/btw 只支持文字，已忽略粘贴的图片。", style="yellow")
            for item in self._pending_images.values():
                if isinstance(item, asyncio.Task):
                    item.cancel()
        self._buffer.history.append_string(images.IMAGE_PLACEHOLDER.sub(r"[未附图 #\1]", text))
        self._clear_input()
        self._echo_input(text)
        self._side_exchanges = getattr(self.state, "btw_exchanges", None)
        self._side_task = self.app.create_background_task(self._process_side(text))
        self._side_task.add_done_callback(self._side_finished)

    def _same_side_session(self):
        return self._side_exchanges is getattr(self.state, "btw_exchanges", None)

    async def _process_side(self, text):
        if not self._same_side_session():
            return
        try:
            await self._on_submit(text)
        except Exception as exc:
            # 模型服务的原始异常可能包含凭据或请求正文。
            if self._same_side_session():
                console.print(f"✗ /btw 提问失败（{type(exc).__name__}）", style="bold red", markup=False)

    def _side_finished(self, task):
        # 协程尚未启动就被取消时也要清理，不能调用会重置主任务流式输出的 _finished。
        self._side_task = None
        self._side_exchanges = None
        self.app.invalidate()

    @property
    def is_idle(self) -> bool:
        """仅在输入框运行且没有其他轮次时接收系统通知。"""
        return (
            self.app.is_running and not self.app.is_done
            and self._on_system is not None and self._task is None
        )

    def submit_system(self, text: str, *, jobs=()) -> bool:
        """自动通知与键盘输入互斥，但不改用户的草稿和输入历史。"""
        if not self.is_idle:
            return False
        preview = text if len(text) <= 250 else text[:250] + "…"
        print_step("[dim]◇ system[/]", f"[dim]{escape(preview)}[/]")
        # 保留生成这段文字时的任务快照。等回调真正开始时，可能已有别的命令结束。
        handler = partial(self._on_system, jobs=jobs) if jobs else self._on_system
        self._start_turn(text, handler)
        return True

    def submit_approval(self, request):
        """由空闲监听调用。沿用输入框的互斥机制，保留用户正在输入的草稿。"""
        async def review(req):
            if req.future.done() or req.job.status != "running":
                return
            menu = asyncio.create_task(permissions.prompt_approval(
                req.tool_name, req.args, requester=f"子 Agent {req.job.description!r}（{req.job.id}）请求操作。"
            ))
            try:
                # 子 Agent 超时或被终止时，等待审批的 future 会被取消。
                # 即使没人再按键，也要关闭旧菜单，把输入框还给用户。
                await asyncio.wait((menu, req.future), return_when=asyncio.FIRST_COMPLETED)
                if not req.future.done() and req.job.status == "running":
                    req.future.set_result(menu.result())
            finally:
                if not menu.done():
                    menu.cancel()
                await asyncio.gather(menu, return_exceptions=True)

        def deny_if_interrupted(_):
            # 菜单异常或协程尚未启动就被取消，不能让子 Agent 永远等待。
            if not request.future.done():
                request.future.set_result("deny")

        if not self.is_idle:
            deny_if_interrupted(None)
            return
        self._start_turn(request, review)
        self._task.add_done_callback(deny_if_interrupted)

    def _start_turn(self, text, handler):
        # 两种输入共享同一个可中断任务，按 Esc 或 Ctrl+C 都能恢复到空闲状态。
        self._task = self.app.create_background_task(self._process(text, handler))
        self._task.add_done_callback(self._finished)

    def _echo_input(self, text):
        # 回显刚提交的一行：上下分割线夹住 ❯ 文本，和输入框观感一致
        rule = "─" * console.width
        console.print(f"[bright_black]{rule}[/]")
        console.print(f"[cyan]❯[/] {escape(text)}")
        console.print(f"[bright_black]{rule}[/]")
        console.print()

    async def _process(self, text, handler):
        try:
            await handler(text)
        except asyncio.CancelledError:
            console.print("\n已中断本轮任务\n", style="bold yellow")
        except Exception as e:
            from agent.resilience import explain
            console.print(f"\n✗ {explain(e)}\n", style="bold red", markup=False)

    def _finished(self, task):
        # 即便刚按下回车就取消，协程还没开始，也要恢复输入。
        self._task = None
        if self._side_task is not None and not self._same_side_session():
            self._side_task.cancel()
        self.working = False
        self._partial = ""
        prompt = getattr(self.state, "pending_input", "")
        if prompt:
            # 只回填，不提交。用户可以修改原问题后重新开始这一轮。
            self._buffer.reset(Document(prompt, cursor_position=len(prompt)))
            attachments = getattr(self.state, "pending_attachments", [])
            self._pending_images = {f"[Image #{i}]": item for i, item in enumerate(attachments, 1)}
            if attachments:
                self.state.pending_attachments = []
            self.state.pending_input = ""
        self.app.invalidate()

    def start_working(self):
        # 请求结束或被打断后由 _finished 统一清理。
        self.working = True
        self._work_start = time.monotonic()
        self.app.invalidate()

    def exit(self):
        # 结束常驻输入区（/exit 命令用）
        self.app.exit()

    async def run(self, on_submit, on_system=None):
        # 运行 REPL 直到用户退出；普通输入和后台完成通知各自交给对应的回调。
        self._on_submit = on_submit
        self._on_system = on_system
        # 转圈动画的心跳：请求期间定时重绘
        ticker = asyncio.create_task(self._tick())
        try:
            # patch_stdout 让 Agent 的 rich 输出打印在输入框上方而不是冲掉它
            with patch_stdout(raw=True):
                await self.app.run_async()
        finally:
            ticker.cancel()
            await ticker

    async def _tick(self):
        try:
            while True:
                await asyncio.sleep(0.1)
                if self.working:
                    self._frame += 1
                    self.app.invalidate()
        except asyncio.CancelledError:
            pass
