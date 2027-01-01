"""在临时目录里检查文件工具，不发模型请求。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai.exceptions import ModelRetry

with patch.dict(os.environ, API_KEY="offline-test"):
    from agent.file_state import ReadFileState
    from agent.tools import edit_file, read_file, write_file


class FileToolTests(unittest.TestCase):
    def setUp(self):
        self.file = Path(self.enterContext(TemporaryDirectory())) / "示例.txt"
        self.path = str(self.file)
        self.ctx = SimpleNamespace(deps=SimpleNamespace(read_file_state=ReadFileState()))

    def test_numbered_pages_and_duplicate_read(self):
        self.file.write_bytes("甲\n乙\n丙\n".encode())
        page = read_file(self.ctx, self.path, offset=2, limit=2)
        self.assertEqual(page, "2\t乙\n3\t丙")
        self.assertNotIn("2\t乙", read_file(self.ctx, self.path, offset=2, limit=2))
        self.assertEqual(read_file(self.ctx, self.path, offset=1, limit=1), "1\t甲")

    def test_default_page_size_and_resume_offset(self):
        self.file.write_bytes("\n".join(f"行{i}" for i in range(1, 2002)).encode())
        page = read_file(self.ctx, self.path)
        self.assertIn("2000\t行2000", page)
        self.assertNotIn("行2001", page)
        self.assertIn("offset=2001", page)
        self.assertEqual(read_file(self.ctx, self.path, offset=2001), "2001\t行2001")

    def test_nonpositive_ranges_do_not_register_a_read(self):
        self.file.write_bytes(b"sample")
        for options in ({"offset": 0}, {"offset": -1}, {"limit": 0}, {"limit": -1}):
            with self.subTest(options=options), self.assertRaises(ModelRetry):
                read_file(self.ctx, self.path, **options)
        self.assertIsNone(self.ctx.deps.read_file_state.get(self.path))

    def test_existing_file_requires_a_read(self):
        self.file.write_bytes(b"original")
        with self.assertRaises(ModelRetry):
            edit_file(self.ctx, self.path, "original", "new")
        with self.assertRaises(ModelRetry):
            write_file(self.ctx, self.path, "new")
        self.assertEqual(self.file.read_bytes(), b"original")

    def test_reminding_does_not_refresh_file_or_authorize_writes(self):
        write_file(self.ctx, self.path, "original")
        state = self.ctx.deps.read_file_state
        self.assertEqual(state.stale_paths(), [])
        before = state.get(self.path)["timestamp"]
        self.file.write_bytes(b"external")
        os.utime(self.file, ns=(before, before + 2_000_000_000))
        self.assertEqual(state.stale_paths(), [str(self.file.resolve())])
        self.assertEqual(state.stale_paths(), [])
        self.assertEqual(state.get(self.path)["timestamp"], before)
        self.assertEqual(state.get(self.path)["content"], "original")
        with self.assertRaises(ModelRetry):
            write_file(self.ctx, self.path, "unexpected")
        self.assertIn("external", read_file(self.ctx, self.path))
        edit_file(self.ctx, self.path, "external", "updated")
        self.assertEqual(state.stale_paths(), [])
        self.file.unlink()
        self.assertEqual(state.stale_paths(), [])

    def test_disappeared_file_is_not_recreated_by_edit(self):
        self.file.write_bytes(b"original")
        read_file(self.ctx, self.path)
        self.file.unlink()
        with self.assertRaises(ModelRetry):
            edit_file(self.ctx, self.path, "original", "new")
        self.assertFalse(self.file.exists())

    def test_same_size_external_change_even_with_restored_mtime(self):
        for tool, args in ((edit_file, ("key", "value")), (write_file, ("replacement",))):
            with self.subTest(tool=tool.__name__):
                ctx = SimpleNamespace(deps=SimpleNamespace(read_file_state=ReadFileState()))
                self.file.write_bytes(b"key: one")
                read_file(ctx, self.path)
                before = self.file.stat()
                self.file.write_bytes(b"key: two")
                os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
                with self.assertRaises(ModelRetry):
                    tool(ctx, self.path, *args)
                self.assertEqual(self.file.read_bytes(), b"key: two")
                self.assertIn("key: two", read_file(ctx, self.path))

    def test_invalid_or_ambiguous_edits_leave_original_intact(self):
        self.file.write_bytes(b"a = 1\nb = 1\n")
        read_file(self.ctx, self.path)
        for old, new in (("", "x"), ("missing", "x"), ("a", "a"), ("1", "2")):
            with self.subTest(old=old), self.assertRaises(ModelRetry):
                edit_file(self.ctx, self.path, old, new)
            self.assertEqual(self.file.read_bytes(), b"a = 1\nb = 1\n")
        edit_file(self.ctx, self.path, "1", "2", replace_all=True)
        self.assertEqual(self.file.read_bytes(), b"a = 2\nb = 2\n")

    def test_repeated_text_outside_the_page_is_not_silently_edited(self):
        self.file.write_bytes(b"first: same\nsecond: same")
        read_file(self.ctx, self.path, offset=2, limit=1)
        for replace_all in (False, True):
            with self.subTest(replace_all=replace_all), self.assertRaises(ModelRetry):
                edit_file(self.ctx, self.path, "same", "changed", replace_all=replace_all)
        with self.assertRaises(ModelRetry):
            edit_file(self.ctx, self.path, "first", "changed")
        with self.assertRaises(ModelRetry):
            write_file(self.ctx, self.path, "changed")
        self.assertEqual(self.file.read_bytes(), b"first: same\nsecond: same")
        edit_file(self.ctx, self.path, "second", "changed")
        self.assertEqual(self.file.read_bytes(), b"first: same\nchanged: same")

    def test_successive_edits_refresh_snapshot_and_allow_verification(self):
        write_file(self.ctx, self.path, "one")
        edit_file(self.ctx, self.path, "one", "two")
        edit_file(self.ctx, self.path, "two", "three")
        self.assertEqual(read_file(self.ctx, self.path), "1\tthree")
        write_file(self.ctx, self.path, "four")
        self.assertEqual(read_file(self.ctx, self.path), "1\tfour")

    def test_edit_does_not_expand_the_read_window(self):
        self.file.write_bytes(b"hidden\nshown\nafter")
        read_file(self.ctx, self.path, offset=2, limit=1)
        edit_file(self.ctx, self.path, "shown", "new")
        edit_file(self.ctx, self.path, "new", "updated")
        with self.assertRaises(ModelRetry):
            edit_file(self.ctx, self.path, "hidden", "unexpected")
        with self.assertRaises(ModelRetry):
            write_file(self.ctx, self.path, "unexpected")
        self.assertEqual(self.file.read_bytes(), b"hidden\nupdated\nafter")

    def test_overlapping_match_starts_before_the_read_window(self):
        # 全文和第 2–3 行的 count("a\na") 都等于 1，但替换起点不相同。
        for replace_all in (False, True):
            with self.subTest(replace_all=replace_all):
                self.file.write_bytes(b"a\na\na")
                read_file(self.ctx, self.path, offset=2, limit=2)
                with self.assertRaises(ModelRetry):
                    edit_file(self.ctx, self.path, "a\na", "b", replace_all=replace_all)
                self.assertEqual(self.file.read_bytes(), b"a\na\na")

    def test_multiline_edit_preserves_crlf_and_missing_final_newline(self):
        self.file.write_bytes(b"a\r\nb\r\nc")
        read_file(self.ctx, self.path)
        edit_file(self.ctx, self.path, "a\nb", "first\nsecond")
        self.assertEqual(self.file.read_bytes(), b"first\r\nsecond\r\nc")

    def test_failed_replace_keeps_original_and_cleans_up(self):
        self.file.write_bytes(b"\xef\xbb\xbfexample")
        read_file(self.ctx, self.path)
        with patch("agent.file_state.os.replace", side_effect=PermissionError), self.assertRaises(ModelRetry):
            edit_file(self.ctx, self.path, "example", "changed")
        self.assertEqual(self.file.read_bytes(), b"\xef\xbb\xbfexample")
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])
        edit_file(self.ctx, self.path, "example", "changed")
        self.assertEqual(self.file.read_bytes(), b"\xef\xbb\xbfchanged")
