"""未完成输入独立保存。恢复时只回填输入框，不自动重放工具。"""
import json
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from pydantic_ai.messages import ModelMessagesTypeAdapter

import session
from privacy import redact

PARTIAL_LIMIT = 16_384


def repair_prefix(session_id: str) -> tuple[bytes, list]:
    """遇到损坏立即停止，只接受最后一条工具全部完成的回复及其之前的消息。"""
    path = session.session_file(session_id)
    session._check_regular(path)
    original = path.read_bytes()
    messages = []
    boundary = 0
    for line in original.split(b"\n"):
        if not line.strip():
            continue
        try:
            message, = ModelMessagesTypeAdapter.validate_json(b"[" + line + b"]")
        except ValueError:
            break
        if not messages and message.kind != "request":
            break
        messages.append(message)
        if message.kind == "response" and not message.tool_calls:
            boundary = len(messages)
    if not boundary:
        raise ValueError("损坏前没有完整的对话")
    return original, messages[:boundary]


def repair(session_id: str, original: bytes, history: list) -> Path:
    """用户确认后先备份原件，期间其他终端的修改不能丢失。"""
    from file_history import FileHistory

    with session.session_lock(session_id), session.session_lock(session_id, "write"):
        path = session.session_file(session_id)
        session._check_regular(path)
        if path.read_bytes() != original:
            raise ValueError("会话在确认期间发生变化")
        backup = session.auxiliary_path(f"{session_id}-{uuid4().hex}", "repairs")
        backup.parent.mkdir(parents=True, exist_ok=True)
        session.atomic_write(backup, original)
        checkpoints = FileHistory(session_id)
        invalid = next((
            cp for cp in checkpoints.checkpoints if cp.archive_name is None and cp.history_index > len(history)
        ), None)
        session.atomic_write(path, session._serialize(history).encode("utf-8"))
        if invalid is not None:
            try:
                checkpoints.drop_from(invalid)
            except (OSError, ValueError):
                session.atomic_write(path, original)
                raise
        return backup


def _digest(history: list) -> str:
    return sha256(session._serialize(history).encode("utf-8")).hexdigest()


def load(session_id: str) -> tuple[list, str, str]:
    """有待补写的已完成轮次时，核对旧历史后补写。中断输入与部分输出不写入正常历史。"""
    path = session.auxiliary_path(session_id, "recovery")
    if not path.is_file():
        return session.load_history(session_id), "", ""
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or not isinstance(data.get("prompt"), str):
        raise ValueError("恢复记录损坏")
    dest = session.session_file(session_id)
    history = session.load_history(session_id) if dest.is_file() and dest.stat().st_size else []
    if data.get("pending"):
        if not isinstance(data["pending"], str):
            raise ValueError("待写入的对话记录损坏")
        pending = session._parse_history(data["pending"].encode("utf-8"))
        if _digest(history) == data.get("base"):
            if _digest(history + pending) != data.get("result"):
                raise ValueError("待写入的历史内容发生变化")
            session.append_messages(session_id, pending, expected=history)
            history.extend(pending)
        elif _digest(history) != data.get("result"):
            raise ValueError("恢复期间其他终端已修改会话")
        path.unlink(missing_ok=True)
        return history, "", ""
    if _digest(history) != data.get("base"):
        return history, "", ""  # 进程可能在提交 JSONL 后、清除标记前退出。
    return history, data["prompt"], str(data.get("partial", ""))[:PARTIAL_LIMIT]


@dataclass
class TurnStore:
    """在内存记录提交边界。进程退出时由文件锁和独立日志完成交接。"""
    session_id: str
    saved: int = 0
    _lease: object = field(default=None, repr=False)
    _record: dict = field(default_factory=dict, repr=False)

    def flush(self, history: list) -> None:
        if self.saved == len(history):
            return
        session.append_messages(self.session_id, history[self.saved:], expected=history[:self.saved])
        self.saved = len(history)
        path = session.auxiliary_path(self.session_id, "recovery")
        if not self._record and path.is_file():
            # 上轮补写成功。保留独立的中断输入，直至用户再次发送。
            data = json.loads(path.read_bytes())
            if isinstance(data, dict) and data.get("pending"):
                path.unlink(missing_ok=True)

    def _save(self):
        path = session.auxiliary_path(self.session_id, "recovery")
        path.parent.mkdir(parents=True, exist_ok=True)
        session.atomic_write(path, json.dumps(self._record, ensure_ascii=False).encode("utf-8"))

    def verify(self, history: list) -> str:
        expected = _digest(history)
        path = session.session_file(self.session_id)
        session._check_regular(path)
        if path.exists() or history:
            raw = path.read_bytes()
            if sha256(raw.replace(b"\r\n", b"\n")).hexdigest() != expected:
                current = session._parse_history(raw) if raw else []
                if _digest(current) != expected:
                    raise ValueError("会话已被外部修改，请重新恢复")
        return expected

    def begin(self, history: list, prompt: str, is_system: bool) -> None:
        lease = session.session_lock(self.session_id)
        lease.__enter__()
        self._lease = lease
        try:
            self.flush(history)
            base = self.verify(history)
            if not is_system:
                self._record = {"prompt": redact(prompt), "base": base}
                self._save()
        except BaseException:
            self.release()
            raise

    def rebased(self, history: list) -> None:
        self.saved = len(history)
        if self._record:
            self._record["base"] = _digest(history)
            self._save()

    def release(self):
        self._record = {}
        if self._lease is not None:
            lease, self._lease = self._lease, None
            lease.__exit__(None, None, None)

    def finish(self, history: list, partial_text: str | None = None) -> None:
        try:
            if self.saved < len(history):
                # 主文件暂时无法写入，仍尽力保留已经成功的模型回答。
                self._record.update(
                    prompt=self._record.get("prompt", "后台结果"),
                    pending=session._serialize(history[self.saved:]),
                    base=_digest(history[:self.saved]), result=_digest(history),
                )
                self._save()
            elif self._record:
                if partial_text is None:
                    session.auxiliary_path(self.session_id, "recovery").unlink(missing_ok=True)
                else:
                    self._record["partial"] = redact(partial_text)[:PARTIAL_LIMIT]
                    self._save()
        finally:
            self.release()
