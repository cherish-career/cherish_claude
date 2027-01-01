"""当前项目存储维护。默认只预览，--apply 才清理未引用的备份和已消费日志。"""
import argparse
import json
import re
import stat
import time
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, field
from hashlib import file_digest
from pathlib import Path

import background_jobs
import job_storage
import session
from file_history import FileHistory


DAY = 86400
MB = 1024 * 1024


@dataclass(frozen=True)
class Record:
    sid: str
    kind: str
    path: Path
    size: int
    mtime_ns: int
    identity: tuple[int, int]


@dataclass
class Report:
    candidates: list[Record] = field(default_factory=list)
    removed: list[Record] = field(default_factory=list)
    old_sessions: list[str] = field(default_factory=list)
    protected: set[str] = field(default_factory=set)


def _regular(sid: str, kind: str, path: Path) -> Record:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or path.resolve() != path.absolute()):
        raise ValueError("不能处理链接、特殊文件或重定向路径")
    return Record(sid, kind, path, info.st_size, info.st_mtime_ns, (info.st_dev, info.st_ino))


def _check_directory(directory: Path) -> None:
    if directory.resolve() != directory.absolute():
        raise ValueError("目录已重定向")


def _references(path: Path, pattern: re.Pattern) -> set[str]:
    """活跃会话和压缩摘要可能还需从上一次的完整会话中读取内容。"""
    result = set()
    last = None
    with path.open("rb") as stream:
        for line in stream:
            if not line.strip():
                continue
            item = json.loads(line)
            if not isinstance(item, dict) or item.get("kind") not in {"request", "response"}:
                raise ValueError("历史格式未知")
            last = item["kind"]
            result.update(pattern.findall(line.decode("utf-8")))
    if last != "response":
        raise ValueError("历史缺少结尾")
    return result


def _history_records(sid: str, current: Path) -> list[Record]:
    project = current.parent
    folder = project / "file-history" / sid
    _check_directory(folder)
    index = folder / "checkpoints.json"
    if not index.exists():
        return []  # 没有可靠索引时不能判断哪些文件可以清理。
    _regular(sid, "索引", index)
    history = FileHistory(sid)
    protected = {name for versions in history.versions.values() for name in versions}
    protected.update(history.expected.values())
    items = []
    for file in folder.iterdir():
        if re.fullmatch(r"[0-9a-f]{64}", file.name) and file.name not in protected:
            record = _regular(sid, "文件备份", file)
            with file.open("rb") as stream:
                if file_digest(stream, "sha256").hexdigest() != file.name:
                    raise ValueError("备份校验失败")
            items.append(record)

    archives = project / "compact-history"
    _check_directory(archives)
    pattern = re.compile(rf"{re.escape(sid)}-\d{{8}}-\d{{6}}-[a-f0-9]{{12}}\.jsonl")
    names = {cp.archive_name for cp in history.checkpoints if cp.archive_name}
    names.update(_references(current, pattern))
    found = []
    for file in archives.glob(f"{sid}-*.jsonl"):
        if pattern.fullmatch(file.name):
            found.append(_regular(sid, "压缩存档", file))
            # 即使父存档本轮也过期，仍保留它引用的子存档，下一次扫描再重新决定。
            names.update(_references(file, pattern))
    items.extend(item for item in found if item.path.name not in names)
    return items


def _job_records(sid: str) -> list[Record]:
    directory = background_jobs.JOBS_ROOT / sid
    _check_directory(directory)
    jobs = list(job_storage.load_jobs(directory))
    if len(jobs) != len(list(directory.glob("*.job.json"))):
        raise ValueError("有正在运行的任务或不可读取的任务记录")
    items = []
    for job_id, log, data in jobs:
        owner = data.get("owner")
        if (type(owner) is not int or owner <= 0 or job_storage._active(owner)
                or data.get("status") not in {"failed", "completed", "killed"}):
            raise ValueError("会话中仍有活跃任务或状态不明")
        if data.get("pending_events") != [] or data.get("dropped") != 0:
            continue
        if not job_id.startswith("m") and data.get("background") is not False and data.get("notified") is not True:
            continue
        # 只删日志，不删任务完成状态或通知凭据，便于恢复会话时核对记录。
        for path in directory.glob(f"{job_id}.log*"):
            if re.fullmatch(rf"{job_id}\.log(?:\.\d{{1,2}})?", path.name):
                items.append(_regular(sid, "任务日志", path))
        if job_id.startswith("a"):
            child = directory / job_id
            _check_directory(child)
            for path in child.glob("*.log*"):
                if re.fullmatch(r"[bm][a-z0-9]{8}\.log(?:\.\d{1,2})?", path.name):
                    items.append(_regular(sid, "子任务日志", path))
    return items


