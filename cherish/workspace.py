import io
import os
import re
import subprocess
from datetime import date
from pathlib import Path

from PIL import Image
from pydantic_ai.messages import BinaryContent

from .storage import atomic_write, digest

IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
IGNORE = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".cherish",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
}
MENTION = re.compile(r'(?<!\S)@(?:"([^"]+)"|([^\s，。！？；]+))')
MAX_TEXT = 2_000_000


def protected(p):
    return any(
        s.lower() in IGNORE
        or s.lower().startswith(".env")
        and s.lower() != ".env.example"
        or s.lower() in {"id_rsa", "id_ed25519", ".mcp.json", "credentials.json"}
        or s.lower().endswith((".key", ".pem", ".pfx"))
        for s in p.parts
    )


def image_content(data):
    if len(data) > 5_000_000:
        raise ValueError("图片超过 5 MB")
    with Image.open(io.BytesIO(data)) as img:
        mime = Image.MIME[img.format]
        if mime not in ("image/png", "image/jpeg", "image/webp", "image/gif"):
            raise ValueError("不支持此图片格式")
        img.verify()
    return BinaryContent(data=data, media_type=mime)


class Workspace:
    def __init__(self, journal):
        self.journal = journal
        self.root = journal.root
        self.seen = {}
        self.notified = {}

    def resolve(self, name):
        if not name or "\x00" in name or ":" in name[len(Path(name).drive) :]:
            raise ValueError("无效文件名")
        path = (self.root / name).resolve()
        if not path.is_relative_to(self.root) or protected(path.relative_to(self.root)) or path.is_dir():
            raise ValueError("只允许访问项目内的普通非敏感文件")
        return path

    def files(self):
        for folder, dirs, files in os.walk(self.root):
            dirs[:] = sorted(
                d for d in dirs if not protected(Path(d)) and not (Path(folder) / d).is_symlink()
            )
            for f in sorted(files):
                p = Path(folder) / f
                if not protected(Path(f)) and not p.is_symlink():
                    yield p.relative_to(self.root).as_posix()

    def load(self, path):
        if not path.is_file() or path.stat().st_size > MAX_TEXT:
            raise ValueError("文件不存在或超过 2 MB")
        data = path.read_bytes()
        if b"\0" in data:
            raise ValueError("不支持的二进制文件")
        data.decode("utf-8-sig")
        return data, (path.stat().st_mtime_ns, digest(data))

    def read(self, name, offset=1, limit=250):
        path = self.resolve(name)
        if path.suffix.lower() in IMAGES:
            if path.stat().st_size > 5_000_000:
                raise ValueError("图片超过 5 MB")
            return image_content(path.read_bytes())
        data, state = self.load(path)
        self.seen.pop(path, None)
        self.seen[path] = state
        self.notified.pop(path, None)
        if offset < 1 or not 1 <= limit <= 2000:
            raise ValueError("offset 从 1 开始，limit 取 1 到 2000")
        lines = data.decode("utf-8-sig").splitlines()
        result = "\n".join(
            f"{i:4} | {line[:4000]}"
            for i, line in enumerate(lines[offset - 1 : offset - 1 + limit], offset)
        )
        return (
            f"{name} · 共 {len(lines)} 行\n"
            + result[:30000]
            + ("\n[已截断]" if len(result) > 30000 else "")
        )

    def write(self, name, content, old=None, replace_all=False):
        path = self.resolve(name)
        previous = None
        if path.exists():
            previous, state = self.load(path)
            if self.seen.get(path) != state:
                raise ValueError("文件未读或已被外部修改，先重新 read_file")
        elif path in self.seen or old is not None:
            raise ValueError("文件已删除或不存在")
        text = previous.decode("utf-8-sig") if previous else ""
        newline = "\r\n" if "\r\n" in text else "\n"
        content = content.replace("\r\n", "\n").replace("\n", newline)
        if old is not None:
            old = old.replace("\r\n", "\n").replace("\n", newline)
            if not old or not text.count(old):
                raise ValueError("找不到待替换的文本")
            if not replace_all and text.count(old) != 1:
                raise ValueError("匹配结果不唯一，请增加上下文")
            content = text.replace(old, content)
        data = content.encode(
            "utf-8-sig" if previous and previous.startswith(b"\xef\xbb\xbf") else "utf-8"
        )
        if len(data) > MAX_TEXT or b"\0" in data:
            raise ValueError("只接受 2 MB 以内的文本")
        if previous == data:
            return "内容无变化"
        if previous is None and path.exists() or previous is not None and self.load(path)[1] != state:
            raise ValueError("写入前检测到并发修改")
        self.journal.track(path, previous, data)
        atomic_write(path, data)
        self.seen[path] = (path.stat().st_mtime_ns, digest(data))
        self.notified.pop(path, None)
        return f"已写入 {name}，{len(data)} bytes"

    def changed(self):
        for path, state in list(self.seen.items()):
            try:
                now = self.load(path)[1]
            except (OSError, ValueError):
                now = "missing"
            if now != state and self.notified.get(path) != now:
                self.notified[path] = now
                yield f"{path.relative_to(self.root)} 已在外部改动，修改前先重新读取。"

    def mentions(self, prompt):
        for match in MENTION.finditer(prompt):
            name = match[1] or match[2]
            try:
                yield name, self.read(name)
            except (OSError, ValueError) as e:
                yield name, f"引用失败 {e}"

    def context(self):
        names = sorted(p.name for p in self.root.iterdir() if not protected(Path(p.name)))
        lines = [
            f"日期 {date.today()}，工作目录 {self.root}，系统 {os.name}。",
            "项目顶层 " + ", ".join(names[:80]),
        ]
        if (self.root / ".git").exists():
            try:
                result = subprocess.run(
                    ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "status", "-sb"],
                    cwd=self.root,
                    capture_output=True,
                    timeout=3,
                    encoding="utf-8",
                    errors="replace",
                )
                lines.append("Git " + result.stdout[:1500])
            except (OSError, subprocess.TimeoutExpired):
                pass
        if (self.root / "AGENTS.md").is_file():
            lines.append(
                "项目规范\n" + self.load(self.resolve("AGENTS.md"))[0].decode("utf-8-sig")[:10000]
            )
        return "\n".join(lines)
