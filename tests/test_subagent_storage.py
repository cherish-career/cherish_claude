"""验证子 Agent 对话、元数据和 Markdown 配置，所有文件只写入临时目录。"""
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic_ai.messages import (
    ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)

import session
from memory import store


class SubagentStorageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(session, "STORAGE_ROOT", self.root / "projects"))
        self.sid = session.new_session_id()
        self.job = "a12345678"
        self.path = session.project_dir() / self.sid / "subagents" / f"agent-{self.job}.jsonl"

    def test_child_transcript_appends_without_joining_parent_or_resume_list(self):
        child = [
            ModelRequest([UserPromptPart("查看项目\n配置")]),
            ModelResponse([ToolCallPart("read_file", {"path": "配置.py"}, "read")]),
            ModelRequest([ToolReturnPart("read_file", "1\tPORT=8000", "read")]),
            ModelResponse([TextPart("报告\u2028第二行")]),
        ]
        self.assertEqual(session.subagent_file(self.sid, self.job), self.path)
        session.append_subagent_messages(self.sid, self.job, [])
        self.assertFalse(self.path.exists())
        session.append_subagent_messages(self.sid, self.job, child[:2])
        first = self.path.read_bytes()
        session.append_subagent_messages(self.sid, self.job, child[2:])
        self.assertTrue(self.path.read_bytes().startswith(first))
        self.assertEqual(session._parse_history(self.path.read_bytes()), child)
        self.assertFalse(session.session_file(self.sid).exists())
        self.assertEqual(session.list_sessions(), [])

        parent = [ModelRequest([UserPromptPart("主问题")]), ModelResponse([TextPart("总结")])]
        session.append_messages(self.sid, parent)
        self.assertEqual(session.load_history(self.sid), parent)
        self.assertEqual([item[2] for item in session.list_sessions()], ["主问题"])

    def test_metadata_has_separate_file_per_session_and_job(self):
        meta = {"agent_type": "explore", "description": "查找入口"}
        session.write_subagent_meta(self.sid, self.job, meta)
        session.write_subagent_meta("other", self.job, {"agent_type": "general"})
        session.write_subagent_meta(self.sid, "a2", {"description": "检查其余文件"})
        path = self.path.with_suffix(".meta.json")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), meta)
        self.assertFalse(self.path.exists())

    def test_reject_invalid_identifiers_and_hardlinks(self):
        for name in ("", "..", "../other", r"..\unsafe", "C:stream", "x/y", "a.b"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    session.subagent_file(name, self.job)
                with self.assertRaises(ValueError):
                    session.write_subagent_meta(self.sid, name, {})
        outside = self.root / "other.txt"
        outside.write_bytes(b"untouched")
        self.path.parent.mkdir(parents=True)
        self.path.hardlink_to(outside)
        self.path.with_suffix(".meta.json").hardlink_to(outside)
        with self.assertRaises(OSError):
            session.append_subagent_messages(self.sid, self.job, [ModelRequest([UserPromptPart("test")])])
        with self.assertRaises(OSError):
            session.write_subagent_meta(self.sid, self.job, {})
        self.assertEqual(outside.read_bytes(), b"untouched")

    def test_reject_redirected_session_folder(self):
        outside = self.root / "elsewhere"
        outside.mkdir()
        target = session.project_dir() / self.sid
        target.parent.mkdir(parents=True)
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(target))
        else:
            target.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            session.write_subagent_meta(self.sid, self.job, {})
        self.assertFalse(list(outside.iterdir()))

    def test_agent_fields_keep_case_and_ignore_body(self):
        path = self.root / "review.md"
        path.write_text(
            "---\nname: review\ndescription: 审阅: 只读\ntools: read_file, run_command\n"
            "maxTurns: 3\n---\nmaxTurns: 100\ntools: write_file\n",
            encoding="utf-8-sig",
        )
        self.assertEqual(store.parse_frontmatter(path), {
            "name": "review", "description": "审阅: 只读", "tools": "read_file, run_command",
            "maxTurns": "3",
        })
        for raw in (b"", b"plain\nname: not-a-header", b"\xff"):
            path.write_bytes(raw)
            self.assertEqual(store.parse_frontmatter(path), {})
        self.assertEqual(store.parse_frontmatter(self.root / "absent.md"), {})
