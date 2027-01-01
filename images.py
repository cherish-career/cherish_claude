"""读入本地图片与粘贴的截图，按它们在问题中的位置构造多模态输入。"""
import os
from io import BytesIO
from hashlib import sha256
from PIL import Image
from settings import env_int
import platform
import re
import subprocess
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic_ai import BinaryContent, BinaryImage


IMAGE_EXTENSIONS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
CLIPBOARD_DIR = Path.home() / ".my-claude-code" / "clipboard"
IMAGE_PLACEHOLDER = re.compile(r"\[Image #([1-9][0-9]{0,8})\]")


def is_image(path: str | Path) -> bool:
    return Path(path).suffix.lower() in IMAGE_EXTENSIONS


def load_image(path: str | Path) -> BinaryImage:
    """按扩展名识别格式，并核对文件头，避免把误命名的文本当成图片发给模型。"""
    source = Path(path)
    media_type = IMAGE_EXTENSIONS.get(source.suffix.lower())
    if media_type is None:
        raise ValueError("不支持的图片格式")
    maximum = env_int("IMAGE_BYTES", 8 * 1024 * 1024)
    with source.open("rb") as fp:
        data = fp.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError("图片超出大小限制")
    signatures = {
        "image/png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/jpeg": data.startswith(b"\xff\xd8\xff"),
        "image/gif": data.startswith((b"GIF87a", b"GIF89a")),
        "image/webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP",
    }
    if not signatures[media_type]:
        raise ValueError("图片为空或文件头与扩展名不符")
    try:
        with Image.open(BytesIO(data)) as opened:
            if opened.width * opened.height > env_int("IMAGE_PIXELS", 24_000_000):
                raise ValueError("图片分辨率过大")
            if max(opened.size) > env_int("IMAGE_EDGE", 2048) and not getattr(opened, "is_animated", False):
                edge = env_int("IMAGE_EDGE", 2048)
                opened.thumbnail((edge, edge))
                buffer = BytesIO()
                opened.save(buffer, format=opened.format or "PNG")
                data = buffer.getvalue()
                if len(data) > maximum:
                    raise ValueError("缩放后的图片超出大小限制")
    except (Image.DecompressionBombError, OSError, SyntaxError) as exc:
        raise ValueError("图片格式损坏或分辨率超限") from exc
    return BinaryImage(data=data, media_type=media_type)


def deduplicate(history):
    """仅在发给模型的副本中保留最近一次图片，原始记录和回退索引不变。"""
    from dataclasses import replace
    seen = set()

    def unique(value):
        if isinstance(value, BinaryContent) and value.is_image:
            key = sha256(value.data).digest()
            if key in seen:
                return "[重复图片，见后续同一张图片]"
            in_request.add(key)
        if isinstance(value, (list, tuple)):
            return list(reversed([unique(item) for item in reversed(value)]))
        return value

    result = []
    for msg in reversed(history):
        if msg.kind != "request":
            result.append(msg)
            continue
        in_request = set()
        parts = []
        for part in reversed(msg.parts):
            if part.part_kind in ("user-prompt", "tool-return"):
                content = unique(part.content)
                if content is not part.content:
                    part = replace(part, content=content)
            parts.append(part)
        seen.update(in_request)
        result.append(replace(msg, parts=parts[::-1]))
    return result[::-1]


