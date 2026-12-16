"""Append-only project journals. A checkpoint starts before the first model call."""

import hashlib
import json
import os
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from pydantic_ai.messages import ModelMessagesTypeAdapter as Messages


def digest(data: bytes):
    return hashlib.sha256(data).hexdigest()


def atomic_write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        if path.exists():
            tmp.chmod(path.stat().st_mode)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@dataclass
class Turn:
    prompt: str
    old_tasks: dict
    messages: list = field(default_factory=list)
    changes: dict = field(default_factory=dict)
    summary: bool = False


class Journal:
    def __init__(self, config, sid=None):
        self.root = config.root
        self.base = config.home / "projects" / digest(os.fsencode(self.root))[:20]
        self.sessions = self.base / "sessions"
        self.sessions.mkdir(parents=True, exist_ok=True)
        self.sid = sid or uuid.uuid4().hex
        if not re.fullmatch("[0-9a-f]{32}", self.sid):
            raise ValueError("无效会话编号")
        self.file = self.sessions / (self.sid + ".jsonl")
        self.plan = self.base / "plans" / (self.sid + ".md")
        self.versions = self.base / "versions"
        self.turns: list[Turn] = []
        self.tasks = {}
        self.usage = [0, 0, 0]  # requests, input_tokens, output_tokens
        if sid:
            with self.file.open(encoding="utf-8") as stream:
                for line in stream:
                    if line.strip():
                        self.apply(json.loads(line))

    def choices(self):
        result = []
        for f in sorted(self.sessions.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                with f.open(encoding="utf-8") as stream:
                    # A /btw or a background worker may account usage before the first main turn.
                    title = next(
                        (
                            row["prompt"]
                            for line in stream
                            if line.strip() and (row := json.loads(line)).get("op") == "begin"
                        ),
                        None,
                    )
                if title is None:
                    continue
                result.append((f.stem, title[:60]))
            except (ValueError, KeyError, OSError):
                continue
        return result

    def record(self, op, **values):
        row = {"op": op, **values}
        with self.file.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        self.apply(row)

    def apply(self, row):
        op = row["op"]
        if op == "begin":
            self.turns.append(Turn(row["prompt"], self.tasks.copy(), summary=row.get("summary", False)))
        elif op == "finish":
            self.turns[-1].messages = Messages.validate_json(json.dumps(row["messages"]))
        elif op == "cost":
            self.usage = [a + b for a, b in zip(self.usage, row["usage"], strict=True)]
        elif op == "tasks":
            self.tasks = row["tasks"]
        elif op == "change":
            changes = self.turns[-1].changes
            changes.setdefault(row["name"], [row["before"], None])[1] = row["after"]
        elif op == "rewind":
            idx = row["index"]
            if row["what"] in ("files", "both"):
                for t in self.turns[idx:]:
                    t.changes.clear()
            if row["what"] in ("chat", "both"):
                self.tasks = self.turns[idx].old_tasks
                del self.turns[idx:]

    def history(self):
        out = []
        for turn in self.turns:
            if turn.summary and turn.messages:
                out.clear()
            out.extend(turn.messages)
        return out

    def finish(self, messages):
        self.record("finish", messages=json.loads(Messages.dump_json(messages)))

    def track(self, path, old, new):
        before = digest(old) if old is not None else None
        if before and not (self.versions / before).exists():
            atomic_write(self.versions / before, old)
        self.record(
            "change", name=path.relative_to(self.root).as_posix(), before=before, after=digest(new)
        )

    def rewind(self, index, what, workspace):
        if not 0 <= index < len(self.turns) or what not in ("files", "chat", "both"):
            raise ValueError("请选择存在的轮次与 files / chat / both")
        pending = {}
        if what != "chat":
            for turn in reversed(self.turns[index:]):
                for name, (before, after) in turn.changes.items():
                    path = workspace.resolve(name)
                    current = (
                        pending[path]
                        if path in pending
                        else (path.read_bytes() if path.exists() else None)
                    )
                    if current is None or digest(current) != after:
                        raise ValueError(f"{name} 有外部改动，停止回退，未覆盖文件")
                    prior = (self.versions / before).read_bytes() if before else None
                    if before and digest(prior) != before:
                        raise ValueError("备份校验失败")
                    pending[path] = prior
            for path, data in pending.items():
                if data is None:
                    path.unlink()
                else:
                    atomic_write(path, data)
        self.record("rewind", index=index, what=what)
        workspace.seen.clear()
        return len(pending)
