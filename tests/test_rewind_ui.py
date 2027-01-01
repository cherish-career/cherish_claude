"""用离线模拟键盘测试 /rewind 两层菜单，不实际改动文件。"""
import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from ui import rewind


UP, DOWN, LEFT, RIGHT = "\x1b[A", "\x1b[B", "\x1b[D", "\x1b[C"
ENTER, ESC, CTRL_C, CTRL_D = "\r", "\x1b", "\x03", "\x04"


class RewindPickerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pipe = self.enterContext(create_pipe_input())
        self.enterContext(create_app_session(input=self.pipe, output=DummyOutput()))
        self.first = SimpleNamespace(prompt="第一条\n消息", timestamp=time.time() - 61)
        self.last = SimpleNamespace(prompt="第二条消息", timestamp=time.time())
        self.history = SimpleNamespace(checkpoints=[self.first, self.last], turn_stats=Mock(return_value=[]))
        self.plan = [
            SimpleNamespace(path="a/file.py", action="restore", insertions=1, deletions=2, conflict=False),
            SimpleNamespace(path="b/file.py", action="delete", insertions=0, deletions=3, conflict=False),
        ]

    async def choose(self, menu, *keys):
        self.pipe.send_text("".join(keys))
        return await asyncio.wait_for(menu, timeout=3)

    async def test_checkpoint_order_single_turn_counts_and_unreadable_backups(self):
        self.history.turn_stats.side_effect = [OSError(), self.plan]
        latest, oldest = rewind._checkpoint_options(self.history)
        self.assertIs(latest[0], self.last)
        self.assertIn("无法读取", fragment_list_to_text(latest[2]))
        self.assertEqual(oldest[1], "第一条 消息")
        self.assertEqual(fragment_list_to_text(oldest[2]), "2 个文件 +1 -5")
        self.history.turn_stats.side_effect = ValueError()
        self.assertIs(await self.choose(rewind.pick_checkpoint(self.history), ENTER), self.last)
        self.assertIs(await self.choose(rewind.pick_checkpoint(self.history), DOWN, ENTER), self.first)

    async def test_archived_checkpoints_share_labels_across_both_menus(self):
        self.first.archive_name = "session-20261231-172200-abcd12345678.jsonl"
        same = SimpleNamespace(prompt="继续", archive_name=self.first.archive_name)
        newer = SimpleNamespace(
            prompt="继续", archive_name="session-20261231-172201-efgh12345678.jsonl",
        )
        self.history.checkpoints = [self.first, same, newer, self.last]
        labels = [opt[1] for opt in rewind._checkpoint_options(self.history)]
        self.assertEqual(labels, [
            "第二条消息",
            "[压缩前 · 12-31 17:22 · efgh] 继续",
            "[压缩前 · 12-31 17:22 · abcd] 继续",
            "[压缩前 · 12-31 17:22 · abcd] 第一条 消息",
        ])
        selected = await self.choose(rewind.pick_checkpoint(self.history), UP, ENTER)
        self.assertIs(selected, self.first)
        with patch.object(rewind, "_ListPicker") as picker:
            picker.return_value.run = AsyncMock(return_value=None)
            await rewind.pick_channel(selected, self.plan)
            header = fragment_list_to_text(picker.call_args.kwargs["header"])
            self.assertIn(labels[-1], header)

    async def test_unavailable_archive_only_offers_safe_code_or_cancel(self):
        self.first.archive_name = "missing.jsonl"

        def menu(plan):
            return rewind.pick_channel(self.first, plan, conversation_available=False)

        with patch.object(rewind, "_ListPicker") as picker:
            picker.return_value.run = AsyncMock(return_value=None)
            await menu(self.plan)
            header = fragment_list_to_text(picker.call_args.kwargs["header"])
            self.assertIn("会话存档不可用", header)
            self.assertIn("[压缩前 · missing]", header)
            self.assertEqual([opt[0] for opt in picker.call_args.args[1]], ["code", None])
        self.assertEqual(await self.choose(menu(self.plan), ENTER), "code")
        self.assertIsNone(await self.choose(menu(self.plan), DOWN, ENTER))
        self.plan[0].conflict = True
        for plan in (self.plan, None):
            self.assertIsNone(await self.choose(menu(plan), ENTER))
            self.assertIsNone(await self.choose(menu(plan), DOWN, ENTER))

    async def test_channel_choices_and_cancellation(self):
        for key, expected in (
            ("", "both"), (DOWN, "conversation"), ("jj", "code"), ("jk", "both"),
            (UP, None), (ESC, None), (CTRL_C, None), (CTRL_D, None),
        ):
            with self.subTest(key=key):
                menu = rewind.pick_channel(self.first, self.plan)
                self.assertEqual(await self.choose(menu, key, ENTER), expected)
        self.assertIsNone(await self.choose(rewind.pick_checkpoint(self.history), ESC))

    async def test_preview_lists_paths_and_limits_choices_for_conflicts(self):
        with patch.object(rewind, "_ListPicker") as picker:
            picker.return_value.run = AsyncMock(return_value=None)
            await rewind.pick_channel(self.first, self.plan)
            kwargs = picker.call_args.kwargs
            header = fragment_list_to_text(kwargs["header"])
            self.assertIn("1 分钟前", header)
            self.assertIn("2 个文件 +1 -5", header)
            self.assertIn("任务、长期记忆和未跟踪文件", header)
        self.plan[0].conflict = True
        view = rewind._ListPicker("确认", [("conversation", "对话", None)], files=self.plan)
        paths = fragment_list_to_text(view._render_files())
        self.assertIn("冲突 恢复 a/file.py +1 -2", paths)
        self.assertIn("删除 b/file.py +0 -3", paths)
        for plan in (self.plan, None):
            self.assertEqual(await self.choose(rewind.pick_channel(self.first, plan), ENTER), "conversation")
            self.assertIsNone(await self.choose(rewind.pick_channel(self.first, plan), DOWN, ENTER))

    async def test_long_lists_scroll_and_extra_enter_is_not_carried_over(self):
        options = [(n, f"提问 {n}", [("", "改动量")]) for n in range(50)]
        picker = rewind._ListPicker("选择", options, files=self.plan * 20)
        selected = await self.choose(picker.run(), UP, LEFT, RIGHT, LEFT, ENTER, ENTER)
        self.assertEqual(selected, 49)
        self.assertEqual(picker.file_cursor, 39)
        self.assertIsNone(await self.choose(rewind.pick_channel(self.first, []), CTRL_C))
