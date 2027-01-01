"""离线验证召回模型的输入、选择结果和失败降级。"""
import asyncio
import json
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai import models
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

import session
from memory import recall, store


class MemoryRecallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.dict(os.environ, API_KEY="offline-test"))
        self.print_step = self.enterContext(patch.object(recall, "print_step"))
        store.ensure_memory_dir()
        self.state = SimpleNamespace(
            history=[ModelRequest([UserPromptPart("先前的问题")])],
            surfaced_memories=set(),
        )
        self.requests = []
        self.reply = '{"selected_memories": []}'

        async def choose(messages, info):
            self.requests.append((messages, info))
            if isinstance(self.reply, BaseException):
                raise self.reply
            return ModelResponse([TextPart(self.reply)])

        model = FunctionModel(choose, settings={"extra_body": {"enable_thinking": False}})
        self.enterContext(patch("agent.core.model", model))

    def save(self, name):
        path = store.memory_dir() / name
        path.write_text(
            "---\nname: 输出偏好\ndescription: 用户喜欢怎样的回答\ntype: user\n---\n只显示结论",
            encoding="utf-8",
        )
        return path

    async def test_skip_short_inputs_empty_candidates_and_already_seen(self):
        self.assertEqual(await recall.inject_memories("我喜欢什么", self.state), [])
        self.save("format.md")
        self.assertEqual(await recall.inject_memories("  继续  ", self.state), [])
        self.state.surfaced_memories.add("format.md")
        self.assertEqual(await recall.inject_memories("我喜欢什么", self.state), [])
        self.assertEqual(self.requests, [])

    async def test_prompt_only_sees_manifest_and_injection_is_staged(self):
        path = self.save("[red]format.md")
        previous = time.time() - 3 * 86400
        os.utime(path, (previous, previous))
        self.save("seen.md")
        self.state.surfaced_memories.add("seen.md")
        self.reply = json.dumps({"selected_memories": [path.name]})
        result = await recall.inject_memories("我喜欢什么", self.state)

        (messages, info), = self.requests
        prompt = messages[0].parts[0].content
        self.assertIn("我喜欢什么", prompt)
        self.assertIn("用户喜欢怎样的回答", prompt)
        self.assertNotIn("只显示结论", prompt)
        self.assertNotIn("先前的问题", prompt)
        self.assertNotIn("seen.md", prompt)
        self.assertFalse(info.function_tools)
        self.assertEqual(info.model_settings["max_retries"], 0)
        self.assertFalse(info.model_settings["extra_body"]["enable_thinking"])
        self.assertGreater(info.model_settings["request_timeout"], 0)

        (reminder,) = result
        self.assertEqual(reminder.metadata, {"is_meta": True, "memory_file": path.name})
        self.assertTrue(reminder.parts[0].content.startswith("<system-reminder>"))
        self.assertIn("只显示结论", reminder.parts[0].content)
        self.assertIn(store.staleness_text(3), reminder.parts[0].content)
        self.assertIn(r"\[red]format.md", self.print_step.call_args.args[1])
        self.assertEqual(recall.surfaced_in(self.state.history + result), {path.name})
        self.assertEqual(self.state.surfaced_memories, {"seen.md"})
        self.assertEqual(len(self.state.history), 1)
        self.assertEqual(session.list_sessions(), [])

    async def test_unknown_duplicate_and_excess_names(self):
        names = [self.save(f"{i}.md").name for i in range(6)]
        self.reply = json.dumps({
            "selected_memories": ["../fake.md", {}, None, "0.md", *names],
        })
        result = await recall.inject_memories("我喜欢什么", self.state)
        self.assertEqual([m.metadata["memory_file"] for m in result], names[:5])

    async def test_file_removed_while_waiting(self):
        path = self.save("format.md")

        async def select(user_input, headers):
            path.unlink()
            return [path.name]

        with patch.object(recall, "_select", select):
            self.assertEqual(await recall.inject_memories("我喜欢什么", self.state), [])
        self.print_step.assert_not_called()

    async def test_bad_replies_and_timeout_continue_but_cancellation_propagates(self):
        self.save("format.md")
        for reply in ("bad", "{}", "[]", '{"selected_memories": "format.md"}', TimeoutError()):
            with self.subTest(reply=reply):
                self.reply = reply
                self.assertEqual(await recall.inject_memories("我喜欢什么", self.state), [])
        self.reply = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await recall.inject_memories("我喜欢什么", self.state)

    async def test_exact_name_avoids_request_and_new_body_is_recalled(self):
        path = self.save("format.md")
        first = await recall.inject_memories("查看 format.md", self.state)
        self.state.history.extend(first)
        self.state.surfaced_memories.update(recall.surfaced_in(first))
        self.assertFalse(await recall.inject_memories("查看 format.md", self.state))
        path.write_text(path.read_text(encoding="utf-8") + "新的偏好", encoding="utf-8")
        updated = await recall.inject_memories("查看 format.md", self.state)
        self.assertIn("新的偏好", updated[0].parts[0].content)
        self.assertFalse(self.requests)

    async def test_expired_and_sensitive_notes(self):
        path = self.save("format.md")
        os.utime(path, (0, 0))
        self.assertFalse(await recall.inject_memories("查看 format.md", self.state))
        path.write_text("password=" + "x" * 24, encoding="utf-8")
        self.assertFalse(await recall.inject_memories("查看 format.md", self.state))
