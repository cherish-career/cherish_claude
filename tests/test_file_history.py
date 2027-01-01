"""直接在临时目录验证检查点的版本、执行计划和冲突保护。"""
import json
import os
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import session
from file_history import FileHistory


ARCHIVE_A = ("demo-20261231-120000-aaaaaaaaaaaa.jsonl", "a" * 64)
ARCHIVE_B = ("demo-20261231-120001-bbbbbbbbbbbb.jsonl", "b" * 64)


class FileHistoryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "projects"))
        self.fh = FileHistory("demo")
        self.config = Path.cwd() / "配置.py"
        self.note = Path.cwd() / "notes.txt"
        self.original = b"\xef\xbb\xbfPORT = 8000\r\n"
        self.config.write_bytes(self.original)

    def write(self, path, data):
        with self.fh.track_edit(str(path), data):
            path.write_bytes(data)

    def checkpoint(self, index):
        self.fh.make_checkpoint(index, f"第 {index} 轮")
        return self.fh.checkpoints[-1]

    def test_legacy_checkpoint_can_be_bound_once(self):
        self.checkpoint(0)
        path = self.fh.dir / "checkpoints.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for key in ("archive_name", "archive_digest"):
            data["checkpoints"][0].pop(key, None)
        path.write_text(json.dumps(data), encoding="utf-8")

        loaded = FileHistory("demo")
        cp, = loaded.checkpoints
        self.assertEqual((cp.archive_name, cp.archive_digest), (None, None))
        self.assertEqual(loaded.bind_archive(*ARCHIVE_A), 1)
        self.assertEqual(loaded.bind_archive(*ARCHIVE_B), 0)
        cp, = FileHistory("demo").checkpoints
        self.assertEqual((cp.archive_name, cp.archive_digest), ARCHIVE_A)

    def test_indices_restart_in_each_archive_and_rewind_reopens_one_segment(self):
        self.checkpoint(0)
        self.checkpoint(6)
        self.assertEqual(self.fh.bind_archive(*ARCHIVE_A), 2)
        self.checkpoint(2)
        self.checkpoint(2)  # 上一轮被打断，消息数量没有增加。
        self.checkpoint(4)
        self.assertEqual(self.fh.bind_archive(*ARCHIVE_B), 3)
        self.checkpoint(2)

        loaded = FileHistory("demo")
        self.assertEqual(
            [cp.history_index for cp in loaded.checkpoints], [0, 6, 2, 2, 4, 2]
        )
        loaded.drop_from(loaded.checkpoints[4])
        remaining = FileHistory("demo").checkpoints
        self.assertEqual(
            [(cp.archive_name, cp.archive_digest) for cp in remaining],
            [ARCHIVE_A, ARCHIVE_A, (None, None), (None, None)],
        )

    def test_invalid_archive_metadata_rejected_on_resume(self):
        self.checkpoint(4)
        self.checkpoint(6)
        self.fh.bind_archive(*ARCHIVE_A)
        self.checkpoint(8)
        self.fh.bind_archive(*ARCHIVE_B)
        self.checkpoint(10)
        path = self.fh.dir / "checkpoints.json"
        raw = path.read_bytes()
        invalid = [
            (1, {"history_index": 2}),  # 同一段内下标不能倒退。
            (2, {"archive_name": 1}),
            (2, {"archive_name": None}),
            (2, {"archive_digest": 1}),
            (2, {"archive_digest": None}),
            (2, {"archive_digest": "x" * 64}),
            (1, {"archive_digest": ARCHIVE_B[1]}),  # 同一存档的摘要不一致。
            (1, {"archive_name": None, "archive_digest": None}),  # 活动段必须在最后。
            (3, {"archive_name": ARCHIVE_A[0], "archive_digest": ARCHIVE_A[1]}),
        ]
        for index, changes in invalid:
            with self.subTest(index=index, changes=changes):
                data = json.loads(raw)
                data["checkpoints"][index].update(changes)
                path.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaises(ValueError):
                    FileHistory("demo")

    def test_failed_bind_or_rewind_preserves_original_checkpoints(self):
        self.checkpoint(0)
        self.checkpoint(4)
        before = FileHistory("demo").checkpoints
        with patch.object(self.fh, "_save", side_effect=OSError):
            with self.assertRaises(OSError):
                self.fh.bind_archive(*ARCHIVE_A)
        self.assertEqual(self.fh.checkpoints, before)
        self.assertEqual(FileHistory("demo").checkpoints, before)

        self.fh.bind_archive(*ARCHIVE_A)
        self.checkpoint(2)
        before = FileHistory("demo").checkpoints
        with patch.object(self.fh, "_save", side_effect=OSError):
            with self.assertRaises(OSError):
                self.fh.drop_from(self.fh.checkpoints[1])
        self.assertEqual(self.fh.checkpoints, before)
        self.assertEqual(FileHistory("demo").checkpoints, before)

    def test_versions_changes_and_reload(self):
        first = self.checkpoint(0)
        self.write(self.config, b"PORT = 9000\r\n")
        self.write(self.note, b"")
        second = self.checkpoint(4)
        self.checkpoint(6)
        self.write(self.note, b"hello\nworld")
        self.assertEqual(first.backups, {})
        self.assertEqual(second.backups, {str(self.config): 2, str(self.note): 2})
        self.assertIsNone(self.fh.versions[str(self.note)][0])
        self.assertEqual(len(self.fh.versions[str(self.note)]), 2)
        self.assertEqual([c.action for c in self.fh.turn_stats(first)], ["edit", "create"])
        self.assertEqual(self.fh.turn_stats(second), [])
        change, = self.fh.diff_stats(second)
        self.assertEqual((change.action, change.insertions, change.deletions), ("restore", 0, 2))

        loaded = FileHistory("demo")
        loaded.rewind_files(second)
        self.assertEqual(self.note.read_bytes(), b"")
        loaded.rewind_files(first)
        self.assertEqual(self.config.read_bytes(), self.original)
        self.assertFalse(self.note.exists())
        self.assertEqual(FileHistory("demo").diff_stats(first), [])
        self.assertEqual(FileHistory("different").checkpoints, [])

    def test_failed_first_write_does_not_track_later_creation(self):
        cp = self.checkpoint(0)
        with self.assertRaises(PermissionError):
            with self.fh.track_edit(str(self.note), b"test"):
                raise PermissionError
        self.note.write_bytes(b"test")
        loaded = FileHistory("demo")
        self.assertFalse(loaded.versions)
        self.assertEqual(loaded.rewind_files(cp), [])
        self.assertEqual(self.note.read_bytes(), b"test")

    def test_external_changes_stay_protected_across_checkpoints_and_edits(self):
        first = self.checkpoint(0)
        self.write(self.note, b"first")
        self.note.write_bytes(b"human")
        second = self.checkpoint(4)
        self.assertTrue(FileHistory("demo").diff_stats(first)[0].conflict)
        self.write(self.note, b"human + agent")
        loaded = FileHistory("demo")
        with self.assertRaises(ValueError):
            loaded.rewind_files(first)
        self.assertEqual(self.note.read_bytes(), b"human + agent")
        loaded.rewind_files(second)
        self.assertEqual(self.note.read_bytes(), b"human")

    def test_changed_or_missing_backup_prevents_all_operations(self):
        cp = self.checkpoint(0)
        self.write(self.note, b"new")
        self.write(self.config, b"updated")
        backup = self.fh.dir / self.fh.versions[str(self.config)][0]
        backup.write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            self.fh.rewind_files(cp)
        backup.unlink()
        with self.assertRaises(FileNotFoundError):
            self.fh.rewind_files(cp)
        self.assertEqual(self.note.read_bytes(), b"new")
        self.assertEqual(self.config.read_bytes(), b"updated")

    def test_rollback_on_failed_second_file_or_chat(self):
        cp = self.checkpoint(0)
        self.write(self.note, b"new")
        self.write(self.config, b"updated")
        plan = self.fh.diff_stats(cp)
        with patch("session.atomic_write", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.fh.rewind_files(cp, plan)
        self.assertEqual(self.note.read_bytes(), b"new")
        self.assertEqual(self.fh.diff_stats(cp), plan)

        def fail_chat():
            self.assertFalse(self.note.exists())
            self.assertEqual(self.config.read_bytes(), self.original)
            raise OSError

        with self.assertRaises(OSError):
            self.fh.rewind_files(cp, plan, finish=fail_chat)
        self.assertEqual(self.note.read_bytes(), b"new")
        self.assertEqual(self.config.read_bytes(), b"updated")
        self.assertEqual(FileHistory("demo").diff_stats(cp), plan)

    def test_invalid_backup_name_or_version_is_rejected_on_resume(self):
        self.checkpoint(0)
        self.write(self.config, b"updated")
        self.checkpoint(2)
        path = self.fh.dir / "checkpoints.json"
        raw = path.read_text(encoding="utf-8")
        for version in (0, 3, 1.5, "1"):
            data = json.loads(raw)
            data["checkpoints"][1]["backups"][str(self.config)] = version
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ValueError):
                FileHistory("demo")
        data = json.loads(raw)
        data["versions"][str(self.config)][0] = "../../other.txt"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValueError):
            FileHistory("demo")

    def test_redirected_parent_does_not_restore_into_another_directory(self):
        folder = Path.cwd() / "source"
        elsewhere = Path.cwd() / "unrelated"
        folder.mkdir()
        elsewhere.mkdir()
        cp = self.checkpoint(0)
        self.write(folder / "demo", b"new")
        (elsewhere / "demo").write_bytes(b"new")
        folder.rename("moved")
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(elsewhere), str(folder))
        else:
            folder.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.fh.rewind_files(cp)
        self.assertEqual((elsewhere / "demo").read_bytes(), b"new")
