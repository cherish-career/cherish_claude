"""每个会话一份任务缓存，每条任务保存为独立的 UTF-8 JSON 文件。"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Literal, get_args


TaskStatus = Literal["pending", "in_progress", "completed"]
_TASK_ID = re.compile(r"[1-9][0-9]*")
# 同一进程内，分配编号和写盘一起串行执行。不同进程之间不共享这把锁。
_WRITE_LOCK = Lock()


@dataclass(frozen=True)
class Task:
    id: str
    subject: str
    description: str
    active_form: str | None = None
    status: TaskStatus = "pending"
    blocks: list[str] = field(default_factory=list)
    blocked_by: list[str] = field(default_factory=list)

    def __post_init__(self):
        # dataclass 的类型注解不会自动校验从 JSON 读入的数据。
        if not isinstance(self.id, str) or not _TASK_ID.fullmatch(self.id):
            raise ValueError("任务编号必须是正整数形式的字符串")
        if not isinstance(self.subject, str) or not isinstance(self.description, str):
            raise ValueError("任务标题和描述必须是文本")
        if self.active_form is not None and not isinstance(self.active_form, str):
            raise ValueError("进行中的显示文案必须是文本")
        if self.status not in get_args(TaskStatus):
            raise ValueError("任务状态无效")
        for links in (self.blocks, self.blocked_by):
            if not isinstance(links, list) or not all(isinstance(i, str) for i in links):
                raise ValueError("任务依赖必须是编号列表")


def _data_root() -> Path:
    return Path.home() / ".my-claude-code"


def _atomic_write(path: Path, text: str) -> None:
    """在同一目录写好临时文件后再替换，避免写到一半留下损坏的 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(text)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


