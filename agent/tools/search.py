"""只读检索。不启动 shell，不把搜索命中登记为文件编辑权限。"""
import os
import time
from pathlib import Path

import regex
from pathspec import GitIgnoreSpec
from pydantic_ai.exceptions import ModelRetry

from privacy import redact
from settings import env_int
from workspace_access import path_allowed


_SKIP = {".git", ".venv", "__pycache__", "node_modules", ".pytest_cache", ".ruff_cache"}


def _valid_entry(path: Path) -> bool:
    return (path.name not in _SKIP and not path.is_symlink()
            and not path.is_junction() and path_allowed(path))


def _ignore(directory: Path, rules: list):
    path = directory / ".gitignore"
    if path.is_file() and _valid_entry(path):
        try:
            with path.open(encoding="utf-8-sig") as file:
                lines = file.read(64 * 1024).splitlines()
            return [*rules, (directory, GitIgnoreSpec.from_lines(lines))]
        except (ValueError, OSError, UnicodeError):
            pass
    return rules


def _ignored(path: Path, directory: bool, rules: list) -> bool:
    for base, spec in reversed(rules):
        name = path.relative_to(base).as_posix() + ("/" if directory else "")
        result = spec.check_file(name)
        if result.include is not None:
            return result.include
    return False


def _files(path: str, pattern: str, deadline: float):
    root = Path(path)
    if not _valid_entry(root) or not root.exists():
        raise ModelRetry("请指定允许访问的现有目录或文件")
    if not pattern or Path(pattern).anchor or ".." in Path(pattern).parts:
        raise ModelRetry("文件模式须为相对路径，不得包含上级目录")
    if root.is_file():
        if root.match(pattern):
            yield root
        return
    stack = [(root, [])]
    inspected = 0
    while stack:
        folder, parents = stack.pop()
        if not _valid_entry(folder):
            continue
        rules = _ignore(folder, parents)
        try:
            with os.scandir(folder) as entries:
                items = sorted(entries, key=lambda e: e.name.casefold())
        except OSError:
            continue
        children = []
        for entry in items:
            inspected += 1
            if inspected > 20_000 or time.monotonic() > deadline:
                raise TimeoutError
            file = Path(entry.path)
            try:
                if not _valid_entry(file):
                    continue
                directory = entry.is_dir(follow_symlinks=False)
                if _ignored(file, directory, rules):
                    continue
                if directory:
                    children.append((file, rules))
                elif entry.is_file(follow_symlinks=False):
                    rel = file.relative_to(root)
                    if rel.match(pattern) or rel.full_match(pattern):
                        yield file
            except OSError:
                continue
        stack.extend(reversed(children))


def _page(records, offset: int, limit: int) -> str:
    if offset < 1 or not 1 <= limit <= 500:
        raise ModelRetry("offset 从 1 开始，limit 须为 1 到 500")
    out = []
    budget = env_int("SEARCH_CHARS", 16_000, 1024)
    try:
        for index, record in enumerate(records, 1):
            if index < offset:
                continue
            if len(out) >= limit or (out and len(record) > budget):
                out.append(f"（还有结果，用 offset={index} 继续）")
                break
            out.append(record[:budget])
            budget -= len(record) + 1
    except TimeoutError:
        out.append("（达到搜索限额，请缩小目录或简化搜索模式）")
    return "\n".join(out) or "未找到匹配项"


def glob(pattern: str, path: str = ".", offset: int = 1, limit: int = 100) -> str:
    """按相对模式递归查找项目文件，如 **/*.py。忽略私密路径、链接和 .gitignore 中排除的文件。"""
    files = _files(path, pattern, time.monotonic() + env_int("SEARCH_TIMEOUT", 8))
    return _page((p.as_posix() for p in files), offset, limit)


def grep(
    pattern: str, path: str = ".", file_glob: str = "*", offset: int = 1, limit: int = 100,
) -> str:
    """按正则搜索 UTF-8 文件内容并显示路径、行号和片段。编辑前仍需 read_file。"""
    if not pattern or len(pattern) > 512:
        raise ModelRetry("正则表达式长度须为 1 到 512 个字符")
    try:
        expression = regex.compile(pattern)
    except (regex.error, OverflowError, RecursionError) as exc:
        raise ModelRetry("无效的正则表达式") from exc
    deadline = time.monotonic() + env_int("SEARCH_TIMEOUT", 8)
    max_bytes = env_int("SEARCH_FILE_BYTES", 2_000_000)
    skipped = 0

    def matches():
        nonlocal skipped
        for file in _files(path, file_glob, deadline):
            try:
                with file.open("rb") as stream:
                    raw = stream.read(max_bytes + 1)
                if len(raw) > max_bytes or b"\0" in raw:
                    skipped += 1
                    continue
                text = redact(raw.decode("utf-8-sig"))
            except (OSError, UnicodeError):
                skipped += 1
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if time.monotonic() > deadline:
                    raise TimeoutError
                hit = expression.search(line, timeout=0.05)
                if hit:
                    start = max(0, hit.start() - 120)
                    yield f"{file.as_posix()}:{number}: {line[start:start + 480]}"

    result = _page(matches(), offset, limit)
    if skipped:
        result += f"\n（已跳过 {skipped} 个过大、二进制或无法读取的文件）"
    return result
