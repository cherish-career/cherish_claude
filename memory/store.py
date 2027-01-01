"""每个项目一份 MEMORY.md 索引，每个记忆主题一份带文件头的 Markdown。"""
import os
import stat
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pydantic_ai.messages import ToolCallPart, ToolReturnPart

import session
from workspace_access import long_path

MAX_INDEX_LINES = 200
MAX_INDEX_BYTES = 25_000
MAX_MEMORY_LINES = 200
MAX_MEMORY_BYTES = 4096
FRONTMATTER_MAX_LINES = 30


def memory_dir() -> Path:
    return session.project_dir() / "memory"


def index_path() -> Path:
    return memory_dir() / "MEMORY.md"


def is_safe_memory_dir() -> bool:
    """不允许项目目录或 memory 目录通过软链接、联接指向其他位置。"""
    directory = memory_dir()
    project = directory.parent
    try:
        expected = project.parent.resolve() / project.name / directory.name
        return directory.resolve() == expected
    except (OSError, RuntimeError, ValueError):
        return False


def ensure_memory_dir() -> None:
    if not is_safe_memory_dir():
        raise OSError("记忆目录指向了其他位置")
    memory_dir().mkdir(parents=True, exist_ok=True)


def is_memory_path(path: str | Path) -> bool:
    """只给当前项目记忆目录直属的普通 .md 文件自动放行，包括新建文件。"""
    if not isinstance(path, (str, Path)) or not path:
        return False
    try:
        target = Path(path)
        if target.suffix.lower() != ".md" or ".." in target.parts:
            return False
        # Windows 备用数据流（文件名:流名）和设备名称不能当作记忆。
        if ":" in target.name or (hasattr(os.path, "isreserved") and os.path.isreserved(target.name)):
            return False
        if long_path(target.parent) != memory_dir() or not is_safe_memory_dir():
            return False
        try:
            info = target.lstat()
        except FileNotFoundError:
            return True
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    except (OSError, ValueError):
        return False


@dataclass
class MemoryHeader:
    filename: str
    path: Path
    mtime: float
    name: str
    description: str
    type: str


def _header_fields(lines) -> dict[str, str]:
    """只解析首个 --- 区块中的单行键值，正文不参与配置。"""
    fields = {}
    if next(lines, "").strip() != "---":
        return fields
    for line in lines:
        if line.strip() == "---":
            break
        key, sep, value = line.partition(":")
        if sep and key.strip():
            fields[key.strip()] = value.strip()
    return fields


def _parse_frontmatter(path: Path) -> dict[str, str] | None:
    """记忆扫描有读取上限，用 None 区分空文件和无文件头的正文。"""
    with path.open(encoding="utf-8-sig") as f:
        text = f.read(MAX_MEMORY_BYTES)
    if not text.strip():
        return None
    return _header_fields(iter(text.splitlines()[:FRONTMATTER_MAX_LINES]))


def scan_memory_files() -> list[MemoryHeader]:
    """按修改时间倒序列出可召回的主题，跳过索引、空文件和损坏的记忆。"""
    if not is_safe_memory_dir():
        return []
    headers = []
    for path in memory_dir().glob("*"):
        if path.name.lower() == "memory.md" or not is_memory_path(path):
            continue
        try:
            mtime = path.stat().st_mtime
            fields = _parse_frontmatter(path)
        except (OSError, UnicodeError):
            continue
        if fields is not None:
            headers.append(MemoryHeader(
                filename=path.name, path=path, mtime=mtime,
                name=fields.get("name", path.stem),
                description=fields.get("description", ""),
                type=fields.get("type", ""),
            ))
    return sorted(headers, key=lambda header: header.mtime, reverse=True)


def format_manifest(headers: list[MemoryHeader]) -> str:
    lines = []
    for header in headers:
        try:
            day = datetime.fromtimestamp(header.mtime).date()
        except (OSError, ValueError, OverflowError):
            day = "日期未知"
        lines.append(f"- [{header.type}] {header.filename}（{day}）：{header.description}")
    return "\n".join(lines)


def truncate_content(content: str, max_lines: int, max_bytes: int, notice: str) -> str:
    """先按行数、再按 UTF-8 字节数截断。末尾提示单独附加。"""
    lines = content.splitlines()
    text = "\n".join(lines[:max_lines])
    encoded = text.encode("utf-8")
    if len(encoded) > max_bytes:
        text = encoded[:max_bytes].decode("utf-8", errors="ignore")
        if "\n" in text:
            text = text[:text.rfind("\n")]
    elif len(lines) <= max_lines:
        return text
    return f"{text}\n\n> {notice}"


def _read_limited(path: Path, lines: int, size: int, notice: str) -> str | None:
    if not is_memory_path(path):
        return None
    try:
        with path.open(encoding="utf-8-sig") as f:
            # 多读两个字符，避免恰好在上限之后遇到换行时漏掉截断提示。
            content = f.read(size + 2)
    except (OSError, UnicodeError):
        return None
    if not content.strip():
        return None
    return truncate_content(content, lines, size, notice)


def read_index() -> str | None:
    return _read_limited(
        index_path(), MAX_INDEX_LINES, MAX_INDEX_BYTES,
        "MEMORY.md 超过 200 行或 25KB，只加载了一部分。请保持索引每条一行，把细节挪进记忆文件。",
    )


def read_memory(path: Path) -> str | None:
    return _read_limited(
        path, MAX_MEMORY_LINES, MAX_MEMORY_BYTES,
        f"这条记忆被截断了，用 read_file 查看完整文件：{path}",
    )


def age_days(mtime: float) -> int:
    return max(0, int((time.time() - mtime) // 86400))


def age_text(days: int) -> str:
    if days == 0:
        return "今天"
    if days == 1:
        return "昨天"
    return f"{days} 天前"


def staleness_text(days: int) -> str:
    return f"这条记忆已保存 {days} 天，代码行为和文件位置可能已经过期，先核对当前代码再使用。"


def written_memory_files(messages) -> list[str]:
    """用 tool_call_id 配对实际成功的写入。拒绝和写盘失败也会返回工具结果。"""
    pending = {}
    written = []
    prefixes = {"write_file": "已写入 ", "edit_file": "已编辑 "}
    for message in messages:
        for part in message.parts:
            if isinstance(part, ToolCallPart) and part.tool_name in prefixes:
                path = part.args_as_dict().get("path")
                if is_memory_path(path):
                    pending[part.tool_call_id] = (part.tool_name, Path(path).name)
            elif isinstance(part, ToolReturnPart) and part.tool_call_id in pending:
                tool, name = pending.pop(part.tool_call_id)
                if (
                    part.tool_name == tool and part.outcome == "success"
                    and isinstance(part.content, str) and part.content.startswith(prefixes[tool])
                    and name not in written
                ):
                    written.append(name)
    return written


def has_memory_writes(messages) -> bool:
    return bool(written_memory_files(messages))


def parse_frontmatter(path: str | Path) -> dict[str, str]:
    """自定义工具白名单与请求上限必须读全，不能沿用记忆预览的截断限制。"""
    try:
        with Path(path).open(encoding="utf-8-sig") as f:
            return _header_fields(f)
    except (OSError, UnicodeError):
        return {}
