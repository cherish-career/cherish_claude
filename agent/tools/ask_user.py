"""模型提出问题，终端收集用户选择，再把答案作为工具结果交回模型。"""
from dataclasses import dataclass, field

from prompt_toolkit.application import Application, in_terminal
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.input.typeahead import clear_typeahead
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.styles import Style
from pydantic_ai.exceptions import ModelRetry


@dataclass
class QuestionOption:
    """label 是选项名称，description 补充说明选择后的效果。"""

    label: str
    description: str = ""


@dataclass
class Question:
    """question 为完整问句，header 是导航短标题，multi_select 为真时允许多选。"""

    question: str
    header: str
    options: list[QuestionOption]
    multi_select: bool = False


@dataclass
class _QuestionState:
    """每题单独保存光标、已选项和“其他”文本，切换题目时保留答案。"""

    cursor: int = 0
    picks: set[str] = field(default_factory=set)
    custom_text: str = ""

    @property
    def answered(self) -> bool:
        return bool(self.picks or self.custom_text)


_STYLE = Style.from_dict({
    "current": "bg:#5b21b6 #ffffff bold",
    "ready": "#10b981 bold",
    "selected": "#3b82f6 bold",
    "muted": "#9099a8",
    "question": "bold",
})


class _Picker:
    """q_idx 是当前题号，等于题目总数时显示提交页。"""

    def __init__(self, questions: list[Question]):
        self.questions = questions
        self.states = [_QuestionState() for _ in questions]
        self.q_idx = 0
        self.in_text_input = False
        self.text_buffer = Buffer(multiline=False)
        self.app = self._build_app()

    def _on_submit(self) -> bool:
        return self.q_idx == len(self.questions)

    def _answer_for(self, index: int) -> str:
        state = self.states[index]
        # 按原始选项顺序返回，避免集合的遍历顺序影响答案。
        items = [opt.label for opt in self.questions[index].options if opt.label in state.picks]
        if state.custom_text:
            items.append(state.custom_text)
        return ", ".join(items)

    def _render_nav(self):
        parts = [("class:muted", "← ")]
        for i, question in enumerate(self.questions):
            mark = "✔" if self.states[i].answered else "□"
            style = "class:current" if i == self.q_idx else "class:muted"
            parts.extend([(style, f" {mark} {question.header} "), ("", " ")])
        ready = all(s.answered for s in self.states)
        style = "class:ready" if ready else "class:muted"
        parts.append(("class:current" if self._on_submit() else style, " ✔ 提交 "))
        parts.append(("class:muted", " →"))
        return FormattedText(parts)

    def _render_body(self):
        if self._on_submit():
            lines = [("class:question", "请核对答案，按 Enter 提交")]
            for i, q in enumerate(self.questions):
                lines.append(("", f"\n  {q.header}  {self._answer_for(i)}"))
            return FormattedText(lines)

        q, state = self.questions[self.q_idx], self.states[self.q_idx]
        mode = "多选" if q.multi_select else "单选"
        title = q.question if mode in q.question else f"{q.question}（{mode}）"
        lines = [("class:question", title)]
        for i, opt in enumerate(q.options):
            current = i == state.cursor
            picked = opt.label in state.picks
            if q.multi_select:
                mark = "☑" if picked else "☐"
            else:
                mark = "●" if picked else " "
            style = "class:selected" if current else ""
            lines.append((style, f"\n {'❯' if current else ' '} {i + 1}. {mark} {opt.label}"))
            if opt.description:
                lines.append(("class:muted", f"\n        {opt.description}"))
        other = state.cursor == len(q.options)
        suffix = state.custom_text or "输入自定义文本"
        style = "class:selected" if other else "class:muted"
        lines.append((style, f"\n {'❯' if other else ' '} {len(q.options) + 1}. 其他（{suffix}）"))
        return FormattedText(lines)

    def _render_footer(self):
        if self.in_text_input:
            hint = "Enter 确认文本 · Esc 放弃本次输入"
        elif self._on_submit():
            hint = "Enter 提交 · ← 返回修改 · Esc 取消"
        else:
            action = "空格勾选 · Enter 确认本题" if self.questions[self.q_idx].multi_select else "Enter 选择"
            hint = f"↑↓ 选项 · {action} · ←→ 切换题目 · Esc 取消"
        return FormattedText([("class:muted", hint)])

    def _advance(self):
        if self.q_idx + 1 < len(self.questions):
            self.q_idx += 1
            return
        # 左右切题可以暂时跳过问题。最后一题确认后先补齐漏答，全部答完才能提交。
        self.q_idx = next((i for i, s in enumerate(self.states) if not s.answered), len(self.questions))

    def _move(self, delta: int):
        if not self._on_submit():
            state = self.states[self.q_idx]
            state.cursor = (state.cursor + delta) % (len(self.questions[self.q_idx].options) + 1)

    def _enter_text_input(self):
        self.in_text_input = True
        self.text_buffer.text = self.states[self.q_idx].custom_text
        self.text_buffer.cursor_position = len(self.text_buffer.text)
        self.app.layout.focus(self.text_buffer)

    def _leave_text_input(self, *, commit: bool):
        self.in_text_input = False
        self.app.layout.focus(self.body)
        if not commit:
            return
        state = self.states[self.q_idx]
        state.custom_text = self.text_buffer.text.strip()
        if self.questions[self.q_idx].multi_select:
            state.cursor = 0  # 保留勾选项，回车即可确认本题，也可继续勾选。
        elif state.custom_text:
            state.picks.clear()
            self._advance()

    def _on_enter(self):
        if self._on_submit():
            self.app.exit(result=True)
            return
        q, state = self.questions[self.q_idx], self.states[self.q_idx]
        if state.cursor == len(q.options):
            self._enter_text_input()
        elif q.multi_select:
            if state.answered:
                self._advance()
        else:
            state.picks = {q.options[state.cursor].label}
            state.custom_text = ""
            self._advance()

    def _on_space(self):
        if self._on_submit():
            return
        q, state = self.questions[self.q_idx], self.states[self.q_idx]
        if not q.multi_select:
            return
        if state.cursor == len(q.options):
            self._enter_text_input()
        else:
            label = q.options[state.cursor].label
            if label in state.picks:
                state.picks.remove(label)
            else:
                state.picks.add(label)

    def _build_app(self) -> Application:
        kb = KeyBindings()
        editing = Condition(lambda: self.in_text_input)

        @kb.add("up", filter=~editing)
        @kb.add("k", filter=~editing)
        def _(event):
            self._move(-1)

        @kb.add("down", filter=~editing)
        @kb.add("j", filter=~editing)
        def _(event):
            self._move(1)

        @kb.add("left", filter=~editing)
        def _(event):
            self.q_idx = max(0, self.q_idx - 1)

        @kb.add("right", filter=~editing)
        def _(event):
            if not self._on_submit():
                self._advance()

        @kb.add("space", filter=~editing)
        def _(event):
            self._on_space()

        @kb.add("enter")
        def _(event):
            if self.in_text_input:
                self._leave_text_input(commit=True)
            else:
                self._on_enter()

        @kb.add("escape")
        def _(event):
            if self.in_text_input:
                self._leave_text_input(commit=False)
            else:
                self.app.exit(result=False)

        @kb.add("c-c")
        @kb.add("c-d")
        def _(event):
            self.app.exit(result=False)

        self.body = FormattedTextControl(self._render_body, focusable=True)
        layout = Layout(HSplit([
            Window(FormattedTextControl(self._render_nav), wrap_lines=True, dont_extend_height=True),
            Window(self.body, wrap_lines=True, dont_extend_height=True, always_hide_cursor=True),
            ConditionalContainer(
                Window(BufferControl(buffer=self.text_buffer), height=1,
                       get_line_prefix=lambda *_: "  其他 ❯ "),
                filter=editing,
            ),
            Window(FormattedTextControl(self._render_footer), wrap_lines=True, dont_extend_height=True),
        ]), focused_element=self.body)
        return Application(layout=layout, key_bindings=kb, style=_STYLE, erase_when_done=True)

    async def run(self) -> dict[str, str] | None:
        # 额外按下的 Enter 不能传给下一次提问或权限审批。
        clear_typeahead(self.app.input)
        try:
            submitted = await self.app.run_async()
        except (KeyboardInterrupt, EOFError):
            return None
        finally:
            clear_typeahead(self.app.input)
        if not submitted:
            return None
        return {q.question: self._answer_for(i) for i, q in enumerate(self.questions)}