def build_user_content(
    text: str,
    attachments: Sequence[BinaryContent] = (),
    *,
    image_spans: Iterable[tuple[int, int, BinaryContent]] = (),
    pasted_indices: list[int] | None = None,
) -> str | list[str | BinaryContent]:
    """按原文位置交替放入文字、粘贴图与 @ 图片，未绑定的占位符保留为文字。"""
    # 第四个字段只有剪贴板图片才有值，用于回退时重新关联 [Image #N]。
    spans = [(start, end, image, None) for start, end, image in image_spans]
    for match in IMAGE_PLACEHOLDER.finditer(text):
        index = int(match[1]) - 1
        if index < len(attachments):
            spans.append((match.start(), match.end(), attachments[index], index))

    if not spans and not attachments:
        return text
    content: list[str | BinaryContent] = []
    positions = {}
    cursor = 0
    for start, end, image, index in sorted(spans, key=lambda span: span[0]):
        if start < cursor:
            continue  # 带引号的 @ 路径自身可能包含形似占位符的文字。
        if start > cursor:
            content.append(text[cursor:start])
        if index is not None:
            positions.setdefault(index, len(content))
        content.append(image)
        cursor = end
    if cursor < len(text):
        content.append(text[cursor:])
    # 调用方也可以直接传入附件而不插入占位符。输入框只会提交仍有标记的图片。
    for index, image in enumerate(attachments):
        if index not in positions:
            positions[index] = len(content)
            content.append(image)
        if pasted_indices is not None:
            pasted_indices.append(positions[index])
    pictures = [p for p in content if isinstance(p, BinaryContent)]
    if len(pictures) > env_int("MAX_IMAGES", 6):
        raise ValueError("本轮图片数量超出限制，请分批发送")
    if sum(len(p.data) for p in pictures) > env_int("TOTAL_IMAGE_BYTES", 24 * 1024 * 1024):
        raise ValueError("本轮图片总大小超出限制，请分批发送")
    return content


def describe(content):
    """日志、界面和审查记录只保留图片摘要，模型和会话历史仍用原始图片。"""
    if isinstance(content, BinaryContent):
        size = len(content.data)
        label = f"{size} B" if size < 1024 else f"{size / 1024:.1f} KB"
        return f"[图片 {content.media_type}，{label}]"
    if isinstance(content, (list, tuple)) and any(isinstance(x, BinaryContent) for x in content):
        return "".join(str(describe(item)) for item in content)
    return content


# 只在用户触发粘贴时调用系统工具。Windows 显式指定 PNG，路径以数据传入脚本。
_WINDOWS_PASTE = """
$ErrorActionPreference = 'Stop'
$img = Get-Clipboard -Format Image
if ($null -eq $img) { exit 1 }
try { $img.Save($env:AGENT_CLIPBOARD_PATH, [System.Drawing.Imaging.ImageFormat]::Png) }
finally { $img.Dispose() }
"""
_MAC_PASTE = """
on run argv
    set pngData to (the clipboard as «class PNGf»)
    set fp to open for access POSIX file (item 1 of argv) with write permission
    try
        write pngData to fp
    on error
        close access fp
        return
    end try
    close access fp
end run
"""


def _save_clipboard_png(system: str, path: Path) -> None:
    options = dict(check=True, timeout=10, stderr=subprocess.DEVNULL)
    if system == "Windows":
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command", _WINDOWS_PASTE],
            env={**os.environ, "AGENT_CLIPBOARD_PATH": str(path)},
            stdout=subprocess.DEVNULL, **options,
        )
    elif system == "Darwin":
        subprocess.run(["osascript", "-e", _MAC_PASTE, str(path)], stdout=subprocess.DEVNULL, **options)
    else:
        with path.open("wb") as output:
            subprocess.run(
                ["xclip", "-selection", "clipboard", "-t", "image/png", "-o"],
                stdout=output, **options,
            )


def read_clipboard_image() -> BinaryImage | None:
    """成功粘贴的截图保存在用户目录。剪贴板为空、工具缺失或超时时清理临时文件。"""
    system = platform.system()
    if system not in {"Windows", "Darwin", "Linux"}:
        return None
    path = None
    try:
        CLIPBOARD_DIR.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            dir=CLIPBOARD_DIR, prefix=f"{datetime.now():%Y%m%d-%H%M%S}-", suffix=".png", delete=False,
        ) as file:
            path = Path(file.name)
        _save_clipboard_png(system, path)
        return load_image(path)
    except (OSError, ValueError, subprocess.SubprocessError):
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return None
