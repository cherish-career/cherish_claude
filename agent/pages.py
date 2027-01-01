"""流式读取并计算原文件版本。只把可见区间登记为可编辑。"""
import codecs
import os
from dataclasses import dataclass
from hashlib import sha256

from settings import env_int


class PageError(ValueError):
    pass


@dataclass
class Page:
    text: str
    version: tuple[int, bytes]
    start: int
    total: int
    next_line: int
    column: int
    truncated: bool


def read_page(path: str, offset: int, limit: int, column: int, budget: int, *, log=False) -> Page:
    hash_ = sha256()
    decoder = codecs.getincrementaldecoder("utf-8-sig")("strict")
    selected = []
    position = col = start = 0
    line = 1
    remaining = min(env_int("READ_CHARS", 32000), budget)
    # UTF-8 字节上限是保守估计。行号、制表符也计入预算。
    tokens = env_int("READ_TOKENS", 32768)
    more = False
    continuation = (offset, column)
    with open(path, "rb") as file:
        if log:
            try:
                while block := file.read(65536):
                    decoder.decode(block)
                decoder.decode(b"", final=True)
                decoder.reset()
            except UnicodeDecodeError:
                decoder = codecs.getincrementaldecoder("oem" if os.name == "nt" else "utf-8")("replace")
            file.seek(0)
        pending = ""
        while True:
            raw = file.read(65536)
            hash_.update(raw)
            data = pending + decoder.decode(raw, final=not raw)
            pending = ""
            if raw and data.endswith("\r"):
                pending, data = "\r", data[:-1]
            for part in data.splitlines(keepends=True):
                ending = part.endswith(("\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"))
                if not more and line >= offset:
                    skip = max(0, column - col) if line == offset else 0
                    text = part[skip:]
                    if line == offset and ending and skip >= len(part) and column:
                        raise PageError("char_offset 超出了这一行")
                    if text:
                        if not selected:
                            start = position + skip
                        if line >= offset + limit:
                            more = True
                        else:
                            overhead = len(str(offset + limit)) + 1 if col == 0 or skip else 0
                            remaining -= overhead
                            tokens -= overhead
                            visible = text[:max(0, remaining)].encode()[:max(0, tokens)].decode("utf-8", "ignore")
                            if len(visible) < len(text) and visible.endswith("\r") and text[len(visible)] == "\n":
                                visible = visible[:-1]
                            remaining -= len(visible)
                            tokens -= len(visible.encode())
                            selected.append(visible)
                            more = len(visible) < len(text)
                            continuation = ((line + 1, 0) if ending and not more
                                            else (line, col + skip + len(visible)))
                position += len(part)
                col += len(part)
                if ending:
                    line += 1
                    col = 0
            if not raw:
                break
        stamp = os.fstat(file.fileno()).st_mtime_ns
    if column and not selected:
        raise PageError("char_offset 超出了这一行")
    return Page("".join(selected), (stamp, hash_.digest()), start, line - 1 + bool(col),
                *continuation, more)
