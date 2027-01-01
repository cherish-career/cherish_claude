"""文件工具和命令预检共用同一批受信任的目录。这里只处理权限，不执行命令。"""
import os
import shlex
import stat
from pathlib import Path

from privacy import is_sensitive


def _roots():
    yield Path.cwd().resolve()
    for value in os.environ.get("CODING_AGENT_ALLOWED_ROOTS", "").split(os.pathsep):
        if value.strip():
            root = Path(value.strip()).expanduser()
            if root.is_absolute() and root.is_dir():
                yield root.resolve()


def _private(path: Path) -> bool:
    return (
        is_sensitive(path)
        or any(part.casefold() in {".git", ".ssh", ".aws", ".gnupg"} for part in path.parts)
        or (os.name == "nt" and any(
            os.path.isreserved(part) or part.endswith((" ", "."))
            for part in path.parts if part not in {path.anchor, ".", ".."}
        ))
    )


def path_access(path: str | Path) -> str:
    """链接按最终位置判断。敏感文件、多重硬链接和设备都不交给模型。"""
    if not path or not isinstance(path, (str, Path)):
        return "deny"
    try:
        candidate = Path(path)
        # 不解析网络地址和设备路径，避免审批前访问网络。
        if os.name == "nt" and (candidate.drive.startswith("\\") or
                                (candidate.drive and not candidate.root)):
            return "deny"
        if _private(candidate):
            return "deny"
        target = candidate.resolve()
        if _private(target):
            return "deny"
        try:
            info = target.stat()
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISREG(info.st_mode):
                if info.st_nlink != 1:
                    return "deny"
            elif not stat.S_ISDIR(info.st_mode):
                return "deny"
        return "allow" if any(target.is_relative_to(root) for root in _roots()) else "ask"
    except (OSError, RuntimeError, ValueError):
        return "deny"


def path_allowed(path: str | Path) -> bool:
    return path_access(path) == "allow"


def command_access(command: str) -> str:
    """识别命令中明确出现的文件路径。复杂 shell 语义继续由命令自检和审批处理。"""
    try:
        tokens = shlex.split(command, posix=False)
    except ValueError:
        return "ask"
    decision = "allow"
    for index, token in enumerate(tokens):
        arg = token.strip("\"'")
        if arg.startswith("-") and "=" in arg:
            arg = arg.partition("=")[2].strip("\"'")
        if arg.startswith("@"):
            arg = arg[1:]
        if "://" in arg:
            # URL 不是 Windows 文件名，不对其 stat，也不自动批准网络操作。
            decision = "ask"
            continue
        if not arg or arg.startswith("-") or any(c in arg for c in "<|>&;"):
            continue
        # Windows 的 dir 使用 /b 等开关，不把它们当成绝对路径。
        if index and tokens[0].lower() == "dir" and arg.startswith("/") and arg[1:].isalpha():
            continue
        if any(c in arg for c in "*?["):
            # 目录列表只返回文件名。展开模式读取正文一律交给用户确认。
            if tokens[0].lower() not in ("dir", "ls"):
                decision = "ask"
            arg = str(Path(arg).parent)
        outcome = path_access(arg)
        if outcome == "deny":
            return "deny"
        if outcome == "ask":
            decision = "ask"
    return decision


def long_path(path: Path) -> Path:
    """展开 Windows 8.3 短名，不跟随符号链接或联接。保留尚未创建的后缀。"""
    path = path.absolute()
    if os.name != "nt" or "~" not in str(path) or path.drive.startswith("\\"):
        return path
    import ctypes

    expand = ctypes.windll.kernel32.GetLongPathNameW
    buf = ctypes.create_unicode_buffer(32768)
    current = path
    while "~" in str(current):
        count = expand(str(current), buf, len(buf))
        if 0 < count < len(buf):
            return Path(buf.value) / path.relative_to(current)
        if current == current.parent:
            break
        current = current.parent
    return path
