"""
图片输入：识别图片文件、读成模型能接收的格式，以及从系统剪贴板里取图。
"""

import os
import platform
import re
import subprocess
import uuid
from datetime import datetime
from pathlib import Path

from pydantic_ai import BinaryContent

# 按扩展名认图片，够用且不必读文件头
IMAGE_EXTENSIONS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

# 粘贴进来的图片存这个目录，一次一个文件
CLIPBOARD_DIR = Path.home() / ".cherish-code" / "clipboard"

_IMAGE_PLACEHOLDER = re.compile(r"\[Image #(\d+)\]")


def is_image(path: str) -> bool:
    """
    这个路径是不是我们能发给模型的图片。
    """
    return os.path.splitext(path)[1].lower() in IMAGE_EXTENSIONS


def load_image(path: str) -> BinaryContent:
    """
    把图片文件读成 BinaryContent，也就是模型层接收的形式。
    """
    media_type = IMAGE_EXTENSIONS[os.path.splitext(path)[1].lower()]
    with open(path, "rb") as f:
        data = f.read()
    return BinaryContent(data=data, media_type=media_type)


def build_user_content(text: str, attachments: list[BinaryContent]) -> str | list[str | BinaryContent]:
    """
    把 [Image #N] 占位符替换成对应图片，保留它在文本内的位置。
    """
    if not attachments:
        return text

    content: list[str | BinaryContent] = []
    cursor = 0
    inserted = set()

    for match in _IMAGE_PLACEHOLDER.finditer(text):
        index = int(match.group(1)) - 1
        if index < 0 or index >= len(attachments):
            continue
        before = text[cursor : match.start()]
        if before:
            content.append(before)
        content.append(attachments[index])
        inserted.add(index)
        cursor = match.end()

    after = text[cursor:]
    if after:
        content.append(after)

    # 没有对应占位符的附件按原顺序放在末尾
    content.extend(image for index, image in enumerate(attachments) if index not in inserted)
    return content


def describe(content):
    """
    要显示的内容如果是图片，换成一行摘要；其他内容原样返回。
    直接打印图片的字节，只会让终端和日志文件糊上一堆乱码。
    """
    if isinstance(content, BinaryContent):
        return f"[图片 {content.media_type}，{len(content.data) / 1024:.0f} KB]"
    return content


# 各系统检查剪贴板里有没有图片的命令
_CHECK_COMMANDS = {
    "Darwin": ["osascript", "-e", "clipboard info for «class PNGf»"],
    "Linux": ["sh", "-c", "xclip -selection clipboard -t TARGETS -o | grep -q image/"],
    "Windows": ["powershell", "-NoProfile", "-Command", "(Get-Clipboard -Format Image) -ne $null"],
}


def _save_command(path: str) -> list[str]:
    """
    当前系统把剪贴板图片写到 path 的命令。
    """
    return {
        "Darwin": [
            "osascript",
            "-e",
            "set png_data to (the clipboard as «class PNGf»)",
            "-e",
            f'set fp to open for access POSIX file "{path}" with write permission',
            "-e",
            "write png_data to fp",
            "-e",
            "close access fp",
        ],
        "Linux": ["sh", "-c", f'xclip -selection clipboard -t image/png -o > "{path}"'],
        "Windows": [
            "powershell",
            "-NoProfile",
            "-Command",
            f"$img = Get-Clipboard -Format Image; if ($img) {{ $img.Save('{path}') }}",
        ],
    }[platform.system()]


def read_clipboard_image() -> BinaryContent | None:
    """
    从系统剪贴板取图片，没有图片就返回 None。

    终端交给程序的永远只有文本，所以图片只能借系统的剪贴板工具存成文件再读回来。
    """
    system = platform.system()
    check = _CHECK_COMMANDS.get(system)
    if check is None:
        return None

    # 每次粘贴存一个新文件，名字带时间戳，方便回头翻看贴过哪些图
    CLIPBOARD_DIR.mkdir(parents=True, exist_ok=True)
    path = str(CLIPBOARD_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}.png")

    try:
        # 先检查有没有图，没有就返回 None
        probe = subprocess.run(check, capture_output=True, check=False, timeout=5)
        if probe.returncode != 0:
            return None
        # macOS 和 Windows 的命令对空剪贴板也返回 0，得看输出内容才知道有没有图
        if system == "Darwin" and not probe.stdout.strip():
            return None
        if system == "Windows" and b"True" not in probe.stdout:
            return None

        saved = subprocess.run(_save_command(path), capture_output=True, check=False, timeout=10)
        # 保存命令失败不会抛异常，得自己看退出码
        if saved.returncode != 0:
            return None
    except (OSError, subprocess.SubprocessError):
        return None

    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        return None
    try:
        return load_image(path)
    except OSError:
        return None
