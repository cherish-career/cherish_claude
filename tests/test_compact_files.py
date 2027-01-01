"""用临时文件检查压缩后的内容预算、读取顺序和编辑权限。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai.exceptions import ModelRetry

from mentions import restore_file_messages

with patch.dict(os.environ, API_KEY="offline-test"):
    from agent.file_state import ReadFileState
    from agent.tools import edit_file, read_file, write_file


class CompactFileTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, CODING_AGENT_ALLOWED_ROOTS=str(self.root)))
        self.old = ReadFileState()
        self.new = ReadFileState()
        self.ctx = SimpleNamespace(deps=SimpleNamespace(read_file_state=self.old))

    def read(self, name, text, **kwargs):
        path = self.root / name
        path.write_bytes(text.encode("utf-8"))
        read_file(self.ctx, str(path), **kwargs)
        return path

    def restore(self, max_files=5, max_chars=30_000):
        return restore_file_messages(self.old, self.new, max_files=max_files, max_chars=max_chars)

    def test_cached_read_updates_recency_and_pairs_are_chronological(self):
        first = self.read("a", "a")
        other = self.read("b", "b")
        recent = self.read("c", "c")
        self.assertIn("没有变化", read_file(self.ctx, str(first)))
        before = self.old.paths()
        self.assertEqual(before, [str(other), str(recent), str(first)])
        messages = self.restore(max_files=2)
        self.assertEqual(self.old.paths(), before)
        self.assertEqual(self.new.paths(), before[-2:])
        self.assertEqual(len(messages), 4)
        for i, path in enumerate((recent, first)):
            call = messages[i * 2].parts[0]
            result = messages[i * 2 + 1].parts[0]
            self.assertEqual(call.args_as_dict(), {"path": str(path)})
            self.assertEqual(call.tool_call_id, result.tool_call_id)
            self.assertTrue(call.tool_call_id.startswith("mention_"))
        self.assertNotEqual(messages[0].parts[0].tool_call_id, messages[2].parts[0].tool_call_id)

    def test_budget_counts_numbered_characters_and_skips_oversized_files(self):
        small = self.read("small.txt", "一二三四")
        large = self.read("large.txt", "12345")
        self.assertEqual(self.restore(max_files=0), [])
        self.assertEqual(self.restore(max_chars=5), [])
        self.assertFalse(self.new.paths())
        call, result = self.restore(max_chars=6)
        self.assertEqual(result.parts[0].content, "1\t一二三四")
        self.assertEqual(call.parts[0].args_as_dict()["path"], str(small))
        self.assertIsNone(self.new.get(str(large)))

    def test_changed_partial_file_keeps_only_original_lines_and_new_version(self):
        path = self.read("partial", "head\nold", offset=2, limit=20)
        path.write_bytes(b"head\nupdated\ntail")
        call, result = self.restore()
        self.assertEqual(call.parts[0].args_as_dict(), {"path": str(path), "offset": 2, "limit": 1})
        self.assertEqual(result.parts[0].content, "2\tupdated")
        self.ctx.deps.read_file_state = self.new
        with self.assertRaisesRegex(ModelRetry, "完整读取"):
            write_file(self.ctx, str(path), "replace")
        with self.assertRaisesRegex(ModelRetry, "读取范围之外"):
            edit_file(self.ctx, str(path), "tail", "x")
        edit_file(self.ctx, str(path), "updated", "ok")
        self.assertEqual(path.read_bytes(), b"head\nok\ntail")
        path.write_bytes(b"external")
        with self.assertRaisesRegex(ModelRetry, "被改动"):
            edit_file(self.ctx, str(path), "ok", "bad")

    def test_missing_bad_encoding_and_lost_read_ranges_are_not_registered(self):
        valid = self.read("valid", "good")
        self.read("gone", "old").unlink()
        self.read("invalid", "old").write_bytes(b"\xff")
        self.read("short", "one\ntwo", offset=2).write_bytes(b"one")
        edited = self.read("edited", "one\ntwo", offset=2)
        edit_file(self.ctx, str(edited), "two", "new")
        self.assertEqual(len(self.restore()), 2)
        self.assertEqual(self.new.paths(), [str(valid)])

    def test_automatic_restore_skips_sensitive_names_and_links(self):
        for name in (".env", ".env.local", "demo.KEY", "demo.pem", "id_ed25519"):
            self.read(name, "placeholder")
        linked = self.read("linked", "ok")
        (self.root / "other").hardlink_to(linked)
        with patch("agent.tools.read_and_register") as read:
            self.assertEqual(self.restore(), [])
            read.assert_not_called()
        self.assertFalse(self.new.paths())
