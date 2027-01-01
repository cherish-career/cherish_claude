"""项目记忆的目录边界、索引、召回文本与实际写入判定。"""
import os
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

import session
from memory import store


class MemoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(session, "STORAGE_ROOT", self.root / "projects"))
        self.directory = store.memory_dir()

    def test_each_project_shares_one_index_across_sessions(self):
        self.assertIsNone(store.read_index())
        self.assertEqual(store.scan_memory_files(), [])
        self.assertFalse(self.directory.exists())
        store.ensure_memory_dir()
        self.assertEqual(self.directory.parent, session.session_file("demo").parent)
        store.index_path().write_text("项目 A", encoding="utf-8-sig")
        with chdir(self.root):
            self.assertNotEqual(store.memory_dir(), self.directory)
            self.assertIsNone(store.read_index())
            self.assertFalse(store.is_memory_path(self.directory / "a.md"))
        self.assertEqual(store.read_index(), "项目 A")

    def test_manifest_uses_newest_first_and_only_metadata(self):
        store.ensure_memory_dir()
        store.index_path().write_text("索引", encoding="utf-8")
        (self.directory / "old.md").write_bytes(b"old")
        os.utime(self.directory / "old.md", (1_000_000, 1_000_000))
        (self.directory / "empty.md").write_text("  ", encoding="utf-8-sig")
        (self.directory / "invalid.md").write_bytes(b"\xff")
        (self.directory / "folder.md").mkdir()
        (self.directory / "test.md").write_text(
            "---\nname: 习惯\ndescription: 语言: 中文\ntype: user\n---\n只给主模型看的正文",
            encoding="utf-8-sig",
        )
        headers = store.scan_memory_files()
        self.assertEqual([h.filename for h in headers], ["test.md", "old.md"])
        self.assertEqual([h.name for h in headers], ["习惯", "old"])
        manifest = store.format_manifest(headers)
        self.assertIn("[user] test.md", manifest)
        self.assertIn("语言: 中文", manifest)
        self.assertNotIn("正文", manifest)

    def test_read_limits_are_in_utf8_bytes_and_lines(self):
        store.ensure_memory_dir()
        store.index_path().write_text("索引\n" * 201, encoding="utf-8")
        index = store.read_index()
        self.assertEqual(index.count("索引\n"), 200)
        self.assertIn("200 行", index)
        path = self.directory / "sample.md"
        path.write_text("中" * 1500, encoding="utf-8")
        content = store.read_memory(path)
        self.assertIn("截断", content)
        self.assertEqual(content.splitlines()[0], "中" * (store.MAX_MEMORY_BYTES // 3))
        self.assertEqual(store.truncate_content("一\n二三四", 3, 8, "提示"), "一\n\n> 提示")
        store.index_path().write_bytes(b"\xff")
        self.assertIsNone(store.read_index())

    def test_only_direct_regular_markdown_files_are_allowed(self):
        store.ensure_memory_dir()
        self.assertTrue(store.is_memory_path(str(store.index_path())))
        self.assertTrue(store.is_memory_path(self.directory / "新主题.md"))
        for name in (
            "task.json", "index.md:stream.md", "../outside.md", "child/a.md",
            "child/../a.md", ".consolidate-lock", "broken\0.md",
        ):
            with self.subTest(name=name):
                self.assertFalse(store.is_memory_path(self.directory / name))
        other = self.root / "other.md"
        other.write_bytes(b"not a memory")
        store.index_path().hardlink_to(other)
        linked = self.directory / "linked.md"
        linked.hardlink_to(other)
        self.assertFalse(store.is_memory_path(linked))
        self.assertIsNone(store.read_index())
        self.assertIsNone(store.read_memory(linked))
        self.assertEqual(store.scan_memory_files(), [])

    def test_redirected_memory_directory_is_rejected(self):
        other = self.root / "elsewhere"
        other.mkdir()
        (other / "a.md").write_bytes(b"outside")
        self.directory.parent.mkdir(parents=True)
        if os.name == "nt":
            # 普通 Windows 账号通常没有创建符号链接的权限。目录联接可以复现重定向。
            import _winapi
            _winapi.CreateJunction(str(other), str(self.directory))
        else:
            self.directory.symlink_to(other, target_is_directory=True)
        self.assertFalse(store.is_memory_path(self.directory / "a.md"))
        self.assertFalse(store.is_memory_path(self.directory / "new.md"))
        self.assertEqual(store.scan_memory_files(), [])
        with self.assertRaises(OSError):
            store.ensure_memory_dir()

    def test_only_successful_writes_are_reported(self):
        store.ensure_memory_dir()
        path = str(self.directory / "demo.md")
        index = str(store.index_path())
        failed = [
            ModelResponse(parts=[
                ToolCallPart("write_file", {"path": path}, n) for n in ("1", "2", "3", "4")
            ]),
            ModelRequest(parts=[
                ToolReturnPart("write_file", "用户拒绝", "1", metadata={"denied": True}),
                ToolReturnPart("write_file", "错误：写入失败", "2"),
                ToolReturnPart("write_file", "先读再写", "3", outcome="retried"),
                ToolReturnPart("write_file", f"已写入 {path}", "4", outcome="denied"),
            ]),
        ]
        self.assertFalse(store.has_memory_writes(failed))
        success = [
            ModelResponse(parts=[
                ToolCallPart("write_file", {"path": path}, "5"),
                ToolCallPart("edit_file", {"path": path}, "6"),
                ToolCallPart("edit_file", {"path": index}, "7"),
                ToolCallPart("write_file", {"path": "outside.md"}, "8"),
            ]),
            ModelRequest(parts=[
                ToolReturnPart("write_file", f"已写入 {path}", "5"),
                ToolReturnPart("edit_file", f"已编辑 {path}（替换 1 处）", "6"),
                ToolReturnPart("edit_file", f"已编辑 {index}（替换 1 处）", "7"),
                ToolReturnPart("write_file", "已写入 outside.md", "8"),
            ]),
        ]
        self.assertFalse(store.has_memory_writes(success[:1]))
        self.assertTrue(store.has_memory_writes(success))
        self.assertEqual(store.written_memory_files(failed + success), ["demo.md", "MEMORY.md"])
