"""按工作目录保存会话。每个会话一个 JSONL 文件，每行一条完整的模型消息。"""
import json
import os
import re
import shutil
import stat
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter, ModelResponse, ToolCallPart

import images
from workspace_access import long_path

STORAGE_ROOT = Path.home() / ".my-claude-code" / "projects"


def sanitize_path(path: str) -> str:
    """保留可读的项目名，用完整路径的摘要区分同名项目和特殊字符。"""
    name = re.sub(r"[^\w.-]", "-", Path(path).name)[:60] or "root"
    digest = sha256(os.path.normcase(path).encode("utf-8")).hexdigest()[:16]
    return f"{name}-{digest}"


def project_dir() -> Path:
    # Windows 同一目录可能通过 8.3 短名进入。根目录和项目标识统一用长名，
    # 保留原有短名会话的位置，不解析项目目录内的链接。
    root = long_path(STORAGE_ROOT)
    cwd = Path.cwd()
    expanded = long_path(cwd)
    directory = root / sanitize_path(str(expanded))
    if cwd != expanded and not directory.exists():
        previous = root / sanitize_path(str(cwd))
        if previous.is_dir():
            return previous
    return directory


def new_session_id() -> str:
    return str(uuid4())


def is_synthetic_response(message: ModelResponse) -> bool:
    """压缩恢复和 @ 引用会在本地生成消息，不应计入模型回复次数。"""
    if (message.metadata or {}).get("is_meta"):
        return True
    return bool(message.parts) and all(
        isinstance(part, ToolCallPart) and part.tool_name == "read_file"
        and part.tool_call_id.startswith("mention_") for part in message.parts
    )


def session_file(session_id: str) -> Path:
    if not re.fullmatch(r"[\w-]+", session_id) or (
        hasattr(os.path, "isreserved") and os.path.isreserved(session_id)
    ):
        raise ValueError("会话编号无效")
    return project_dir() / f"{session_id}.jsonl"


def auxiliary_path(session_id: str, kind: str) -> Path:
    """附加状态与对话按项目隔离。拒绝跟随重定向目录或非普通文件。"""
    project = session_file(session_id).parent
    if not re.fullmatch(r"[\w-]+", kind):
        raise ValueError("存储类别无效")
    folder = project / kind
    if folder.resolve() != project.parent.resolve() / project.name / kind:
        raise OSError("会话状态目录已重定向")
    target = folder / f"{session_id}.json"
    _check_regular(target)
    return target


