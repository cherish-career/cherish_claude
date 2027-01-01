"""用模拟终端按键验证主动提问的选择、切换、提交和取消。"""
import asyncio
import os
import unittest
from unittest.mock import patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

with patch.dict(os.environ, API_KEY="offline-test"):
    from agent.tools.ask_user import Question, QuestionOption, _Picker


UP, DOWN, RIGHT, LEFT = "\x1b[A", "\x1b[B", "\x1b[C", "\x1b[D"
ENTER, ESC, CTRL_C = "\r", "\x1b", "\x03"


class AskUserPickerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pipe = self.enterContext(create_pipe_input())
        self.enterContext(create_app_session(input=self.pipe, output=DummyOutput()))
        self.language = Question("用哪种语言？", "语言", [
            QuestionOption("Python"), QuestionOption("Go"),
        ])
        self.style = Question("如何讲解？", "讲解", [
            QuestionOption("简洁"), QuestionOption("详细"),
        ])
        self.formats = Question("导出哪些格式？", "导出", [
            QuestionOption("CSV"), QuestionOption("JSON"),
        ], multi_select=True)

    async def answer(self, questions, *keys):
        picker = _Picker(questions)
        self.pipe.send_text("".join(keys))
        return await asyncio.wait_for(picker.run(), timeout=3)

    async def test_single_choice_can_be_revised_before_submitting(self):
        result = await self.answer(
            [self.language, self.style], ENTER, LEFT, DOWN, ENTER, ENTER, ENTER,
        )
        self.assertEqual(result, {"用哪种语言？": "Go", "如何讲解？": "简洁"})

    async def test_skipping_first_question_requires_going_back_to_answer_it(self):
        # 跳到第二题并确认后应回到第一题，不能把漏答的题作为空答案提交。
        result = await self.answer(
            [self.language, self.style], RIGHT, DOWN, ENTER, ENTER, RIGHT, ENTER,
        )
        self.assertEqual(result, {"用哪种语言？": "Python", "如何讲解？": "详细"})

    async def test_multiple_choices_follow_option_order(self):
        result = await self.answer([self.formats], DOWN, " ", UP, " ", ENTER, ENTER)
        self.assertEqual(result, {"导出哪些格式？": "CSV, JSON"})

    async def test_empty_multiselect_does_not_advance(self):
        # 反选后没有勾选项，此时回车应留在当前题，仍可选择 JSON。
        result = await self.answer([self.formats], " ", " ", ENTER, DOWN, " ", ENTER, ENTER)
        self.assertEqual(result, {"导出哪些格式？": "JSON"})

    async def test_single_custom_text_replaces_previous_choice(self):
        result = await self.answer(
            [self.language], ENTER, LEFT, DOWN, DOWN, ENTER, "自定义 j k", ENTER, ENTER,
        )
        self.assertEqual(result, {"用哪种语言？": "自定义 j k"})

    async def test_multiple_choices_can_include_custom_text(self):
        result = await self.answer(
            [self.formats], " ", DOWN, DOWN, ENTER, "Excel", ENTER, ENTER, ENTER,
        )
        self.assertEqual(result, {"导出哪些格式？": "CSV, Excel"})

    async def test_escape_in_text_input_discards_only_the_draft(self):
        result = await self.answer(
            [self.formats], " ", DOWN, DOWN, ENTER, "草稿", ESC, UP, ENTER, ENTER,
        )
        self.assertEqual(result, {"导出哪些格式？": "CSV"})

    async def test_cancel_discards_partial_answers(self):
        self.assertIsNone(await self.answer([self.language, self.style], ENTER, ESC))
        self.assertIsNone(await self.answer([self.formats], " ", CTRL_C))
