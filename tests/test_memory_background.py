"""在临时项目里用离线模型验证后台的文件边界、提炼、整理和退出。"""
import asyncio
import os
import time
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai import models
from pydantic_ai.messages import (
    ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import permissions
    import session
    from memory import background, store


class MemoryBackgroundTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "history"))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(background, "_memory_lock", asyncio.Lock()))
        self.display = self.enterContext(patch.object(background, "print_step"))
        store.ensure_memory_dir()
        self.note = store.memory_dir() / "feedback.md"
        self.history = [
            ModelRequest(parts=[UserPromptPart("讲解时请先给出调用顺序")]),
            ModelResponse(parts=[TextPart("好的")]),
        ]
        self.state = SimpleNamespace(history=self.history, session_id="current")
        self.addAsyncCleanup(background.drain, timeout=0)

    def mock_fork(self, *responses):
        pending = iter(responses)
        results = []

        async def respond(messages, info):
            self.assertEqual({t.name for t in info.function_tools}, {"read_file", "edit_file", "write_file"})
            self.assertIn(str(store.index_path()), info.instructions)
            results.extend(p for p in messages[-1].parts if isinstance(p, ToolReturnPart))
            return ModelResponse(parts=next(pending))

        self.enterContext(background.fork_agent.override(model=FunctionModel(respond)))
        return results

    async def test_extract_only_accesses_memory_and_leaves_history_untouched(self):
        outside = Path.cwd() / "profile.md"
        outside.write_text("private", encoding="utf-8")
        replies = self.mock_fork(
            [
                ToolCallPart("read_file", {"path": str(outside)}),
                ToolCallPart("write_file", {"path": str(outside), "content": "覆盖"}),
                ToolCallPart("edit_file", {"path": str(outside), "old_string": "a", "new_string": "b"}),
                ToolCallPart("write_file", {"path": str(background._lock_path()), "content": "x"}),
                ToolCallPart("write_file", {"path": str(self.note), "content": "先讲调用顺序"}),
                ToolCallPart("write_file", {"path": str(store.index_path()), "content": "- 讲解习惯"}),
            ],
            [TextPart("已记录")],
        )
        await background._extract(self.history)
        self.assertEqual([bool((p.metadata or {}).get("denied")) for p in replies], [True] * 4 + [False] * 2)
        self.assertNotIn("private", str(replies))
        self.assertEqual(outside.read_text(encoding="utf-8"), "private")
        self.assertFalse(background._lock_path().exists())
        self.assertEqual(store.read_memory(self.note), "先讲调用顺序")
        self.assertEqual(store.read_index(), "- 讲解习惯")
        self.assertEqual(len(self.history), 2)
        message = self.display.call_args.args[1]
        self.assertIn(self.note.name, message)
        self.assertNotIn("MEMORY.md", message)

    async def test_memory_write_rechecks_mode_after_extraction_started(self):
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))

        async def respond(messages, info):
            if permissions.state.mode != permissions.PLAN:
                permissions.set_mode(permissions.PLAN)
                args = {"path": str(self.note), "content": "规划时不应写入"}
                return ModelResponse(parts=[ToolCallPart("write_file", args)])
            reply, = [p for p in messages[-1].parts if isinstance(p, ToolReturnPart)]
            self.assertTrue(reply.metadata["denied"])
            return ModelResponse(parts=[TextPart("已停止")])

        with background.fork_agent.override(model=FunctionModel(respond)):
            await background._extract(self.history)
        self.assertFalse(self.note.exists())

    async def test_fork_omits_recalled_text_without_changing_chat(self):
        reminder = ModelRequest(
            [UserPromptPart("以前保存的事实")],
            metadata={"is_meta": True, "memory_file": "old.md"},
        )
        self.history.insert(1, reminder)

        async def inspect(messages, info):
            prompts = [p.content for msg in messages for p in msg.parts if isinstance(p, UserPromptPart)]
            self.assertEqual(prompts[0], "讲解时请先给出调用顺序")
            self.assertNotIn("以前保存的事实", prompts)
            return ModelResponse([TextPart("无需保存")])

        with background.fork_agent.override(model=FunctionModel(inspect)):
            await background._extract(self.history)
        self.assertIs(self.history[1], reminder)

    async def test_dream_thresholds_and_file_edit(self):
        self.note.write_text("旧内容", encoding="utf-8")
        marker = background._lock_path()
        marker.touch()
        for name in ["current", "1", "2", "3", "4"]:
            session.session_file(name).touch()
        old = time.time() - 25 * 3600
        os.utime(marker, (old, old))
        self.assertFalse(background._dream_due("current"))  # 当前会话不算。
        session.session_file("5").touch()
        self.assertTrue(background._dream_due("current"))
        replies = self.mock_fork(
            [ToolCallPart("read_file", {"path": str(self.note)})],
            [ToolCallPart("edit_file", {
                "path": str(self.note), "old_string": "旧内容", "new_string": "新内容",
            })],
            [TextPart("[red]已整理[/red]")],
        )
        await background.dream(self.history, session_id="current")
        self.assertEqual(len(replies), 2)
        self.assertEqual(store.read_memory(self.note), "新内容")
        self.assertIn(r"\[red]", self.display.call_args.args[1])
        for i in range(6, 12):
            session.session_file(str(i)).touch()
        self.assertFalse(background._dream_due("current"))  # 尚未满 24 小时。

    async def test_manual_dream_empty_or_failed_does_not_advance_marker(self):
        with patch.object(background, "_run_fork") as fork:
            await background.dream([], force=True)
            fork.assert_not_awaited()
        self.note.write_text("记忆", encoding="utf-8")

        async def slow(messages, info):
            await asyncio.Event().wait()

        self.enterContext(background.fork_agent.override(model=FunctionModel(slow)))
        with patch.object(background, "FORK_TIMEOUT", 0.05):
            with self.assertRaises(TimeoutError):
                await background.dream([], force=True)
        self.assertFalse(background._lock_path().exists())

    def test_marker_update_does_not_modify_hardlink_target(self):
        outside = Path.cwd() / "untouched"
        outside.touch()
        old = time.time() - 25 * 3600
        os.utime(outside, (old, old))
        before = outside.stat().st_mtime_ns
        marker = background._lock_path()
        try:
            marker.hardlink_to(outside)
        except OSError:
            self.skipTest("当前文件系统不支持硬链接")
        background._mark_dream_done()
        self.assertFalse(marker.samefile(outside))
        self.assertEqual(outside.stat().st_mtime_ns, before)

    async def test_successful_main_write_skips_extraction_only(self):
        self.note.write_text("已记录", encoding="utf-8")
        messages = [
            ModelResponse(parts=[ToolCallPart("write_file", {"path": str(self.note)}, tool_call_id="w")]),
            ModelRequest(parts=[ToolReturnPart("write_file", f"已写入 {self.note}", tool_call_id="w")]),
        ]
        with patch.object(background, "_extract") as extract, patch.object(background, "dream") as dream:
            await background._run_background(self.history, messages, "current")
            extract.assert_not_awaited()
            dream.assert_awaited_once_with(self.history, session_id="current")

    async def test_manual_dream_waits_for_extraction_snapshot_and_no_concurrent_schedule(self):
        started = asyncio.Event()
        release = asyncio.Event()
        prompts = []

        async def run_fork(prompt, history):
            prompts.append(prompt)
            if len(prompts) == 1:
                started.set()
                await release.wait()
                self.note.write_text("刚提炼的记忆", encoding="utf-8")
            return SimpleNamespace(output="已完成", new_messages=lambda: [])

        with patch.object(background, "_run_fork", side_effect=run_fork) as fork:
            background.schedule(self.state, self.history)
            self.history.clear()
            await asyncio.wait_for(started.wait(), timeout=2)
            self.assertEqual(len(fork.call_args.args[1]), 2)
            background.schedule(self.state, [])
            manual = asyncio.create_task(background.dream([], force=True))
            await asyncio.sleep(0)
            self.assertFalse(manual.done())
            release.set()
            await manual
            await background.drain()
        self.assertEqual(len(prompts), 2)
        self.assertIn(self.note.name, prompts[1])
        self.assertTrue(background._lock_path().is_file())

    async def test_failure_redacted_and_exit_timeout_cancels_pending_task(self):
        with patch.object(background, "_extract", side_effect=RuntimeError("private")):
            await background._run_background([], [], "current")
        self.assertIn("RuntimeError", str(self.display.call_args))
        self.assertNotIn("private", str(self.display.call_args))
        started = asyncio.Event()

        async def slow_extract(history):
            started.set()
            await asyncio.Event().wait()

        with patch.object(background, "_extract", side_effect=slow_extract):
            background.schedule(self.state, [])
            await asyncio.wait_for(started.wait(), timeout=2)
            await background.drain(timeout=0)
        self.assertFalse(background._background_tasks)

    async def test_busy_extraction_coalesces_subsequent_turns(self):
        started, release = asyncio.Event(), asyncio.Event()
        seen = []

        async def handle(history, messages, sid):
            started.set()
            seen.append(len(messages))
            await release.wait()

        with patch.object(background, "_run_background", side_effect=handle):
            background.schedule(self.state, self.history)
            await started.wait()
            background.schedule(self.state, self.history)
            background.schedule(self.state, self.history)
            release.set()
            await background.drain()
        self.assertEqual(seen, [2, 4])
