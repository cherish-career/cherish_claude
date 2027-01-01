"""真实临时文件与离线模型验证保存失败、进程中断、并发和回退的一致性。"""
import asyncio
import io
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, PropertyMock, patch

from pydantic_ai import models
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import background_jobs
    import compact
    import main
    import permissions
    import plan_mode
    import session
    import session_recovery
    import tasks_store


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "projects"))
        self.enterContext(patch.object(plan_mode, "PLANS_DIR", root / "plans"))
        self.enterContext(patch.object(background_jobs, "JOBS_ROOT", root / "jobs"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.sid = self.state.session_id
        self.path = session.session_file(self.sid)

        async def stream(messages, info):
            yield "收到"

        self.enterContext(main.agent.override(model=FunctionModel(stream_function=stream)))

    async def ask(self, text):
        return await main.run_agent_loop(text, self.state)

    async def resume(self):
        with patch("ui.commands.questionary.select") as menu:
            menu.return_value.ask_async = AsyncMock(return_value=self.sid)
            await main.handle_command("/resume", self.state)

    async def rewind(self, channel="both"):
        with (
            patch("ui.commands.pick_checkpoint", return_value=self.state.file_history.checkpoints[-1]),
            patch("ui.commands.pick_channel", return_value=channel),
        ):
            await main.handle_command("/rewind", self.state)

    async def test_save_gap_is_filled_before_next_turn_and_compaction(self):
        await self.ask("第一轮")
        with patch.object(session, "append_messages", side_effect=PermissionError):
            await self.ask("第二轮")
        self.assertEqual(len(session.load_history(self.sid)), 2)
        await self.ask("第三轮")
        self.assertEqual(session.load_history(self.sid), self.state.history)
        self.assertEqual([cp.history_index for cp in self.state.file_history.checkpoints], [0, 2, 4])

        async def summarize(messages, info):
            return ModelResponse([TextPart("保存测试摘要")])

        with compact.summarizer.override(model=FunctionModel(summarize)):
            await compact.run_compact(self.state)
        await self.rewind()
        self.assertEqual(len(self.state.history), 4)
        self.assertEqual(self.state.history[2].parts[0].content, "第二轮")

    async def test_store_recovers_completed_response_without_replaying_it(self):
        with patch.object(session, "append_messages", side_effect=PermissionError):
            await self.ask("尚未落盘")
        expected = self.state.history.copy()
        self.assertFalse(self.path.exists())
        self.state = main.SessionState()
        await self.resume()
        self.assertEqual(self.state.history, expected)
        self.assertFalse(self.state.pending_input)
        self.assertEqual(session.load_history(self.sid), expected)
        await self.resume()
        self.assertEqual(session.load_history(self.sid), expected)

    async def test_abandoned_first_turn_and_interrupted_stream_are_refilled(self):
        self.assertTrue(self.state.begin_turn("第一轮未完成"))
        self.state.storage.release()  # 进程异常退出，系统释放锁。
        self.state = main.SessionState()
        await self.resume()
        self.assertEqual(self.state.pending_input, "第一轮未完成")
        self.assertFalse(self.state.history)

        async def partial(messages, info):
            yield "模型输出了一半"
            raise asyncio.CancelledError

        with main.agent.override(model=FunctionModel(stream_function=partial)):
            with self.assertRaises(asyncio.CancelledError):
                await self.ask("中断的输入")
        self.state = main.SessionState()
        await self.resume()
        self.assertEqual(self.state.pending_input, "中断的输入")
        self.assertIn("模型输出了一半", self.output.getvalue())
        self.assertNotIn("模型输出了一半", str(self.state.history))

    async def test_repair_requires_confirmation_preserves_corrupt_original(self):
        await self.ask("保留第一轮")
        valid = self.state.history.copy()
        await main.handle_command("/new", self.state)
        self.path.write_bytes(self.path.read_bytes() + b'{"kind":')
        broken = self.path.read_bytes()
        with (
            patch("ui.session_commands.sys.stdin.isatty", return_value=True),
            patch("ui.commands.questionary.confirm") as menu,
        ):
            menu.return_value.ask_async = AsyncMock(side_effect=[False, True])
            await self.resume()
            self.assertNotEqual(self.state.session_id, self.sid)
            self.assertEqual(self.path.read_bytes(), broken)
            await self.resume()
        self.assertEqual(self.state.history, valid)
        backup, = list((session.project_dir() / "repairs").glob("*.json"))
        self.assertEqual(backup.read_bytes(), broken)
        self.assertEqual(session.load_history(self.sid), valid)

    async def test_repair_stops_if_another_terminal_changed_the_record(self):
        await self.ask("第一轮")
        self.path.write_bytes(self.path.read_bytes() + b"{")
        preview, history = session_recovery.repair_prefix(self.sid)
        self.path.write_bytes(preview + b"more")
        with self.assertRaises(ValueError):
            session_recovery.repair(self.sid, preview, history)
        self.assertEqual(self.path.read_bytes(), preview + b"more")

    async def test_locked_and_stale_session_both_refuse_new_turn(self):
        await self.ask("最初输入")
        with session.session_lock(self.sid):
            self.assertEqual(await self.ask("另一个终端忙"), [])
        self.assertEqual(len(self.state.file_history.checkpoints), 1)
        session.append_messages(self.sid, [
            ModelRequest([UserPromptPart("外部提问")]), ModelResponse([TextPart("外部结果")]),
        ])
        saved = self.path.read_bytes()
        self.assertEqual(await self.ask("历史已经不同"), [])
        self.assertEqual(self.path.read_bytes(), saved)
        with patch.object(compact.summarizer, "run") as summarize:
            await main.handle_command("/compact", self.state)
        summarize.assert_not_awaited()

    async def test_concurrent_metadata_update_does_not_erase_other_checkpoints(self):
        other = main.SessionState(session_id=self.sid)
        await self.ask("先保存")
        with self.assertRaises(ValueError):
            other.make_checkpoint("独立终端")
        restored = main.SessionState(session_id=self.sid)
        self.assertEqual([cp.prompt for cp in restored.file_history.checkpoints], ["先保存"])

    async def test_late_job_prevents_rewind(self):
        await self.ask("有后台工作")
        with patch.object(type(self.state.job_registry), "busy", new_callable=PropertyMock) as busy:
            busy.side_effect = [False, True]
            await self.rewind()
        self.assertEqual(len(self.state.history), 2)
        self.assertEqual(len(self.state.file_history.checkpoints), 1)

    async def test_rollback_if_saving_checkpoint_after_restoring_tasks_fails(self):
        await self.ask("更新待办")
        self.state.tasks_store.create("新增", "本轮创建")
        with patch.object(self.state.file_history, "_save", side_effect=OSError):
            await self.rewind()
        self.assertEqual(self.state.tasks_store.get("1").subject, "新增")
        self.assertEqual(session.load_history(self.sid), self.state.history)
        self.assertEqual(len(self.state.file_history.checkpoints), 1)