class TasksStore:
    """启动或恢复会话时加载一次。任务面板反复调用 list() 时只读取内存。"""

    def __init__(self, session_id: str):
        if not isinstance(session_id, str) or not re.fullmatch(r"[\w-]+", session_id):
            raise ValueError("会话编号必须是单个目录名")
        self.session_id = session_id
        self.dir = _data_root().resolve() / "tasks" / session_id
        if self.dir.resolve() != self.dir:
            raise ValueError("任务目录不能重定向到其他位置")

        self._tasks: dict[str, Task] = {}
        self._highwatermark = self._read_highwatermark()
        for path in self.dir.glob("*.json"):
            if not _TASK_ID.fullmatch(path.stem):
                continue
            # 损坏的文件也保留其编号，以免新建任务时将它覆盖。
            self._highwatermark = max(self._highwatermark, int(path.stem))
            if path.is_symlink():
                continue
            try:
                task = Task(**json.loads(path.read_text(encoding="utf-8")))
            except (OSError, TypeError, ValueError):
                continue
            if task.id == path.stem:
                self._tasks[task.id] = task

    def create(self, subject: str, description: str, active_form: str | None = None) -> str:
        with _WRITE_LOCK:
            # 同一个会话恢复后可能还有旧的写入任务，分配时避开已经落盘的编号。
            next_id = max(self._highwatermark, self._read_highwatermark()) + 1
            while (self.dir / f"{next_id}.json").exists():
                next_id += 1
            task = Task(str(next_id), subject, description, active_form)
            self._write(task)
            self._highwatermark = next_id
            return task.id

    def list(self) -> list[Task]:
        return sorted(self._tasks.values(), key=lambda task: int(task.id))

    def get(self, task_id: str) -> Task | None:
        return self._tasks.get(task_id)

    def snapshot(self) -> list[dict]:
        with _WRITE_LOCK:
            return [asdict(task) for task in self.list()]

    def restore(self, snapshot: list[dict]) -> None:
        tasks = [Task(**row) for row in snapshot]
        graph = {t.id: t for t in tasks}
        if len(tasks) != len(graph):
            raise ValueError("快照包含重复任务")
        with _WRITE_LOCK:
            self._commit(self._validated(graph))

    @staticmethod
    def _validated(graph: dict[str, Task]) -> dict[str, Task]:
        # 两种依赖写法指向同一条有向边。先验证整个图，再一次性发布。
        parents = {k: list(dict.fromkeys(v.blocked_by)) for k, v in graph.items()}
        children = {k: list(dict.fromkeys(v.blocks)) for k, v in graph.items()}
        for links, reverse in ((parents, children), (children, parents)):
            for src, targets in links.items():
                for dst in targets:
                    if dst not in graph:
                        raise ValueError(f"依赖任务 #{dst} 不存在")
                    if src not in reverse[dst]:
                        reverse[dst].append(src)
        counts = {k: len(v) for k, v in parents.items()}
        ready = [k for k in graph if counts[k] == 0]
        for key in ready:
            for other in children[key]:
                counts[other] -= 1
                if counts[other] == 0:
                    ready.append(other)
        if len(ready) != len(graph):
            raise ValueError("任务依赖存在循环")
        checked = {}
        for key, task in graph.items():
            if task.status != "pending" and any(graph[i].status != "completed" for i in parents[key]):
                raise ValueError(f"任务 #{key} 的前置任务尚未完成")
            checked[key] = replace(task, blocks=children[key], blocked_by=parents[key])
        return checked

    def _commit(self, graph: dict[str, Task]) -> None:
        if self.dir.resolve() != self.dir:
            raise ValueError("任务目录发生重定向")
        changed = sorted(k for k in self._tasks.keys() | graph.keys() if graph.get(k) != self._tasks.get(k))
        previous = {}
        for key in changed:
            path = self.dir / f"{key}.json"
            if path.is_symlink():
                raise ValueError("任务路径发生变化")
            old = path.read_text(encoding="utf-8") if path.exists() else None
            cached = self._tasks.get(key)
            if (json.loads(old) if old else None) != (asdict(cached) if cached else None):
                raise ValueError("任务已在其他会话中修改，请重新加载")
            previous[path] = old
        watermark = max(self._highwatermark, self._read_highwatermark(), max(map(int, graph), default=0))
        if self._tasks.keys() - graph.keys():
            _atomic_write(self.dir / ".highwatermark", str(watermark))
        written = []
        try:
            for key in changed:
                path = self.dir / f"{key}.json"
                if key in graph:
                    _atomic_write(path, json.dumps(asdict(graph[key]), ensure_ascii=False, indent=2))
                else:
                    path.unlink()
                written.append(path)
        except OSError:
            for path in reversed(written):
                if previous[path] is None:
                    path.unlink(missing_ok=True)
                else:
                    _atomic_write(path, previous[path])
            raise
        self._tasks = graph
        self._highwatermark = watermark

    def update(self, task_id: str, **fields) -> Task:
        with _WRITE_LOCK:
            task = self._tasks[task_id]
            if fields.keys() & {"id", "blocks", "blocked_by"}:
                raise ValueError("任务编号不可改，依赖关系只能追加")
            for key in ("blocks", "blocked_by"):
                added = fields.pop("add_" + key, None)
                if added:
                    fields[key] = list(dict.fromkeys(getattr(task, key) + added))
            self._commit(self._validated(self._tasks | {task_id: replace(task, **fields)}))
            return self._tasks[task_id]

    def delete(self, task_id: str) -> None:
        with _WRITE_LOCK:
            if task_id not in self._tasks:
                raise KeyError(task_id)
            graph = {
                k: replace(t, blocks=[i for i in t.blocks if i != task_id],
                           blocked_by=[i for i in t.blocked_by if i != task_id])
                for k, t in self._tasks.items() if k != task_id
            }
            self._commit(self._validated(graph))

    def _read_highwatermark(self) -> int:
        path = self.dir / ".highwatermark"
        try:
            if path.is_symlink():
                return 0
            return max(0, int(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return 0

    def _write(self, task: Task) -> None:
        text = json.dumps(asdict(task), ensure_ascii=False, indent=2)
        _atomic_write(self.dir / f"{task.id}.json", text)
        self._tasks[task.id] = task
