"""受限大小的任务日志和单任务状态文件。这里只记录结果，不恢复进程句柄。"""
import json
import os
import re
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

from privacy import redact
from settings import env_int


_JOB_FILE = re.compile(r"([abm][a-z0-9]{8})\.job\.json")
_BEGIN_KEY = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----")
_END_KEY = re.compile(r"-----END [^-]*PRIVATE KEY-----")


class JobLog:
    """每行先脱敏再落盘。轮转时保留固定数量旧文件，不对已存在的链接追加。"""

    def __init__(self, path: Path):
        self.path = path
        self.max_bytes = env_int("JOB_LOG_BYTES", 4 * 1024 * 1024, 128)
        self.backups = min(env_int("JOB_LOG_BACKUPS", 2), 20)
        self._private = False
        self._file = path.open("xb")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._file.close()

    def _rotate(self):
        self.close()
        for index in range(self.backups, 0, -1):
            source = self.path if index == 1 else self.path.with_suffix(f".log.{index - 1}")
            if source.exists():
                os.replace(source, self.path.with_suffix(f".log.{index}"))
        self._file = self.path.open("xb")

    def _clean(self, text: str) -> str:
        # PEM 正文可跨多个管道事件，单独一行无法判断它属于私钥。
        if self._private:
            self._private = not _END_KEY.search(text)
            return "[REDACTED]\n"
        if _BEGIN_KEY.search(text):
            self._private = not _END_KEY.search(text)
        return redact(text)

    def write(self, text: str) -> str:
        clean = self._clean(text)
        data = clean.encode("utf-8", errors="replace")
        if len(data) > self.max_bytes:
            marker = "\n[单条日志过长，已截断]\n".encode()
            prefix = data[:self.max_bytes - len(marker)].decode("utf-8", "ignore")
            data = prefix.encode() + marker
        if self._file.tell() + len(data) > self.max_bytes:
            self._rotate()
        self._file.write(data)
        self._file.flush()
        return clean


def save_job(path: Path, record: dict) -> None:
    """单任务独立写入。临时文件和正式文件放同一目录，意外退出时仍可读上一版。"""
    temp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(json.dumps(record, ensure_ascii=False).encode())
        os.replace(temp.name, path.with_suffix(".job.json"))
    finally:
        Path(temp.name).unlink(missing_ok=True)


def _active(pid: int) -> bool:
    """跳过其他终端仍在运行的任务。即使 PID 复用，也绝不对磁盘里的 PID 执行终止。"""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except ProcessLookupError:
            return False
    return windows_process_active(pid)


def windows_process_active(pid: int, wait_ms: int = 0) -> bool:
    """进程退出后句柄仍可能有效。检查退出信号，无法查询时保守视为存活。"""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER 表示 PID 不存在。
    try:
        return kernel.WaitForSingleObject(handle, wait_ms) != 0  # WAIT_OBJECT_0 表示已退出。
    finally:
        kernel.CloseHandle(handle)


def load_jobs(directory: Path):
    """只信任规范的本会话文件名。损坏的单个状态文件不阻止恢复其他任务。"""
    for path in sorted(directory.glob("*.job.json"), key=lambda p: p.name):
        try:
            match = _JOB_FILE.fullmatch(path.name)
            if not match:
                continue
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 2 ** 20:
                continue
            record = json.loads(path.read_bytes())
            if not isinstance(record, dict):
                continue
            if record.get("status") == "running" and _active(int(record.get("owner", 0))):
                continue
            job_id = match[1]
            yield job_id, directory / f"{job_id}.log", record
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            continue