async def ask_user_question(questions: list[Question]) -> str:
    """需要用户决定时，用选择题澄清需求。用户可以自定义答案或取消。

    Args:
        questions: 1-4 道题。每题提供完整问句 question、短标题 header、2-4 个选项 options。
            选项有 label 和可选的 description。默认单选，多选设 multi_select=true。
            界面自动提供“其他”，无需另列。
    """
    if not 1 <= len(questions) <= 4:
        raise ModelRetry("一次提 1-4 个问题")
    if len({q.question.strip() for q in questions}) != len(questions):
        raise ModelRetry("每个问题的问句必须不同")
    for q in questions:
        if not q.question.strip() or not q.header.strip():
            raise ModelRetry("请填写完整问句和短标题")
        if not 2 <= len(q.options) <= 4:
            raise ModelRetry(f'问题 "{q.question}" 选项必须 2-4 个')
        labels = [opt.label.strip() for opt in q.options]
        if not all(labels) or len(set(labels)) != len(labels):
            raise ModelRetry("同一道题的选项名称不能为空或重复")

    # 暂时让出常驻输入框。用户确认或取消后，再由原来的 Agent 循环处理工具结果。
    async with in_terminal():
        answers = await _Picker(questions).run()
    if answers is None:
        return "用户取消了提问，未提供任何回答。请等待用户进一步指示，不要自作主张。"
    formatted = "\n".join(f"{question} → {answer}" for question, answer in answers.items())
    return f"用户回答如下：\n{formatted}\n请基于这些回答继续。"
