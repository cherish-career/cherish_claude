"""检查 @ 路径解析、文件候选和本地读取，不发起网络请求。"""
import os
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai.exceptions import ModelRetry

from mentions import build_mention_messages, extract_at_mentions, format_mention_path, list_candidate_files

with patch.dict(os.environ, API_KEY="offline-test"):
    from agent.file_state import ReadFileState
    from agent.tools import edit_file, write_file


class MentionTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(chdir(root))

    def test_extract_in_order_without_matching_emails_or_partial_paths(self):
        text = '看 @目录/说明.md，发给 a@b.com @main.py 和 @目录/说明.md。 @bad+name @"含 空格.py"'
        self.assertEqual(extract_at_mentions(text), ["目录/说明.md", "main.py", "含 空格.py"])
        self.assertEqual(extract_at_mentions("a@b.com @ @\n@main.py"), ["main.py"])

    def test_completions_round_trip(self):
        for path in (r"C:\demo\main.py", r"src\配置.py", "~/intro.md", "d/a+b", "目录/有 空格.py"):
            with self.subTest(path=path):
                self.assertEqual(extract_at_mentions("@" + format_mention_path(path)), [path])

    def test_git_candidates_use_nul_separator(self):
        with patch("mentions.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "目录/有 空格.py\0.env\0local/test.KEY\0test.py\0"
            self.assertEqual(list_candidate_files(), ["目录/有 空格.py", "test.py"])
            self.assertEqual(run.call_args.args[0], ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"])

    def test_fallback_candidates_skip_caches(self):
        for name in ("main.py", "src/中文 文档.md", ".venv/lib.py", "build/a", "__pycache__/b", ".env.local"):
            path = Path(name)
            path.parent.mkdir(exist_ok=True)
            path.touch()
        with patch("mentions.subprocess.run", side_effect=FileNotFoundError):
            self.assertEqual(list_candidate_files(), ["main.py", "src/中文 文档.md"])

    def test_unreadable_files_do_not_prevent_valid_references(self):
        Path("bad.bin").write_bytes(b"\xff")
        Path("ok").write_text("可以读取", encoding="utf8")
        state = ReadFileState()
        skipped = []
        messages = build_mention_messages(["missing", ".", "bad.bin", "ok", "./ok"], state, skipped=skipped)
        self.assertEqual(skipped, ["missing", ".", "bad.bin"])
        self.assertIsNone(state.get("bad.bin"))
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[-1].parts[0].content, "1\t可以读取")
        self.assertEqual(state.get("ok")["content"], "可以读取")

    def test_mention_does_not_grant_edits_outside_read_range(self):
        ctx = SimpleNamespace(deps=SimpleNamespace(read_file_state=ReadFileState()))
        path = Path("large.txt")
        original = b"line\n" * 2000 + b"tail"
        path.write_bytes(original)
        _, result = build_mention_messages([str(path)], ctx.deps.read_file_state)
        self.assertIn("offset=2001", result.parts[0].content)
        self.assertNotIn("tail", result.parts[0].content)
        with self.assertRaisesRegex(ModelRetry, "读取范围之外"):
            edit_file(ctx, str(path), "tail", "new")
        with self.assertRaisesRegex(ModelRetry, "完整读取"):
            write_file(ctx, str(path), "new")
        self.assertEqual(path.read_bytes(), original)
