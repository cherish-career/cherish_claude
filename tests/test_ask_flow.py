"""用离线模型测试主动提问到答案回传的完整流程，只替代终端里的用户操作。"""
import asyncio
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic_ai import models
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import main
    import permissions
    import session
    from agent.tools.ask_user import Question, QuestionOption, ask_user_question


FORMAT = {
    "question": "报告用什么格式？",
    "header": "格式",
    "options": [{"label": "Markdown", "description": "便于编辑"}, {"label": "HTML"}],
}
SECTIONS = {
    "question": "需要哪些章节？",
    "header": "章节",
    "options": [{"label": "摘要"}, {"label": "明细"}],
    "multi_select": True,
}


def ask(call_id, *questions):
    args = json.dumps({"questions": questions}, ensure_ascii=False)
    return DeltaToolCall("ask_user_question", args, tool_call_id=call_id)


class AskFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "history"))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(redirect_stdout(io.StringIO()))
        pipe = self.enterContext(create_pipe_input())
        self.enterContext(create_app_session(input=pipe, output=DummyOutput()))
        self.picker = self.enterContext(patch("agent.tools.ask_user._Picker.run", autospec=True))
        self.approve = self.enterContext(patch("permissions.prompt_approval", return_value="deny"))
        self.classify = self.enterContext(patch("classifier.classify"))
        self.state = main.SessionState()

    async def run_turn(self, *calls):
        """按顺序提出工具调用，收集模型在下一次请求中真正收到的工具反馈。"""
        replies = []

        async def stream(messages, info):
            part = messages[-1].parts[-1]
            if len(messages) > 1:
                self.assertEqual(part.part_kind, "tool-return")
                replies.append(part)
            if len(replies) < len(calls):
                yield {0: calls[len(replies)]}
            else:
                yield "收到"

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop("先问我报告偏好", self.state)
        self.assertEqual([part.tool_call_id for part in replies], [call.tool_call_id for call in calls])
        return replies

    async def test_answers_reach_model_and_resume_does_not_ask_again(self):
        self.picker.return_value = {FORMAT["question"]: "纯文本", SECTIONS["question"]: "摘要, 明细"}
        reply, = await self.run_turn(ask("preferences", FORMAT, SECTIONS))
        self.picker.assert_awaited_once()
        picker, = self.picker.await_args.args
        first, second = picker.questions
        self.assertFalse(first.multi_select)
        self.assertEqual(first.options[0].description, "便于编辑")
        self.assertTrue(second.multi_select)
        self.assertEqual(reply.tool_name, "ask_user_question")
        self.assertEqual(reply.outcome, "success")
        for text in ("纯文本", "摘要", "明细"):
            self.assertIn(text, reply.content)
        self.approve.assert_not_awaited()
        self.assertEqual(len(self.state.last_api_calls), 2)
        self.assertIn("ask_user_question", self.state.last_api_calls[0].tools)

        sid = self.state.session_id
        saved = session.load_history(sid)
        self.assertEqual(saved, self.state.history)
        self.assertEqual(saved[-2].parts[0], reply)
        await main.handle_command("/new", self.state)
        with patch("ui.commands.questionary.select") as select, main.console.capture() as replay:
            select.return_value.ask_async = AsyncMock(return_value=sid)
            await main.handle_command("/resume", self.state)
        self.assertIn("纯文本", replay.get())
        self.assertEqual(self.state.history, saved)
        self.picker.assert_awaited_once()

    async def test_cancel_in_auto_mode_returns_feedback_without_approval_or_retry(self):
        permissions.state.mode = permissions.AUTO
        self.picker.return_value = None
        reply, = await self.run_turn(ask("cancel", FORMAT))
        self.assertIn("取消", reply.content)
        self.assertNotEqual(reply.outcome, "retried")
        self.picker.assert_awaited_once()
        self.approve.assert_not_awaited()
        self.classify.assert_not_awaited()
        self.assertFalse(permissions.state.session_allowed)

    async def test_bad_options_let_model_correct_the_question_before_prompting(self):
        invalid = FORMAT | {"options": [{"label": "仅一项"}]}
        self.picker.return_value = {FORMAT["question"]: "HTML"}
        retry, result = await self.run_turn(ask("bad", invalid), ask("fixed", FORMAT))
        self.assertEqual(retry.outcome, "retried")
        self.assertEqual(result.outcome, "success")
        self.assertIn("HTML", result.content)
        self.picker.assert_awaited_once()
        self.assertEqual([call.attempts for call in self.state.last_api_calls], [1, 1, 1])

    async def test_answer_does_not_authorize_a_followup_write(self):
        self.picker.return_value = {FORMAT["question"]: "HTML"}
        args = {"path": "report.html", "content": "demo"}
        write = DeltaToolCall("write_file", json.dumps(args), tool_call_id="write")
        answer, denied = await self.run_turn(ask("format", FORMAT), write)
        self.assertIn("HTML", answer.content)
        self.approve.assert_awaited_once_with("write_file", args)
        self.assertTrue(denied.metadata["denied"])
        self.assertFalse(Path("report.html").exists())

    async def test_two_questions_in_one_model_response_take_turns_using_the_terminal(self):
        events = []

        async def answer(picker):
            question, = picker.questions
            events.append(("打开", question.header))
            await asyncio.sleep(0)
            events.append(("关闭", question.header))
            return {question.question: question.options[0].label}

        async def stream(messages, info):
            if len(messages) == 1:
                yield {0: ask("format", FORMAT), 1: ask("sections", SECTIONS)}
            else:
                self.assertEqual([part.tool_call_id for part in messages[-1].parts], ["format", "sections"])
                yield "收到"

        self.picker.side_effect = answer
        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop("询问报告格式和章节", self.state)
        self.assertEqual(events, [("打开", "格式"), ("关闭", "格式"), ("打开", "章节"), ("关闭", "章节")])

    async def test_validate_questions_before_opening_the_picker(self):
        options = [QuestionOption(label) for label in "ABCDE"]
        questions = [Question(f"第{i}题选什么？", f"第{i}题", options[:4]) for i in range(1, 6)]
        invalid = {
            "没有问题": [],
            "五题": questions,
            "问句重复": [questions[0], questions[0]],
            "问句为空": [Question("  ", "格式", options[:2])],
            "标题为空": [Question("选什么？", " ", options[:2])],
            "一个选项": [Question("选什么？", "格式", options[:1])],
            "五个选项": [Question("选什么？", "格式", options)],
            "选项为空": [Question("选什么？", "格式", [options[0], QuestionOption(" ")])],
            "选项重复": [Question("选什么？", "格式", [options[0], QuestionOption(" A ")])],
        }
        for case, items in invalid.items():
            with self.subTest(case=case), self.assertRaises(ModelRetry):
                await ask_user_question(items)
        self.picker.assert_not_awaited()

        self.picker.return_value = {q.question: "D" for q in questions[:4]}
        result = await ask_user_question(questions[:4])
        self.assertIn(questions[3].question, result)
        self.picker.assert_awaited_once()
