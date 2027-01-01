"""用模拟终端检查任务面板、流式文本和补全菜单共用常驻输入区。"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

import permissions
from tasks_store import Task
from ui.input_ui import Repl


class TaskPanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pipe = self.enterContext(create_pipe_input())
        self.output = DummyOutput()
        self.enterContext(create_app_session(input=self.pipe, output=self.output))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.tasks = []
        self.state = SimpleNamespace(tasks_store=SimpleNamespace(list=lambda: self.tasks))
        self.repl = Repl(self.state)

    def test_empty_and_missing_store(self):
        self.assertFalse(self.repl._task_lines())
        self.assertFalse(Repl(None)._task_lines())

    def test_one_literal_line_per_task(self):
        self.tasks.extend([
            Task("1", "<b> & 文档\n第二行\x1b", "不展示长描述"),
            Task("2", "验证", "", active_form="正在验证", status="in_progress"),
            Task("3", "发布", "", active_form="正在发布", status="completed"),
        ])
        lines = fragment_list_to_text(self.repl._task_lines())
        self.assertEqual(lines.splitlines(), [
            "  ☐ #1 <b> & 文档 第二行 ", "  ▶ #2 正在验证", "  ✔ #3 发布",
        ])

    async def test_small_screen_switches_store_and_makes_room_for_completion(self):
        size = Size(rows=12, columns=80)
        self.enterContext(patch.object(self.output, "get_size", return_value=size))
        files = [f"test-{i}.py" for i in range(15)]
        self.enterContext(patch("ui.input_ui.list_candidate_files", return_value=files))
        self.tasks.extend(Task(str(i), f"任务{i}", "") for i in range(1, 30))
        self.tasks.append(Task("30", "测试", "", status="in_progress"))
        app = self.repl.app
        self.repl.start_working()
        self.repl.show_partial("流式内容")
        frames = asyncio.Queue()

        def capture_frame(application):
            screen = application.renderer.last_rendered_screen
            if screen is not None:
                frames.put_nowait("\n".join(
                    "".join(screen.data_buffer[y][x].char for x in range(size.columns))
                    for y in range(screen.height)
                ))

        async def frame_with(text):
            while True:
                frame = await frames.get()
                if text in frame:
                    return frame

        app.after_render += capture_frame
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(app.run_async())
            initial = await frames.get()
            self.assertIn("▶ #30 测试", initial)
            self.assertIn("另有", initial)
            self.assertIn("流式内容", initial)
            self.assertIn("Working", initial)
            self.pipe.send_text("@test")
            menu = await frame_with("test-0.py")
            self.assertIn("❯ @test", menu)
            self.assertIn("▶▶ default", menu)
            self.assertNotIn("test-6.py", menu)

            self.state.tasks_store = SimpleNamespace(list=lambda: [Task("1", "新会话", "")])
            self.repl._buffer.reset()
            app.invalidate()
            switched = await frame_with("新会话")
            self.assertNotIn("#30", switched)
            self.state.tasks_store = SimpleNamespace(list=lambda: [])
            self.repl.show_partial("清空后")
            empty = await frame_with("清空后")
            self.assertNotIn("新会话", empty)
            self.assertIn("▶▶ default", empty)
            app.exit()