def _inspect(sid: str, report: Report, apply: list[Record] | None = None):
    """清理前在锁内重新解析引用和任务状态，锁冲突或索引损坏均跳过整个会话。"""
    try:
        with ExitStack() as locks:
            current = session.session_file(sid)
            for kind in ("turn", "write"):
                # 预览不为旧会话创建锁文件。实际操作时总是持锁。
                if apply is not None or session.auxiliary_path(sid, f"locks-{kind}").exists():
                    locks.enter_context(session.session_lock(sid, kind))
            if session.auxiliary_path(sid, "recovery").exists():
                raise ValueError("会话有尚未恢复的内容")
            active = _regular(sid, "会话", current)
            records = _job_records(sid) + _history_records(sid, current)
            if apply is not None:
                allowed = set(records)
                for item in apply:
                    if item in allowed and item == _regular(sid, item.kind, item.path):
                        item.path.unlink()
                        report.removed.append(item)
            return active, records
    except (OSError, ValueError, TypeError, RecursionError, OverflowError, RuntimeError):
        report.protected.add(sid)
        return None, []


def sweep(*, days=30, max_bytes=512 * MB, apply=False, remind_days=0, now=None) -> Report:
    """只在当前项目中运行。容量策略只作用于可清理项，最少保留一天。"""
    if days < 1 or max_bytes < 0 or remind_days < 0:
        raise ValueError("保留天数至少为 1，容量和提醒天数不能为负数")
    now = time.time() if now is None else now
    report = Report()
    project = session.project_dir()
    _check_directory(project)
    available = []
    for file in sorted(project.glob("*.jsonl")):
        current, items = _inspect(file.stem, report)
        if current and remind_days and current.mtime_ns / 1e9 <= now - DAY * remind_days:
            report.old_sessions.append(file.stem)
        available.extend(items)
    total = sum(item.size for item in available)
    groups = defaultdict(list)
    for item in sorted(available, key=lambda x: x.mtime_ns):
        age = now - item.mtime_ns / 1e9
        if age >= DAY and (age >= DAY * days or total > max_bytes):
            report.candidates.append(item)
            groups[item.sid].append(item)
            total -= item.size
    if apply:
        for sid, records in groups.items():
            _inspect(sid, report, records)
    return report


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=30, help="清理候选文件的保留天数，默认 30")
    parser.add_argument("--max-mb", type=int, default=512, help="未引用数据容量上限 MiB，默认 512")
    parser.add_argument("--remind-days", type=int, default=0, help="列出超期会话，仅提醒，不删除")
    parser.add_argument("--apply", action="store_true", help="实际清理，默认只预览")
    args = parser.parse_args(argv)
    try:
        result = sweep(days=args.days, max_bytes=args.max_mb * MB, apply=args.apply,
                       remind_days=args.remind_days)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    for sid in result.old_sessions:
        print(f"会话 {sid} 已超过提醒天数，仍保留全部对话。")
    status = "已清理" if args.apply else "可清理"
    items = result.removed if args.apply else result.candidates
    for item in items:
        print(f"{status} {item.sid} {item.kind} {item.path.name}（{item.size} 字节）")
    print(f"{status} {len(items)} 项，共 {sum(x.size for x in items)} 字节，跳过 {len(result.protected)} 个会话。")


if __name__ == "__main__":
    main()
