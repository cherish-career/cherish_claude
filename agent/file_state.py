"""一个会话一份文件读取记录。只保存读过的片段，版本信息覆盖整份文件。"""
import os
import shutil
from collections import OrderedDict
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock

from pydantic_ai.exceptions import ModelRetry

from workspace_access import long_path

# 一把可重入锁串行化主 Agent、子 Agent 和记忆工具的版本复核与提交。
# 会话自身的 FileHistory 锁只能保护单个会话。
FILE_WRITES = RLock()


def read_versioned(path: str) -> tuple[bytes, tuple[int, bytes]]:
    """从同一个文件句柄读取内容和修改时间，避免误取另一个同名文件的时间。"""
    with open(path, "rb") as f:
        raw = f.read()
        timestamp = os.fstat(f.fileno()).st_mtime_ns
    # 某些编辑器会保留原修改时间，内容摘要可以识别这种变化。
    return raw, (timestamp, sha256(raw).digest())


def save_versioned(path: str, data: bytes, expected: tuple[int, bytes] | None) -> tuple[int, bytes]:
    """新建时禁止覆盖。更新时先写同目录临时文件，提交前再次核对原文件。"""
    with FILE_WRITES:
        return _save_versioned(path, data, expected)


def _save_versioned(path: str, data: bytes, expected: tuple[int, bytes] | None) -> tuple[int, bytes]:
    target = Path(path).resolve()
    if expected is None:
        f = target.open("xb")
        with f:
            opened = os.fstat(f.fileno())
            try:
                f.write(data)
                f.flush()
            except OSError:
                f.close()
                if target.exists() and os.path.samestat(opened, target.stat()):
                    target.unlink()
                raise
    else:
        if not os.access(target, os.W_OK):
            raise PermissionError(path)
        temp = NamedTemporaryFile(dir=target.parent, delete=False)
        try:
            with temp:
                temp.write(data)
            shutil.copymode(target, temp.name)
            _, current = read_versioned(target)
            if current != expected:
                raise ModelRetry(f"{path} 在编辑期间发生变化，请重新 read_file 后再修改")
            os.replace(temp.name, target)
        finally:
            Path(temp.name).unlink(missing_ok=True)
    return target.stat().st_mtime_ns, sha256(data).digest()


def _key(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


@dataclass
class ReadFileState:
    """保存每个文件最近一次读取或写入的快照，不写入会话 JSONL。"""

    _state: OrderedDict[str, dict] = field(default_factory=OrderedDict, repr=False)

    def record(
        self, path: str, content: str, offset: int | None = None, limit: int | None = None,
        *, version: tuple[int, bytes] | None = None, complete: bool = True, start_char: int = 0,
    ) -> None:
        """offset 为 None 表示来自成功写入，下次显式读取仍要返回正文。"""
        if version is None:
            _, version = read_versioned(path)
        key = _key(path)
        self._state[key] = {
            # 仅展开 Windows 短名，让压缩恢复仍能识别链接和目录联接。
            "path": str(long_path(Path(os.path.abspath(path)))),
            "content": content,
            "timestamp": version[0],
            "digest": version[1],
            "offset": offset,
            "limit": limit,
            "complete": complete,
            "start_char": start_char,
        }
        self._state.move_to_end(key)

    def get(self, path: str, *, touch: bool = True) -> dict | None:
        """即使重复读取命中缓存，也要记住最近访问的文件。"""
        key = _key(path)
        record = self._state.get(key)
        if record is not None and touch:
            self._state.move_to_end(key)
        return record

    def forget(self, path: str):
        """对应工具正文被移出请求后，必须重新读取才能编辑。"""
        self._state.pop(_key(path), None)

    def paths(self) -> list[str]:
        """按上次使用时间从旧到新返回绝对路径。"""
        return [record["path"] for record in self._state.values()]

    def include(self, staged: "ReadFileState") -> None:
        """压缩时，只接收实际放进新历史的文件读取记录。"""
        self._state.update(staged._state)

    def stale_paths(self) -> list[str]:
        """只对新发现的改动提醒一次。这里仅查时间，实际编辑前仍会校验内容摘要。"""
        stale = []
        for record in list(self._state.values()):
            path = record["path"]
            try:
                mtime = os.stat(path).st_mtime_ns
            except OSError:
                # 删除或移动使用单独提醒，暂时无法访问仍交给文件工具处理。
                continue
            if mtime == record["timestamp"]:
                record.pop("reminded_mtime", None)
            elif mtime != record.get("reminded_mtime"):
                # 只记录提醒过哪个版本。不能更新 timestamp，否则就等于已经重新读过。
                record["reminded_mtime"] = mtime
                stale.append(path)
        return stale

    def missing_paths(self) -> list[str]:
        """已读文件消失只提醒一次，重新出现后恢复观察。"""
        missing = []
        for record in list(self._state.values()):
            try:
                os.stat(record["path"])
            except FileNotFoundError:
                if not record.get("missing"):
                    record["missing"] = True
                    missing.append(record["path"])
            except OSError:
                continue
            else:
                record.pop("missing", None)
        return missing

    @staticmethod
    def matches(record: dict, version: tuple[int, bytes]) -> bool:
        return (record["timestamp"], record["digest"]) == version