def _check_regular(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("记录必须是无链接的普通文件")


class SessionBusy(OSError):
    """另一进程正在处理这一会话。"""


@contextmanager
def session_lock(session_id: str, kind: str = "turn"):
    """操作系统持有的非阻塞锁，进程崩溃后自动释放。每轮与短写入分别加锁。"""
    path = auxiliary_path(session_id, f"locks-{kind}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            if not stream.tell():
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise SessionBusy("会话正被另一个终端使用") from exc
        else:
            import fcntl

            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SessionBusy("会话正被另一个终端使用") from exc
        yield  # 文件关闭时释放锁。保留锁文件，避免锁在不同的文件上。


def _serialize(messages: list[ModelMessage]) -> str:
    records = ModelMessagesTypeAdapter.dump_python(messages, mode="json")
    return "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)


def _append_jsonl(path: Path, messages: list[ModelMessage]) -> None:
    """先将本轮消息全部序列化，再一次追加，保留工具参数、返回值和用量。"""
    if not messages:
        return
    lines = _serialize(messages)

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(lines)


def atomic_write(path: Path, data: bytes) -> None:
    """写完同目录的临时文件再替换，写入失败时保留原文件。"""
    temp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(data)
        if path.is_file():
            shutil.copymode(path, temp.name)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def rewrite_messages(
    session_id: str, messages: list[ModelMessage], *, expected: list[ModelMessage] | None = None,
    save_checkpoints: Callable[[], object] | None = None,
) -> None:
    """回退和压缩共用这一提交顺序。检查点写入失败时恢复原始 JSONL。"""
    with session_lock(session_id, "write"):
        _rewrite(session_file(session_id), messages, expected, save_checkpoints)


def _rewrite(path: Path, messages, expected, save_checkpoints):
    _check_regular(path)
    previous = path.read_bytes() if path.exists() else None
    if expected is not None:
        # 另一终端可能已回退到第一轮之前，此时空文件也代表一次有效修改。
        current = _parse_history(previous) if previous else []
        if _serialize(current) != _serialize(expected):
            raise ValueError("会话文件已被外部修改")
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _serialize(messages).encode("utf-8")
    atomic_write(path, data)
    if save_checkpoints is not None:
        try:
            save_checkpoints()
        except (OSError, ValueError):
            # 写入后若已有其他终端续写，不用旧数据覆盖它。
            if path.read_bytes() == data:
                if previous is None:
                    path.unlink()
                else:
                    atomic_write(path, previous)
            raise


def validate_archive_name(session_id: str, name: str) -> None:
    """检查点只允许引用本会话生成的存档文件名。"""
    pattern = rf"{re.escape(session_id)}-[0-9]{{8}}-[0-9]{{6}}-[0-9a-f]{{12}}\.jsonl"
    if not isinstance(name, str) or Path(name).name != name or not re.fullmatch(pattern, name):
        raise ValueError("无效的压缩存档名")


def _archive_dir() -> Path:
    project = project_dir()
    directory = project / "compact-history"
    if directory.resolve() != project.parent.resolve() / project.name / "compact-history":
        raise OSError("压缩存档目录已重定向")
    return directory


def archive_session(session_id: str, messages: list[ModelMessage] | None = None) -> Path:
    """先保留当前完整 JSONL。存档在子目录内，不参与 /resume 和记忆整理计数。"""
    path = session_file(session_id)
    if messages is None or path.is_file():
        data = path.read_bytes()
        if messages is not None and _serialize(_parse_history(data)) != _serialize(messages):
            raise ValueError("会话文件已被外部修改")
    else:
        # 首次落盘失败时，仍可从内存中的完整历史生成存档。
        data = _serialize(messages).encode("utf-8")
    directory = _archive_dir()
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{session_id}-{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:12]}.jsonl"
    validate_archive_name(session_id, name)
    archive = directory / name
    atomic_write(archive, data)
    return archive


def _archive_bytes(session_id: str, name: str) -> bytes:
    validate_archive_name(session_id, name)
    path = _archive_dir() / name
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve() != path.parent.resolve() / name:
        raise ValueError("压缩存档路径已变化")
    return path.read_bytes()


def archive_digest(session_id: str, name: str) -> str:
    return sha256(_archive_bytes(session_id, name)).hexdigest()


def load_archive(session_id: str, name: str, digest: str) -> list[ModelMessage]:
    """确认回退后，校验与解析使用同一份数据，避免读入被替换的对话。"""
    data = _archive_bytes(session_id, name)
    if sha256(data).hexdigest() != digest:
        raise ValueError("压缩存档校验失败")
    return _parse_history(data)


def load_history(session_id: str) -> list[ModelMessage]:
    """还原可直接传给 agent.iter 的完整请求和响应，包括历史图片。"""
    path = session_file(session_id)
    _check_regular(path)
    return _parse_history(path.read_bytes())


def _parse_history(data: bytes) -> list[ModelMessage]:
    # 由 SDK 直接解析 JSON，恢复用户和工具里的图片。正文里的 Unicode 行分隔符不拆行。
    records = b",".join(line for line in data.split(b"\n") if line.strip())
    history = ModelMessagesTypeAdapter.validate_json(b"[" + records + b"]")
    if not history or history[0].kind != "request" or history[-1].kind != "response":
        raise ValueError("会话为空或消息不完整")
    return history


def prompt_title(message: ModelMessage) -> str | None:
    """会话列表和压缩共用同一种图文标题，跳过系统提醒和工具输出。"""
    if (message.metadata or {}).get("is_meta"):
        return None
    reminder_prefixes = ("<system-reminder>", "<task-notification>", "<monitor-event>")
    for part in message.parts:
        if part.part_kind == "user-prompt":
            content = str(images.describe(part.content))
            if not content.startswith(reminder_prefixes):
                return content
    return None


def first_prompt(path: Path) -> str:
    """兼容提醒排在提问前的历史。列表只读文件开头，选中后再加载全文。"""
    with path.open("rb") as f:
        for i in range(20):
            line = f.readline()
            if not line:
                if i == 0:
                    raise ValueError("会话为空")
                break
            message, = ModelMessagesTypeAdapter.validate_json(b"[" + line + b"]")
            title = (message.metadata or {}).get("compact_title")
            if isinstance(title, str):
                return f"[已压缩] {title}"
            prompt = prompt_title(message)
            if prompt is not None:
                return prompt
    return "(无提问摘要)"


def list_sessions() -> list[tuple[str, datetime, str]]:
    """列出当前项目的会话，最近使用的排在前面。"""
    sessions = []
    for path in project_dir().glob("*.jsonl"):
        try:
            session_file(path.stem)
            _check_regular(path)
            modified = datetime.fromtimestamp(path.stat().st_mtime)
            prompt = first_prompt(path)
        except (OSError, ValueError):
            # 空文件、无权限或损坏的首行不影响其他会话。
            continue
        sessions.append((path.stem, modified, prompt))
    # 第一轮结束前被中断，可能还没有主 JSONL。
    known = {sid for sid, _, _ in sessions}
    for path in (project_dir() / "recovery").glob("*.json"):
        if path.stem in known:
            continue
        try:
            auxiliary_path(path.stem, "recovery")
            modified = datetime.fromtimestamp(path.stat().st_mtime)
            meta = json.loads(path.read_bytes())
            title = meta.get("prompt", "")
            if isinstance(title, str) and title:
                sessions.append((path.stem, modified, "[未完成] " + title))
        except (ValueError, OSError, AttributeError):
            continue
    return sorted(sessions, key=lambda item: item[1], reverse=True)


def append_messages(
    session_id: str, messages: list[ModelMessage], *, expected: list[ModelMessage] | None = None,
) -> None:
    """持锁校验磁盘前缀后原子追加。补写只允许接在上次已确认保存的历史之后。"""
    with session_lock(session_id, "write"):
        path = session_file(session_id)
        _check_regular(path)
        before = path.read_bytes() if path.exists() else b""
        if expected is not None:
            canonical = before.replace(b"\r\n", b"\n")
            prefix = _serialize(expected).encode("utf-8")
            if canonical != prefix:
                current = _parse_history(before) if before else []
                if _serialize(current) == _serialize(expected + messages):
                    return  # 上次替换已完成，但进程还没确认写入结果。
                if _serialize(current).encode("utf-8") != prefix:
                    raise ValueError("会话文件已被外部修改")
        if messages:
            if before and not before.endswith(b"\n"):
                before += b"\n"
            atomic_write(path, before + _serialize(messages).encode("utf-8"))


def _subagent_path(session_id: str, job_id: str, suffix: str) -> Path:
    for identifier in (session_id, job_id):
        if not isinstance(identifier, str) or not re.fullmatch(r"[\w-]+", identifier):
            raise ValueError("会话编号和任务编号必须是单个路径名")
        if hasattr(os.path, "isreserved") and os.path.isreserved(identifier):
            raise ValueError("会话编号和任务编号不能使用系统保留名")

    project = project_dir()
    folder = project / session_id / "subagents"
    if folder.resolve() != project.parent.resolve() / project.name / session_id / "subagents":
        raise OSError("子 Agent 记录目录已重定向")

    path = folder / f"agent-{job_id}{suffix}"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("子 Agent 记录文件必须是未链接的普通文件")
    return path


def subagent_file(session_id: str, job_id: str) -> Path:
    """子 Agent 的对话位于主会话的子目录中，不参与 /resume 列表。"""
    return _subagent_path(session_id, job_id, ".jsonl")


def append_subagent_messages(session_id: str, job_id: str, messages: list[ModelMessage]) -> None:
    """逐步追加子 Agent 本次新增的消息，保留中途终止前的进度。"""
    if messages:
        _append_jsonl(subagent_file(session_id, job_id), messages)


def write_subagent_meta(session_id: str, job_id: str, meta: dict) -> None:
    """在对话记录旁保存子 Agent 类型和本次任务描述。"""
    path = _subagent_path(session_id, job_id, ".meta.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(meta, ensure_ascii=False).encode("utf-8"))
