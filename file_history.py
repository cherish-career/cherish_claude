"""会话级文件检查点。检查点记录版本号，文件正文按内容保存，缺失和空文件分开表示。"""
import difflib
import json
import math
import re
import stat
import time
from collections.abc import Callable
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from functools import wraps
from hashlib import sha256
from itertools import groupby
from pathlib import Path
from threading import RLock

import session


@dataclass
class Checkpoint:
    # 下标只在所属的那一段历史内有效。未绑定存档时指向当前会话。
    history_index: int
    prompt: str
    timestamp: float
    backups: dict[str, int] = field(default_factory=dict)
    archive_name: str | None = None
    archive_digest: str | None = None
    tasks: list[dict] | None = None
    review: dict | None = None


@dataclass
class FileChange:
    path: str
    action: str
    insertions: int
    deletions: int
    conflict: bool = False
    # 两次预览即使行数相同，文件内容也可能已经变化。
    current_digest: str | None = field(default=None, repr=False)


def _digest(data: bytes | None) -> str | None:
    return None if data is None else sha256(data).hexdigest()


def _count_diff(before: bytes | None, after: bytes | None) -> tuple[int, int]:
    old = (before or b"").splitlines()
    new = (after or b"").splitlines()
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    unchanged = sum(block.size for block in matcher.get_matching_blocks())
    return len(new) - unchanged, len(old) - unchanged


