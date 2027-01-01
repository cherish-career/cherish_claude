"""每个会话一份任务缓存，每条任务保存为独立的 UTF-8 JSON 文件。"""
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

    def update(self, task_id: str, **fields) -> Task:
        with _WRITE_LOCK:
            task = self._tasks[task_id]
            if fields.keys() & {"id", "blocks", "blocked_by"}:
                raise ValueError("任务编号不可改，依赖关系只能追加")
            # 依赖关系按传入顺序追加去重，保留已有依赖。
            for key in ("blocks", "blocked_by"):
                added = fields.pop("add_" + key, None)
                if added:
                    fields[key] = list(dict.fromkeys(getattr(task, key) + added))
            updated = replace(task, **fields)
            self._write(updated)
            return updated

    def delete(self, task_id: str) -> None:
        with _WRITE_LOCK:
            task = self._tasks[task_id]
            # 删除后仅靠剩余的 JSON 文件无法推算历史最大编号，先保存这个数。
            watermark = max(self._highwatermark, self._read_highwatermark())
            _atomic_write(self.dir / ".highwatermark", str(watermark))
            (self.dir / f"{task.id}.json").unlink()
            del self._tasks[task_id]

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
