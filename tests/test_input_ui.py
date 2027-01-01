"""直接给 prompt-toolkit 发送按键，不依赖真实终端或模型。"""
import asyncio
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

import permissions
from ui.input_ui import AtFileCompleter, Repl
from ui.render import print_text_stream


class InputTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pipe = self.enterContext(create_pipe_input())
        self.enterContext(create_app_session(input=self.pipe, output=DummyOutput()))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))

    def test_mention_candidates_and_cache(self):
        completer = AtFileCompleter()

        def matches(before, after=""):
            document = Document(before + after, cursor_position=len(before))
            return list(completer.get_completions(document, None))

        files = ["src/My File.txt", "docs/说明.md"]
        with patch("ui.input_ui.list_candidate_files", return_value=files) as scan:
            for text in ("你好", "a@example.com", "@done ", '@"src/My File.txt"'):
                self.assertEqual(matches(text), [])
            scan.assert_not_called()

            self.assertEqual(len(matches("@")), 2)
            for token in (r"src\MY", '"src/My F', "file"):
                candidate, = matches("查看 @" + token, " 的内容")
                self.assertEqual(candidate.text, '"src/My File.txt"')
                self.assertEqual(candidate.start_position, -len(token))
            self.assertEqual(matches("查看 @说")[0].text, "docs/说明.md")
            scan.assert_called_once_with()

    async def test_mention_escape_and_enter(self):
        self.enterContext(patch("ui.input_ui.patch_stdout", return_value=redirect_stdout(io.StringIO())))
        files = ["my file.txt", "main.py"]
        self.enterContext(patch("ui.input_ui.list_candidate_files", return_value=files))
        repl = Repl(None)
        buffer = repl._buffer
        received = []

        async def submit(text):
            received.append(text)
            repl.exit()

        async def wait_for_menu():
            while not (buffer.complete_state and buffer.complete_state.completions):
                await asyncio.sleep(0.01)

        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(repl.run(submit))
            self.pipe.send_text("read @")
            await wait_for_menu()
            self.pipe.send_text("\x1b[A\x1b")  # ↑ 预览最后一项，Esc 恢复原始输入。
            while buffer.complete_state:
                await asyncio.sleep(0.01)
            self.assertEqual(buffer.text, "read @")

            self.pipe.send_text("m")
            await wait_for_menu()
            self.pipe.send_text("\x1b[B\r")  # ↓ 选中第一项，回车仅补全。
            while buffer.complete_state:
                await asyncio.sleep(0.01)
            self.assertEqual(buffer.text.strip(), 'read @"my file.txt"')
            self.assertEqual(received, [])
            self.pipe.send_text("\r")
        self.assertEqual(received, ['read @"my file.txt"'])

    async def test_picker_needs_fresh_approval(self):
        async def choose(keys):
            self.pipe.send_text(keys)
            return await asyncio.wait_for(permissions.prompt_approval("write_file", {}), 3)

        self.assertEqual(await choose("\r\r"), "once")
        self.assertEqual(await choose("\x03"), "deny")
        self.assertEqual(await choose("j\r"), "always")
        self.assertEqual(await choose("k\r"), "deny")

    async def test_mode_and_interrupt_then_submit_again(self):
        # 使用虚拟终端时，无需启动转发 stdout 的后台线程。
        self.enterContext(patch("ui.input_ui.patch_stdout", return_value=redirect_stdout(io.StringIO())))
        repl = Repl(None)
        started = asyncio.Event()
        received = []

        async def submit(text):
            received.append(text)
            if text == "run":
                repl.start_working()
                started.set()
                await asyncio.Event().wait()
            else:
                repl.exit()

        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(repl.run(submit))
            self.pipe.send_text("\x1b[Z" * 3 + "run\r")  # 三次 Shift+Tab，切换到 auto。
            await started.wait()
            self.assertEqual(permissions.state.mode, permissions.AUTO)
            self.assertIn("模型审查", repl._mode_line().value)
            self.pipe.send_text("\x03")
            while repl.working:
                await asyncio.sleep(0.01)
            self.pipe.send_text("next\r")
        self.assertEqual(received, ["run", "next"])

    async def test_partial_line_survives_redraw_and_interruption(self):
        preview = []

        async def chunks():
            yield "第一"
            self.assertEqual(preview[-1], "第一")
            yield "行\n第二"
            yield "行"
            self.assertEqual(preview[-1], "第二行")
            raise asyncio.CancelledError

        with redirect_stdout(io.StringIO()) as output, self.assertRaises(asyncio.CancelledError):
            await print_text_stream(chunks(), preview.append)
        self.assertEqual(preview[-1], "")
        self.assertEqual(output.getvalue().count("第一行\n第二行\n"), 1)
