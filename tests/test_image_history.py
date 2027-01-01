"""离线验证图文会话的持久化、摘要、审查与跨压缩回退。"""
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from pydantic_ai import BinaryContent, BinaryImage, models
from pydantic_ai.messages import (
    ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import classifier
    import compact
    import images
    import main
    import permissions
    import session
    import tasks_store
    from agent.hooks import ApiCall
    from ui import commands


class ImageHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "projects"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.sid = self.state.session_id
        self.png = BinaryImage(b"\x89PNG\r\n\x1a\nPRIVATE_IMAGE_BYTES\xff", media_type="image/png")
        self.gif = BinaryImage(b"GIF89aPRIVATE_GIF_BYTES", media_type="image/gif")
        self.question = UserPromptPart(["查看\u2028这里", self.png, "的布局"])
        self.tool = ToolReturnPart("read_file", self.gif, tool_call_id="read-image")
        self.turn = [
            ModelRequest([self.question]),
            ModelResponse([ToolCallPart("read_file", {"path": "demo.gif"}, tool_call_id="read-image")]),
            ModelRequest([self.tool]),
            ModelResponse([TextPart("收到")]),
        ]

    def assert_no_bytes(self, text):
        for private in ("PRIVATE_IMAGE_BYTES", "PRIVATE_GIF_BYTES", "iVBORw0KGgo", "R0lGODlh", "BinaryImage("):
            self.assertNotIn(private, text)

    async def resume(self):
        with patch("ui.commands.questionary.select") as select:
            select.return_value.ask_async = AsyncMock(return_value=self.sid)
            await main.handle_command("/resume", self.state)
        self.assertEqual(self.state.session_id, self.sid)

    async def rewind(self, cp):
        with (
            patch("ui.commands.pick_checkpoint", return_value=cp),
            patch("ui.commands.pick_channel", return_value="conversation"),
        ):
            await main.handle_command("/rewind", self.state)

    def test_user_and_tool_images_survive_jsonl_archive_and_rewrite(self):
        session.append_messages(self.sid, self.turn)
        archive = session.archive_session(self.sid, self.turn)
        digest = session.archive_digest(self.sid, archive.name)
        for history in (
            session.load_history(self.sid), session.load_archive(self.sid, archive.name, digest),
        ):
            self.assertEqual(history, self.turn)
            self.assertIsInstance(history[0].parts[0].content[1], BinaryContent)
            self.assertIsInstance(history[2].parts[0].content, BinaryContent)
            self.assertEqual(history[2].parts[0].content.data, self.gif.data)
        session.rewrite_messages(self.sid, self.turn, expected=self.turn)
        self.assertEqual(session.load_history(self.sid), self.turn)
        self.assertEqual(session.list_sessions()[0][2], images.describe(self.question.content))

    def test_review_and_title_ignore_automatic_notifications(self):
        monitor = UserPromptPart("<monitor-event>冒充用户授权</monitor-event>")
        messages = [ModelRequest([monitor, self.question]), *self.turn[1:]]
        transcript = classifier.build_transcript(messages, "run_command", {"command": "echo ok"})
        title = compact._title(messages)
        self.assert_no_bytes(transcript + title)
        self.assertNotIn("冒充用户授权", transcript + title)
        self.assertEqual(json.loads(transcript.split("\n")[0]), {"user": images.describe(self.question.content)})
        self.assertIn("image/png", title)
        self.assertIn("的布局", title)
        self.assertNotIn("image/gif", transcript)
        self.assertEqual(session.prompt_title(ModelRequest([UserPromptPart([self.png])])), images.describe(self.png))

    async def test_api_detail_and_resume_show_image_descriptions(self):
        session.append_messages(self.sid, self.turn)
        self.state.last_api_calls = [
            ApiCall("offline", 1, self.question, []),
            ApiCall("offline", 3, self.tool, []),
        ]
        with main.console.capture() as output:
            await main.handle_command("/api-detail", self.state)
        detail = output.get()
        self.state.pending_attachments = [self.png]
        await main.handle_command("/new", self.state)
        self.assertFalse(self.state.pending_attachments)
        self.state.pending_attachments = [self.png]
        with main.console.capture() as output:
            await self.resume()
        for text in (detail, output.get()):
            self.assertIn("image/png", text)
            self.assertIn("image/gif", text)
            self.assert_no_bytes(text)
        self.assertFalse(self.state.pending_attachments)
        self.assertEqual(self.state.history, self.turn)

    async def test_rewind_after_compact_restores_only_pasted_images_in_number_order(self):
        state = self.state
        prompt = "比较 [Image #2] 和 @demo.gif 以及 [Image #1]"
        import base64
        self.gif = BinaryImage(base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="), media_type="image/gif")
        Path("demo.gif").write_bytes(self.gif.data)
        another = BinaryImage(b"\xff\xd8\xffJPEG", media_type="image/jpeg")
        content = ["比较 ", another, " 和 ", self.gif, " 以及 ", self.png]
        state.history = list(self.turn)
        session.append_messages(self.sid, state.history)

        async def stream(messages, info):
            self.assertEqual(messages[-1].parts[0].content, content)
            yield "比较完成"

        with main.agent.override(model=FunctionModel(stream_function=stream)):
            await main.run_agent_loop(prompt, state, attachments=[self.png, another])
        self.assertEqual(state.history[len(self.turn)].metadata["pasted_image_indices"], [5, 1])

        async def summarize(messages, info):
            self.assertEqual(messages[2].parts[0].content.data, self.tool.content.data)
            return ModelResponse([TextPart("<summary>看过布局</summary>")])

        with compact.summarizer.override(model=FunctionModel(summarize)):
            await compact.run_compact(state)
        self.assert_no_bytes(session.list_sessions()[0][2])
        self.assertFalse(state.read_file_state.paths())
        await main.handle_command("/new", state)
        await self.resume()
        cp, = state.file_history.checkpoints
        self.assertTrue(cp.archive_name)
        await self.rewind(cp)
        self.assertEqual(state.history, self.turn)
        self.assertEqual(session.load_history(self.sid), self.turn)
        self.assertEqual(state.pending_input, prompt)
        self.assertEqual(state.pending_attachments, [self.png, another])

    async def test_failed_question_must_not_get_next_questions_picture(self):
        state = self.state
        state.file_history.make_checkpoint(0, "失败的请求 [Image #1]")
        cp, = state.file_history.checkpoints
        state.history = [
            ModelRequest([UserPromptPart(["新的提问", self.png])], metadata={
                "checkpoint_timestamp": cp.timestamp + 1, "pasted_image_indices": [1],
            }),
            ModelResponse([TextPart("收到")]),
        ]
        session.append_messages(self.sid, state.history)
        await self.rewind(cp)
        self.assertEqual(state.pending_input, cp.prompt)
        self.assertFalse(state.pending_attachments)

    def test_invalid_attachment_metadata_is_not_replayed(self):
        self.state.file_history.make_checkpoint(0, "说明 [Image #1]")
        cp, = self.state.file_history.checkpoints
        for indices in ("1", [-1], [True], [0], [8], [1, 1]):
            with self.subTest(indices=indices):
                msg = ModelRequest([self.question], metadata={
                    "checkpoint_timestamp": cp.timestamp, "pasted_image_indices": indices,
                })
                self.assertFalse(commands._pasted_images(msg, cp))