def _locked(method):
    """多个 Agent 的同步文件工具可在不同工作线程中执行，共享一把会话锁。"""
    @wraps(method)
    def guarded(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return guarded


class FileHistory:
    def __init__(self, session_id: str):
        self._lock = RLock()
        self.session_id = session_id
        self.dir = session.project_dir() / "file-history" / session_id
        self.checkpoints: list[Checkpoint] = []
        # 第 i 个元素对应版本 i+1。None 表示该版本还没有这个文件。
        self.versions: dict[str, list[str | None]] = {}
        # 仅在工具成功写入或成功回退时更新。新建检查点不能把外部修改当成自己的写入。
        self.expected: dict[str, str | None] = {}
        # 重读并编辑过用户手改的文件后，可以回到这次手改，但不能跨过它。
        self.external_versions: dict[str, int] = {}
        self._saved_digest: str | None = None
        self._load()

    def __deepcopy__(self, memo):
        # 会话快照仍指向同一份磁盘记录。复制版本数据，保留共享的线程锁。
        with self._lock:
            clone = type(self).__new__(type(self))
            memo[id(self)] = clone
            memo[id(self._lock)] = self._lock
            clone.__dict__ = deepcopy(self.__dict__, memo)
            return clone

    def _internal(self, path: Path) -> bool:
        return path.is_relative_to(self.dir.parent.parent) or path.is_relative_to(
            Path.home() / ".my-claude-code" / "tasks"
        )

    @staticmethod
    def _current(path: str) -> bytes | None:
        target = Path(path)
        if not target.is_absolute() or target.resolve() != target:
            raise ValueError("跟踪路径已重定向")
        try:
            info = target.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("跟踪路径已不是普通文件")
        return target.read_bytes()

    def _backup(self, data: bytes | None) -> str | None:
        """相同内容只存一份。用摘要作为备份名，恢复前再校验。"""
        name = _digest(data)
        if name is not None:
            self.dir.mkdir(parents=True, exist_ok=True)
            path = self.dir / name
            if not path.exists():
                session.atomic_write(path, data)
            elif path.is_symlink() or path.read_bytes() != data:
                raise ValueError("备份内容损坏")
        return name

    @contextmanager
    def track_edit(self, path: str, data: bytes):
        """在真正写入前备份 v1。工具失败时撤销此次登记，避免以后误删同名文件。"""
        # 锁要跨过 yield，覆盖备份、版本复核、落盘和失败回滚。
        with self._lock, self._track_edit(path, data):
            yield

    @contextmanager
    def _track_edit(self, path: str, data: bytes):
        target = Path(path).resolve()
        if self._internal(target):
            yield
            return
        key = str(target)
        first = key not in self.versions
        old = self.expected.get(key)
        previous_barrier = self.external_versions.get(key)
        current = self._current(key)
        if first:
            self.versions[key] = [self._backup(current)]
        elif _digest(current) != old:
            versions = self.versions[key]
            if _digest(current) != versions[-1]:
                versions.append(self._backup(current))
            self.external_versions[key] = len(versions)
        self.expected[key] = _digest(data)
        try:
            self._save()
            yield
        except BaseException:
            if previous_barrier is None:
                self.external_versions.pop(key, None)
            else:
                self.external_versions[key] = previous_barrier
            if first:
                del self.versions[key], self.expected[key]
            else:
                self.expected[key] = old
            self._save()
            raise

    @_locked
    def make_checkpoint(
        self, history_index: int, prompt: str, *, tasks: list[dict] | None = None, review: dict | None = None,
    ) -> None:
        """每条普通输入建一个检查点，内容变化时才增加版本。"""
        backups = {}
        for path, versions in self.versions.items():
            try:
                data = self._current(path)
            except (OSError, ValueError):
                # 文件损坏或被替换时仍允许继续对话，代码回退会再次检查。
                backups[path] = len(versions)
                continue
            if _digest(data) != versions[-1]:
                versions.append(self._backup(data))
            backups[path] = len(versions)
        self.checkpoints.append(Checkpoint(
            history_index, prompt, time.time(), backups, tasks=tasks, review=review,
        ))
        try:
            self._save()
        except (OSError, ValueError):
            self.checkpoints.pop()
            raise

    def _content_at(self, cp: Checkpoint, path: str) -> bytes | None:
        # 文件在检查点之后才第一次被编辑时，v1 就是这次编辑前的内容。
        version = cp.backups.get(path, 1)
        name = self.versions[path][version - 1]
        if name is None:
            return None
        backup = self.dir / name
        if not stat.S_ISREG(backup.lstat().st_mode):
            raise ValueError("备份路径已变化")
        data = backup.read_bytes()
        if _digest(data) != name:
            raise ValueError("文件备份校验失败")
        return data

    @_locked
    def turn_stats(self, cp: Checkpoint) -> list[FileChange]:
        """第一层菜单展示这一轮的变化，即两个相邻检查点之间的差异。"""
        index = self.checkpoints.index(cp) + 1
        nxt = self.checkpoints[index] if index < len(self.checkpoints) else None
        changes = []
        for path in self.versions:
            before = self._content_at(cp, path)
            after = self._content_at(nxt, path) if nxt else self._current(path)
            if before != after:
                action = "create" if before is None else "delete" if after is None else "edit"
                changes.append(FileChange(path, action, *_count_diff(before, after)))
        return changes

    @_locked
    def diff_stats(self, cp: Checkpoint) -> list[FileChange]:
        """第二层菜单展示从现在恢复到所选检查点的累计差异。"""
        plan = []
        for path in self.versions:
            target = self._content_at(cp, path)
            current = self._current(path)
            if current != target:
                digest = _digest(current)
                crosses_external_change = cp.backups.get(path, 1) < self.external_versions.get(path, 1)
                plan.append(FileChange(
                    path, "delete" if target is None else "restore", *_count_diff(current, target),
                    conflict=crosses_external_change or digest != self.expected[path], current_digest=digest,
                ))
        return plan

    def _restore(self, path: str, data: bytes | None, expected: str | None) -> None:
        """执行前再核对当前内容，保护在确认菜单停留期间被修改的文件。"""
        target = Path(path)
        if self._internal(target) or _digest(self._current(path)) != expected:
            raise ValueError("文件状态已变化")
        if data is None:
            target.unlink()
        elif expected is None:
            with target.open("xb") as f:
                f.write(data)
        else:
            session.atomic_write(target, data)

    @_locked
    def rewind_files(
        self, cp: Checkpoint, preview: list[FileChange] | None = None,
        *, finish: Callable[[], None] | None = None,
    ) -> list[FileChange]:
        """先执行已确认的文件计划，同时回退对话时由 finish 提交历史和检查点。"""
        plan = self.diff_stats(cp)
        if (preview is not None and plan != preview) or any(c.conflict for c in plan):
            raise ValueError("文件有外部改动，请重新检查")
        applied = []
        try:
            for change in plan:
                path = change.path
                current = self._current(path)
                target = self._content_at(cp, path)
                self._restore(path, target, change.current_digest)
                applied.append((path, current))
                self.expected[path] = _digest(target)
            if finish is not None:
                finish()
            elif applied:
                self._save()
        except (OSError, ValueError):
            # 中途写入失败时，尽量恢复已处理的文件，同样不覆盖新的外部修改。
            for path, before in reversed(applied):
                self._restore(path, before, self.expected[path])
                self.expected[path] = _digest(before)
            raise
        return plan

    @_locked
    def bind_archive(self, archive_name: str, archive_digest: str) -> int:
        """压缩只绑定当前这段提问。更早的回退点继续引用原存档。"""
        count = sum(cp.archive_name is None for cp in self.checkpoints)
        if count:
            self._replace_checkpoints([
                replace(cp, archive_name=archive_name, archive_digest=archive_digest)
                if cp.archive_name is None else cp
                for cp in self.checkpoints
            ])
        return count

    @_locked
    def drop_from(self, cp: Checkpoint) -> None:
        """丢弃所选提问及后续分支。目标存档里更早的提问已回到当前历史。"""
        kept = self.checkpoints[:self.checkpoints.index(cp)]
        if cp.archive_name is not None:
            kept = [
                replace(item, archive_name=None, archive_digest=None)
                if item.archive_name == cp.archive_name else item
                for item in kept
            ]
        self._replace_checkpoints(kept)

    def _replace_checkpoints(self, checkpoints: list[Checkpoint]) -> None:
        self._validate_checkpoints(checkpoints)
        previous = self.checkpoints
        self.checkpoints = checkpoints
        try:
            self._save()
        except (OSError, ValueError):
            self.checkpoints = previous
            raise

    def _save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        data = {
            "checkpoints": [asdict(cp) for cp in self.checkpoints],
            "versions": self.versions,
            "expected": self.expected,
            "external_versions": self.external_versions,
        }
        raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        path = self.dir / "checkpoints.json"
        with session.session_lock(self.session_id, "checkpoints"):
            session._check_regular(path)
            previous = path.read_bytes() if path.exists() else None
            if _digest(previous) != self._saved_digest:
                raise ValueError("检查点已被其他进程更改，请重新恢复会话")
            session.atomic_write(path, raw)
            self._saved_digest = _digest(raw)

    def _load(self) -> None:
        path = self.dir / "checkpoints.json"
        if not path.exists():
            return
        try:
            session._check_regular(path)
            raw = path.read_bytes()
            self._saved_digest = _digest(raw)
            data = json.loads(raw)
            self.checkpoints = [Checkpoint(**cp) for cp in data["checkpoints"]]
            self.versions = data["versions"]
            self.expected = data["expected"]
            self.external_versions = data.get("external_versions", {})
            if self.versions.keys() != self.expected.keys():
                raise ValueError("缺少文件状态")
            for key, names in self.versions.items():
                if not Path(key).is_absolute() or not names or not isinstance(names, list):
                    raise ValueError("无效的文件版本")
                for name in [*names, self.expected[key]]:
                    if name is not None and (len(name) != 64 or bytes.fromhex(name).hex() != name):
                        raise ValueError("无效的备份名")
            self._validate_versions(self.external_versions)
            self._validate_checkpoints(self.checkpoints)
        except (KeyError, TypeError, AttributeError, OverflowError) as exc:
            raise ValueError("检查点元数据损坏") from exc

    def _validate_checkpoints(self, checkpoints: list[Checkpoint]) -> None:
        """按存档分段校验。这里只读元数据，缺少旧存档也能恢复会话和代码。"""
        seen = set()
        for name, segment in groupby(checkpoints, key=lambda cp: cp.archive_name):
            if name is not None:
                session.validate_archive_name(self.session_id, name)
            if name in seen or None in seen:
                raise ValueError("回退点的存档顺序无效")
            seen.add(name)
            previous = 0
            digest = None
            for cp in segment:
                if name is not None and digest is None:
                    digest = cp.archive_digest
                    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                        raise ValueError("无效的存档校验值")
                if (
                    cp.archive_digest != digest or not isinstance(cp.prompt, str)
                    or type(cp.history_index) is not int or cp.history_index < previous
                    or not math.isfinite(cp.timestamp)
                    or cp.tasks is not None and (
                        not isinstance(cp.tasks, list) or not all(isinstance(task, dict) for task in cp.tasks)
                    )
                    or cp.review is not None and not isinstance(cp.review, dict)
                ):
                    raise ValueError("无效的对话检查点")
                previous = cp.history_index
                self._validate_versions(cp.backups)

    def _validate_versions(self, mapping: dict[str, int]) -> None:
        for key, version in mapping.items():
            if type(version) is not int or not 1 <= version <= len(self.versions[key]):
                raise ValueError("无效的版本号")
