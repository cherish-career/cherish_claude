"""清理始终指向临时会话，真实项目和作业数据不参与测试。"""
import os
import time
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

import background_jobs
import job_storage
import maintenance
import session
from file_history import FileHistory


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "projects"))
        self.enterContext(patch.object(background_jobs, "JOBS_ROOT", root / "jobs"))
        self.owner = self.enterContext(patch.object(job_storage, "_active", return_value=False))
        self.sid = "demo"
        self.messages = [
            ModelRequest([UserPromptPart("测试")]), ModelResponse([TextPart("答复")]),
        ]
        session.append_messages(self.sid, self.messages)
        self.fh = FileHistory(self.sid)
        self.fh.make_checkpoint(0, "开始")
        self.now = time.time()
        self.orphan = self.backup(b"old data")

    def age(self, file, days=40):
        stamp = self.now - days * maintenance.DAY
        os.utime(file, (stamp, stamp))
        return file

    def backup(self, data):
        return self.age(self.fh.dir / self.fh._backup(data))

    def job(self, job_id, **extra):
        folder = background_jobs.JOBS_ROOT / self.sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / f"{job_id}.log"
        log.write_text("done", encoding="utf-8")
        job_storage.save_job(log, {
            "status": "completed", "owner": 123, "notified": True,
            "pending_events": [], "dropped": 0, "background": True, **extra,
        })
        return self.age(log)

    def test_dry_run_preserves_data_and_respects_all_references(self):
        target = Path("sample.txt")
        target.write_bytes(b"v1")
        with self.fh.track_edit(str(target), b"v2"):
            target.write_bytes(b"v2")
        referenced = self.backup(b"v1")
        saved = self.age(session.archive_session(self.sid))
        self.fh.bind_archive(saved.name, session.archive_digest(self.sid, saved.name))
        summary = self.age(session.archive_session(self.sid))
        self.messages[1].parts[0].content = f"查看完整对话 {summary}"
        session.rewrite_messages(self.sid, self.messages)
        archive = self.age(session.archive_session(self.sid))
        current = self.age(session.session_file(self.sid))
        preview = maintenance.sweep(remind_days=30)
        self.assertEqual(preview.old_sessions, [self.sid])
        self.assertEqual({x.path for x in preview.candidates}, {self.orphan, archive})
        self.assertTrue(self.orphan.exists() and archive.exists())
        result = maintenance.sweep(apply=True)
        self.assertEqual({x.path for x in result.removed}, {self.orphan, archive})
        self.assertTrue(all(p.exists() for p in (saved, summary, current, referenced)))
        self.assertEqual(maintenance.sweep().candidates, [])

    def test_quota_removes_oldest_first_but_never_touches_fresh_data(self):
        self.age(self.orphan, 4)
        latest = self.age(self.backup(b"latest"), 2)
        fresh = self.age(self.backup(b"fresh"), 0.1)
        result = maintenance.sweep(max_bytes=11, apply=True)
        self.assertEqual([item.path for item in result.removed], [self.orphan])
        maintenance.sweep(max_bytes=0, apply=True)
        self.assertFalse(latest.exists())
        self.assertTrue(fresh.exists())

    def test_pending_or_running_jobs_and_new_owners_are_protected(self):
        done = self.job("b12345678")
        pending = self.job("a12345678", notified=False)
        monitor = self.job("m12345678", pending_events=["watch"])
        self.owner.return_value = True
        self.assertFalse(maintenance.sweep(apply=True).removed)
        self.owner.return_value = False
        maintenance.sweep(apply=True)
        self.assertFalse(done.exists())
        self.assertTrue(pending.exists() and monitor.exists())

    def test_session_busy_or_damaged_index_blocks_cleanup(self):
        with session.session_lock(self.sid):
            self.assertFalse(maintenance.sweep(apply=True).removed)
        (self.fh.dir / "checkpoints.json").write_bytes(b"{")
        self.assertFalse(maintenance.sweep(apply=True).removed)
        self.assertTrue(self.orphan.exists())

    def test_never_remove_a_hard_link_or_user_file(self):
        user = Path("user.txt")
        user.hardlink_to(self.orphan)
        self.assertFalse(maintenance.sweep(apply=True).removed)
        self.assertTrue(user.exists() and self.orphan.exists())
