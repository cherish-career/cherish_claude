"""走通输入框、@ 文件、模型消息和 JSONL。所有图片、会话和剪贴板均为测试数据。"""
import asyncio
import base64
import io
import os
import runpy
import subprocess
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic_ai import BinaryContent, BinaryImage, models
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import images
    import main
    import mcp_servers
    import permissions
    import session
    import tasks_store
    from agent.core import model
    from memory import background


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")
CLIP = BinaryImage(data=GIF, media_type="image/gif")


class ImageFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "sessions"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(mcp_servers, "USER_CONFIG", root / "mcp.json"))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.requests = []

        async def stream(messages, info):
            self.requests.append(list(messages))
            yield "已收到"

        self.enterContext(main.agent.override(model=FunctionModel(stream_function=stream)))

    async def test_alt_v_and_mentions_reach_first_model_request_in_order(self):
        Path("旧版 页面.gif").write_bytes(GIF)
        Path("app.py").write_text("PORT = 8000", encoding="utf-8")
        pipe = self.enterContext(create_pipe_input())
        self.enterContext(create_app_session(input=pipe, output=DummyOutput()))
        self.enterContext(patch("ui.input_ui.platform.system", return_value="Windows"))
        self.enterContext(patch("ui.input_ui.patch_stdout", return_value=redirect_stdout(io.StringIO())))
        repl = main.Repl(self.state)
        repl.app.timeoutlen = 0.05
        self.enterContext(patch.object(main, "SessionState", return_value=self.state))
        self.enterContext(patch.object(main, "Repl", return_value=repl))
        self.enterContext(patch.object(main.background, "schedule"))
        recall = self.enterContext(patch.object(main.recall, "inject_memories", return_value=[]))
        screenshot = BinaryImage(data=PNG, media_type="image/png")
        paste = self.enterContext(patch.object(images, "read_clipboard_image", return_value=screenshot))

        async with asyncio.timeout(8), asyncio.TaskGroup() as tasks:
            tasks.create_task(main.main())
            while not repl.is_idle:
                await asyncio.sleep(0.01)
            pipe.send_text('比较 @"旧版 页面.gif" 和 \x1bv，再看 @app.py\r')
            while not self.state.history or not repl.is_idle:
                await asyncio.sleep(0.01)
            pipe.send_text("/exit\r")

        paste.assert_called_once()
        original = '比较 @"旧版 页面.gif" 和 [Image #1]，再看 @app.py'
        recall.assert_awaited_once_with(original, self.state)
        cp, = self.state.file_history.checkpoints
        self.assertEqual(cp.prompt, original)
        request, = self.requests
        question, call, result = [part for message in request for part in message.parts]
        content = question.content
        self.assertEqual(content[::2], ["比较 ", " 和 ", "，再看 @app.py"])
        self.assertEqual([item.data for item in content[1::2]], [GIF, PNG])
        self.assertEqual(call.tool_name, "read_file")
        self.assertEqual(call.tool_call_id, result.tool_call_id)
        self.assertEqual(result.content, "1\tPORT = 8000")
        self.assertIsNone(self.state.read_file_state.get("旧版 页面.gif"))
        self.assertIsNotNone(self.state.read_file_state.get("app.py"))
        first = self.state.history[0]
        self.assertEqual(first.metadata["pasted_image_indices"], [3])
        self.assertEqual(first.metadata["checkpoint_timestamp"], cp.timestamp)
        self.assertEqual(session.load_history(self.state.session_id), self.state.history)

        # 走到本机 SDK 的请求转换层为止，不发 HTTP 请求。
        wire, = [msg async for msg in model._map_user_message(first)]
        self.assertEqual(wire["role"], "user")
        self.assertEqual([p["type"] for p in wire["content"]], ["text", "image_url", "text", "image_url", "text"])
        for index in (1, 3):
            self.assertEqual(wire["content"][index]["image_url"]["url"], content[index].data_uri)

    async def test_only_image_resume_and_followup_after_file_removed(self):
        path = Path("图.PNG")
        path.write_bytes(PNG)
        await main.run_agent_loop("@图.PNG", self.state)
        path.unlink()
        request, = self.requests[0]
        image, = request.parts[0].content
        self.assertIsInstance(image, BinaryContent)
        self.assertEqual(image.data, PNG)
        self.assertEqual(self.state.read_file_state.paths(), [])
        sid = self.state.session_id
        await main.handle_command("/new", self.state)
        with patch("ui.commands.questionary.select") as select:
            select.return_value.ask_async = AsyncMock(return_value=sid)
            await main.handle_command("/resume", self.state)
        await main.run_agent_loop("上张图呢", self.state)
        second = self.requests[-1]
        self.assertEqual(second[0].parts[0].content, [image])
        self.assertEqual(second[-1].parts[0].content, "上张图呢")

    async def test_quoted_path_aliases_and_unbound_numbers(self):
        path = Path("测试 abc.PNG").resolve()
        path.write_bytes(PNG)
        prompt = f'文字 [Image #1] @"{path}"、 @"./测试 abc.PNG"'
        with patch.object(images, "load_image", wraps=images.load_image) as load:
            await main.run_agent_loop(prompt, self.state)
        load.assert_called_once()
        content = self.requests[0][0].parts[0].content
        self.assertEqual(content[::2], ["文字 [Image #1] ", "、 "])
        self.assertEqual([part.data for part in content[1::2]], [PNG, PNG])

    async def test_bad_image_does_not_get_sent_or_prevent_other_references(self):
        Path("bad.png").write_text("private plain text", encoding="utf-8")
        Path("good.gif").write_bytes(GIF)
        with main.console.capture() as output:
            await main.run_agent_loop("@bad.png @missing.jpg @good.gif", self.state)
        self.assertIn("未引用 @bad.png", output.get())
        self.assertIn("未引用 @missing.jpg", output.get())
        self.assertNotIn("private plain text", output.get())
        self.assertEqual(self.requests[0][0].parts[0].content, ["@bad.png @missing.jpg ", CLIP])

    async def test_memory_fork_uses_summaries_without_mutating_user_or_tool_images(self):
        async def respond(messages, info):
            if len(messages) == 1:
                yield {0: DeltaToolCall("read_file", '{"path": "test.png"}', tool_call_id="read")}
            else:
                yield "已读取"

        Path("test.png").write_bytes(PNG)
        with main.agent.override(model=FunctionModel(stream_function=respond)):
            await main.run_agent_loop("请比较 [Image #1] 和 test.png", self.state, attachments=[CLIP])
        seen = []

        async def inspect(messages, info):
            seen.extend(messages)
            return ModelResponse([TextPart("无需保存")])

        with background.fork_agent.override(model=FunctionModel(inspect)):
            await background._run_fork("提炼记忆", self.state.history)
        self.assertEqual(seen[0].parts[0].content, f"请比较 {images.describe(CLIP)} 和 test.png")
        tool, = [part for msg in seen for part in msg.parts if isinstance(part, ToolReturnPart)]
        self.assertIn("image/png", tool.content)
        self.assertEqual(tool.tool_call_id, "read")
        self.assertEqual(self.state.history[0].parts[0].content[1].data, GIF)
        self.assertEqual(self.state.history[2].parts[0].content.data, PNG)

    async def test_failed_image_turn_and_monitor_text_do_not_attach_images_again(self):
        Path("test.png").write_bytes(PNG)
        Path("notes.txt").write_text("ok", encoding="utf-8")

        async def fail(messages, info):
            raise ModelHTTPError(401, "offline")
            yield

        with main.agent.override(model=FunctionModel(stream_function=fail)):
            with self.assertRaises(ModelHTTPError):
                await main.run_agent_loop("@test.png [Image #1] @notes.txt", self.state, attachments=[CLIP])
        self.assertFalse(self.state.history)
        self.assertFalse(session.session_file(self.state.session_id).exists())
        self.assertFalse(self.state.read_file_state.paths())
        await main.run_agent_loop("继续", self.state)
        self.assertEqual(self.requests[0][0].parts[0].content, "继续")
        event = "<monitor-event> @test.png [Image #1] </monitor-event>"
        with patch.object(images, "load_image") as load:
            await main.run_agent_loop(event, self.state, is_system=True)
        load.assert_not_called()
        self.assertEqual(self.requests[-1][-1].parts[0].content, event)


class ImageInputTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())) / "文件夹's test" / "clipboard"
        self.enterContext(patch.object(images, "CLIPBOARD_DIR", self.folder))

    def test_all_supported_formats_and_plain_text(self):
        self.folder.mkdir(parents=True)
        from PIL import Image
        from io import BytesIO
        for ext, mime in ((".png", "image/png"), (".GIF", "image/gif"),
                          (".jpeg", "image/jpeg"), (".JpG", "image/jpeg"), (".webp", "image/webp")):
            sample = BytesIO()
            Image.new("RGB", (1, 1)).save(sample, format=mime.split("/")[1])
            data = sample.getvalue()
            path = self.folder / ("picture" + ext)
            path.write_bytes(data)
            self.assertTrue(images.is_image(path))
            self.assertEqual(images.load_image(path).media_type, mime)
        self.assertFalse(images.is_image("image.png.py"))
        self.assertEqual(images.build_user_content("普通提问"), "普通提问")
        self.assertEqual(images.build_user_content("说明", [CLIP]), ["说明", CLIP])
        self.assertEqual(images.build_user_content("[Image #2] [Image #1]", [CLIP]), ["[Image #2] ", CLIP])

    def test_windows_saves_a_unique_png_without_interpolating_the_path(self):
        def save(cmd, **kwargs):
            self.assertIn("Get-Clipboard", cmd[-1])
            self.assertNotIn(str(self.folder), cmd[-1])
            self.assertTrue(kwargs["check"])
            Path(kwargs["env"]["AGENT_CLIPBOARD_PATH"]).write_bytes(PNG)

        with patch("images.platform.system", return_value="Windows"), patch("images.subprocess.run", side_effect=save):
            for _ in range(2):
                self.assertEqual(images.read_clipboard_image().data, PNG)
        self.assertEqual(len(list(self.folder.glob("*.png"))), 2)

    def test_empty_clipboard_timeout_and_missing_program_leave_no_files(self):
        for system, error in (
            ("Windows", subprocess.CalledProcessError(1, "powershell")),
            ("Darwin", subprocess.TimeoutExpired("osascript", 10)),
            ("Linux", FileNotFoundError("xclip")),
            ("Windows", None),
        ):
            with self.subTest(system=system), patch("images.platform.system", return_value=system):
                with patch("images.subprocess.run", side_effect=error):
                    self.assertIsNone(images.read_clipboard_image())
                self.assertEqual(list(self.folder.iterdir()), [])

    def test_optional_model_name_keeps_provider_and_defaults(self):
        for deepseek, default in ((True, "deepseek-flash"), (False, "qwen3.8-flash")):
            for requested in ("", "vision-test"):
                with (
                    patch.dict(os.environ, MODEL=requested, API_KEY="offline" if deepseek else "",
                               DASHSCOPE_API_KEY="offline"),
                    patch("pydantic_ai.providers.deepseek.DeepSeekProvider") as ds,
                    patch("pydantic_ai.providers.alibaba.AlibabaProvider") as ali,
                    patch("pydantic_ai.models.openai.OpenAIChatModel") as create,
                ):
                    config = runpy.run_path(str(Path(main.__file__).parent / "agent" / "model.py"))
                    self.assertEqual(config["MODEL_NAME"], requested or default)
                    self.assertIs(create.call_args.kwargs["provider"], (ds if deepseek else ali).return_value)
                    (ali if deepseek else ds).assert_not_called()
