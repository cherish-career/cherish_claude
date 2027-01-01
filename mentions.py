"""解析 @文件。文本构造配对的 read_file 消息，图片留在用户提问的原位置。"""
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic_ai.messages import (
    BinaryContent, ModelMessage, ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart,
)

import images
from pathspec import GitIgnoreSpec
from settings import env_int
from workspace_access import path_allowed
from privacy import is_sensitive

if TYPE_CHECKING:
    from agent.file_state import ReadFileState


# @ 前面只能是行首或空白，避免邮箱触发。带空格或特殊字符的路径用双引号括住。
_PLAIN_PATH = r"(?:[a-zA-Z]:[\\/])?[\w./~\\-]+"
AT_MENTION_RE = re.compile(
    rf'(?<!\S)@(?:"(?P<quoted>[^"\r\n]+)"|(?P<plain>{_PLAIN_PATH})(?=$|[\s，。！？；：、,;!?)）\]】]))'
)
IGNORED_DIRS = {"__pycache__", "node_modules", "venv", "dist", "build", "target"}


def format_mention_path(path: str) -> str:
    """补全器保留用户输入的 @，只负责插入这段路径。"""
    return path if re.fullmatch(_PLAIN_PATH, path) else f'"{path}"'


def extract_at_mentions(text: str) -> list[str]:
    """按出现顺序提取并去重，保留相对路径，便于提示用户。"""
    paths = (match["quoted"] or match["plain"] for match in AT_MENTION_RE.finditer(text))
    return list(dict.fromkeys(paths))


def image_spans(text: str, image_files: dict[str, BinaryContent]) -> list[tuple[int, int, BinaryContent]]:
    """只替换成功读取的 @ 引用，保留引号路径、重复引用和普通文字的先后顺序。"""
    spans = []
    for match in AT_MENTION_RE.finditer(text):
        image = image_files.get(match["quoted"] or match["plain"])
        if image is not None:
            spans.append((match.start(), match.end(), image))
    return spans


def _file_messages(path: str, numbered: str, offset: int = 1, limit: int | None = None) -> list[ModelMessage]:
    """@ 引用和压缩恢复共用同一种工具消息，每次读取用独立 ID 配对。"""
    args: dict[str, str | int] = {"path": path}
    if offset != 1:
        args["offset"] = offset
    if limit is not None:
        args["limit"] = limit
    call_id = "mention_" + uuid4().hex[:16]
    call = ToolCallPart("read_file", args, tool_call_id=call_id)
    result = ToolReturnPart("read_file", numbered, tool_call_id=call_id)
    return [ModelResponse(parts=[call]), ModelRequest(parts=[result])]


def build_mention_messages(
    paths: list[str], state: "ReadFileState", *, skipped: list[str] | None = None,
    image_files: dict[str, BinaryContent] | None = None,
) -> list[ModelMessage]:
    """在本地读取。仅文本登记为已读，图片按原路径放入 image_files。"""
    # 补全只用文件名，打开输入框时不必初始化 Agent。
    from agent.tools import read_and_register

    from agent.file_state import ReadFileState

    messages = []
    remaining = env_int("MENTION_CHARS", 48000)
    seen = set()
    loaded_images = {}
    for path in paths:
        try:
            absolute = os.path.abspath(os.path.expanduser(path))
            if not path_allowed(absolute):
                raise ValueError("受保护的路径")
            key = os.path.normcase(os.path.realpath(absolute))
            if not os.path.isfile(absolute):
                raise FileNotFoundError(path)
            if images.is_image(absolute):
                if image_files is not None:
                    if key not in loaded_images:
                        if len(loaded_images) >= env_int("MAX_IMAGES", 6):
                            raise ValueError("图片过多")
                        loaded_images[key] = images.load_image(absolute)
                    image_files[path] = loaded_images[key]
                continue
            if key in seen:
                continue
            seen.add(key)
            if remaining < 16:
                raise ValueError("已达到本轮引用上限")
            staged = ReadFileState()
            numbered = read_and_register(staged, absolute, budget=remaining)
            if len(numbered) > remaining:
                raise ValueError("引用超出预算")
            remaining -= len(numbered)
            state.include(staged)
        except (OSError, ValueError):
            if skipped is not None:
                skipped.append(path)
            continue

        messages.extend(_file_messages(absolute, numbered))
    return messages


def _suggest_file(path: str | Path) -> bool:
    """在补全菜单里隐藏常见密钥文件和字节码，手动输入的路径仍按原样解析。"""
    name = Path(path).name.casefold()
    return not is_sensitive(path) and not name.endswith(".pyc")


def _can_restore(path: Path) -> bool:
    """自动恢复比手动引用更保守，跳过常见私钥和重定向到其他位置的路径。"""
    if images.is_image(path):
        return False
    name = path.name.casefold()
    if not _suggest_file(path) or name.endswith((".pem", ".pfx", ".p12", ".ppk")):
        return False
    if name in {"id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "credentials.json"}:
        return False
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve(strict=True) == path


def restore_file_messages(
    old_state: "ReadFileState", new_state: "ReadFileState", *, max_files: int, max_chars: int
) -> list[ModelMessage]:
    """按最近使用顺序挑选，按原顺序注入。预算计算实际返回给模型的带行号文本。"""
    from agent.file_state import ReadFileState
    from agent.tools import read_and_register

    picked = []
    for path in reversed(old_state.paths()):
        if len(picked) >= max_files or max_chars <= 0:
            break
        try:
            if not path_allowed(path) or not _can_restore(Path(path)):
                continue
            old = old_state.get(path, touch=False)
            if not old or old.get("char_offset"):
                continue
            offset, limit = old["offset"], old["limit"]
            if not old["complete"]:
                if offset is None:
                    continue  # 只编辑过局部快照，无法确定原始行号。
                limit = len(old["content"].splitlines())
            staged = ReadFileState()
            numbered = read_and_register(staged, path, offset or 1, limit)
            if not staged.get(path) or len(numbered) > max_chars:
                continue  # 文件变短导致超出行范围，或当前文件太大，继续尝试较早的文件。
        except (OSError, ValueError):
            continue
        picked.append((staged, _file_messages(path, numbered, offset or 1, limit)))
        max_chars -= len(numbered)

    messages = []
    for staged, pair in reversed(picked):
        new_state.include(staged)
        messages.extend(pair)
    return messages


def list_candidate_files() -> list[str]:
    """优先列出 Git 跟踪的文件，使用 NUL 分隔保留中文和空格。无结果时遍历工作目录。"""
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=2,
        )
        if result.returncode == 0 and result.stdout:
            return [name for name in result.stdout.split("\0") if name and _suggest_file(name)]
    except (OSError, subprocess.SubprocessError):
        pass

    files = []
    rules = {}
    for root, dirs, names in os.walk("."):
        base = Path(root)
        try:
            ignore = base / ".gitignore"
            if ".gitignore" in names and path_allowed(ignore):
                rules[base] = GitIgnoreSpec.from_lines(ignore.read_text(encoding="utf-8-sig").splitlines())
        except (OSError, ValueError):
            pass

        def ignored(path):
            decision = None
            for parent in reversed(path.parents):
                if parent in rules:
                    match = rules[parent].check_file(path.relative_to(parent).as_posix())
                    if match.include is not None:
                        decision = match.include
            return bool(decision)

        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in IGNORED_DIRS]
        for name in names:
            if _suggest_file(name) and not ignored(base / name):
                files.append((Path(root) / name).as_posix())
    return sorted(files, key=str.casefold)
