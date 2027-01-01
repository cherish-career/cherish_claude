"""任务存储的读写、重启、并发与故障测试。所有操作都在临时目录内。"""
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tasks_store import TasksStore


class TasksStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch("tasks_store._data_root", return_value=self.root))
        self.store = TasksStore("demo")

    def test_create_update_reopen_and_session_isolation(self):
        self.assertFalse(self.store.dir.exists())
        self.assertEqual(self.store.list(), [])
        first = self.store.create("检查", "检查需求", active_form="正在检查")
        second = self.store.create("开发", "按要求开发")
        self.assertEqual((first, second), ("1", "2"))
        self.assertEqual(self.store.get(first).status, "pending")
        self.store.create("测试", "验证")
        self.store.update(first, status="in_progress", add_blocks=[second])
        task = self.store.update(first, status="completed", add_blocks=[second, "3", second])
        self.store.update(second, add_blocked_by=[first, first])
        self.assertEqual(task.blocks, ["2", "3"])
        self.assertEqual(self.store.get(second).blocked_by, ["1"])
        self.assertEqual(task.active_form, "正在检查")
        saved = self.root / "tasks" / "demo" / "1.json"
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8")), asdict(task))
        self.assertEqual(TasksStore("demo").list(), self.store.list())
        self.assertEqual(TasksStore("other").list(), [])

    def test_delete_never_reuses_ids_even_after_removing_every_task(self):
        first = self.store.create("a", "")
        second = self.store.create("b", "")
        self.store.delete(second)
        self.store.delete(first)
        self.assertFalse((self.store.dir / "2.json").exists())
        self.assertEqual((self.store.dir / ".highwatermark").read_text(), "2")
        self.assertIsNone(self.store.get(second))
        with self.assertRaises(KeyError):
            self.store.update(first, status="completed")
        with self.assertRaises(KeyError):
            self.store.delete(first)
        self.assertEqual(TasksStore("demo").create("c", ""), "3")

    def test_parallel_creates_and_cached_numeric_order(self):
        again = TasksStore("demo")
        stores = [self.store, again] * 6
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(lambda s: s.create("并发创建", ""), stores))
        self.assertEqual(len(set(ids)), 12)
        restored = TasksStore("demo")
        with patch.object(Path, "read_text", side_effect=AssertionError("不应重新读取文件")):
            self.assertEqual([t.id for t in restored.list()], [str(i) for i in range(1, 13)])
            self.assertEqual(restored.get("10").subject, "并发创建")

    def test_failed_writes_preserve_cache_and_original_file(self):
        with patch("tasks_store.os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.store.create("失败", "")
        self.assertEqual(self.store.list(), [])
        task_id = self.store.create("原任务", "")
        task = self.store.get(task_id)
        with patch("tasks_store.os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.store.update(task_id, status="completed")
            with self.assertRaises(PermissionError):
                self.store.delete(task_id)
        self.assertEqual(self.store.list(), [task])
        self.assertEqual(TasksStore("demo").list(), [task])
        self.assertEqual([p.name for p in self.store.dir.iterdir()], ["1.json"])

    def test_corrupt_records_are_skipped_and_not_overwritten(self):
        self.store.create("正常", "")
        record = asdict(self.store.get("1"))
        for i, changes in enumerate((
            {"id": "../2"}, {"id": "9"}, {"status": "deleted"}, {"subject": 42}, {"blocks": "1"},
        ), start=2):
            data = record | {"id": str(i)} | changes
            (self.store.dir / f"{i}.json").write_text(json.dumps(data), encoding="utf-8")
        (self.store.dir / "7.json").write_bytes(b"{")
        (self.store.dir / "8.json").write_bytes(b"\xff")
        (self.store.dir / ".highwatermark").write_bytes(b"invalid")
        restored = TasksStore("demo")
        self.assertEqual(restored.list(), self.store.list())
        self.assertEqual(restored.create("新任务", ""), "9")
        self.assertEqual((self.store.dir / "8.json").read_bytes(), b"\xff")

    def test_paths_and_status_must_be_valid(self):
        for name in ("", "..", "../demo", r"..\demo", "/tmp", "C:demo"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                TasksStore(name)
        task_id = self.store.create("任务", "内容")
        with self.assertRaises(ValueError):
            self.store.update(task_id, id="../outside")
        with self.assertRaises(ValueError):
            self.store.update(task_id, status="deleted")
        self.assertEqual(self.store.get(task_id).status, "pending")

    def test_graph_and_snapshot(self):
        a, b, c = [self.store.create(name, "") for name in "abc"]
        self.store.update(b, add_blocked_by=[a], add_blocks=[c])
        self.assertEqual(self.store.get(a).blocks, [b])
        self.assertEqual(self.store.get(c).blocked_by, [b])
        snap = self.store.snapshot()
        for k, opts in ((c, {"add_blocks": [a]}), (a, {"add_blocks": [a]}),
                        (a, {"add_blocks": ["77"]}), (b, {"status": "in_progress"}),
                        (c, {"status": "completed"})):
            with self.assertRaises(ValueError):
                self.store.update(k, **opts)
        self.assertEqual(self.store.snapshot(), snap)
        self.store.delete(b)
        self.assertEqual(self.store.get(a).blocks, [])
        self.assertEqual(self.store.get(c).blocked_by, [])
        self.store.restore(snap)
        self.assertEqual(TasksStore("demo").snapshot(), snap)
        self.store.update(a, status="completed")
        self.store.update(b, status="in_progress")

    def test_second_write_failure_rolls_back_graph(self):
        import tasks_store
        a, b = [self.store.create(name, "") for name in "ab"]
        original = tasks_store._atomic_write

        def fail_second(path, text):
            if path.stem == b:
                raise PermissionError
            original(path, text)

        before = self.store.snapshot()
        with patch("tasks_store._atomic_write", side_effect=fail_second), self.assertRaises(PermissionError):
            self.store.update(a, add_blocks=[b])
        self.assertEqual(TasksStore("demo").snapshot(), before)
