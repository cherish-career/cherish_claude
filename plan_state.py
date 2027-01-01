"""按会话记录送审版本。只有用户当场批准才会放开本进程的计划限制。"""
import difflib
import json
import re
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path

import permissions
import session

ACTIVE = {"draft", "reviewing", "rejected", "cancelled"}


def read_plan(path: Path) -> str:
    if not permissions.is_plan_file(path, path):
        raise OSError("无效的计划文件")
    try:
        return path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        return ""


def _digest(body: str) -> str:
    return sha256(body.encode("utf-8")).hexdigest()


def _version_path(path: Path, digest: str) -> Path:
    return session.auxiliary_path(f"{path.stem}-{digest}", "plan-versions")


def _version_body(path: Path, digest: str) -> str:
    value = json.loads(path.read_bytes())
    body = value.get("body") if isinstance(value, dict) else None
    if not isinstance(body, str) or _digest(body) != digest:
        raise ValueError("计划版本内容损坏")
    return body


@dataclass(frozen=True)
class Review:
    status: str = "inactive"
    version: int = 0
    digest: str = ""
    rejected_digest: str = ""
    feedback: str = ""

    def __post_init__(self):
        if self.status not in ACTIVE | {"inactive", "approved", "closed"}:
            raise ValueError("计划状态无效")
        if type(self.version) is not int or self.version < 0 or not isinstance(self.feedback, str):
            raise ValueError("计划版本或反馈无效")
        for digest in (self.digest, self.rejected_digest):
            if not isinstance(digest, str) or (digest and not re.fullmatch("[a-f0-9]{64}", digest)):
                raise ValueError("计划版本摘要无效")
        if self.status in {"approved", "reviewing", "rejected"} and not (self.digest and self.version):
            raise ValueError("缺少提交的计划版本")

    @classmethod
    def load(cls, plan: Path):
        path = session.auxiliary_path(plan.stem, "plans")
        if not path.exists():
            return cls()
        try:
            return cls(**json.loads(path.read_bytes()))
        except TypeError as exc:
            raise ValueError("计划状态文件损坏") from exc

    def save(self, plan: Path):
        path = session.auxiliary_path(plan.stem, "plans")
        if self.status == "inactive":
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            session.atomic_write(path, json.dumps(asdict(self), ensure_ascii=False).encode("utf-8"))
        return self

    def check_version(self, plan: Path):
        """旧版获批不代表新内容获批。中断的审批也需要重新走完整审批。"""
        if self.status == "reviewing":
            return replace(self, status="draft")
        if self.status == "approved":
            try:
                body = read_plan(plan)
            except (OSError, UnicodeError):
                body = ""
            if not body or _digest(body) != self.digest:
                return replace(self, status="draft")
        return self

    def start(self, plan: Path, *, user_input=False):
        if self.status in ACTIVE and not (self.status == "cancelled" and user_input):
            return self
        return replace(self, status="draft").save(plan)

    def submit(self, plan: Path, body: str):
        """保留送审原文供复核与 Diff。相同正文只保存一份。"""
        digest = _digest(body)
        if digest == self.rejected_digest:
            return None
        archive = _version_path(plan, digest)
        archive.parent.mkdir(parents=True, exist_ok=True)
        version = self.version + int(digest != self.digest)
        if not archive.exists():
            raw = json.dumps({"version": version, "body": body}, ensure_ascii=False)
            session.atomic_write(archive, raw.encode("utf-8"))
        elif _version_body(archive, digest) != body:
            raise ValueError("已存的计划版本损坏")
        return replace(self, status="reviewing", digest=digest, version=version).save(plan)

    def decide(self, plan: Path, choice: str, feedback: str):
        if self.status != "reviewing" or Review.load(plan) != self:
            raise ValueError("审批记录已变更")
        if choice == "approve":
            if _digest(read_plan(plan)) != self.digest:
                return replace(self, status="draft").save(plan)
            result = replace(self, status="approved", rejected_digest="", feedback="")
        elif choice == "keep" and feedback.strip():
            result = replace(self, status="rejected", rejected_digest=self.digest, feedback=feedback.strip())
        else:
            result = replace(self, status="cancelled")
        return result.save(plan)


def review_diff(plan: Path, body: str) -> str:
    """给审批窗口提供与上次被退回版本的差异。始终还会展示完整正文。"""
    if not plan.is_absolute():
        return ""
    try:
        digest = Review.load(plan).rejected_digest
        if not digest:
            return ""
        previous = _version_body(_version_path(plan, digest), digest)
    except (OSError, ValueError):
        return "上次计划版本不可用，请核对完整正文。"
    return "\n".join(difflib.unified_diff(
        previous.splitlines(), body.splitlines(), "上次退回", "本次送审", lineterm="",
    ))


def paused(path: Path | None) -> bool:
    if path is None or permissions.state.mode != permissions.PLAN:
        return False
    try:
        return Review.load(path).status == "cancelled"
    except (OSError, ValueError):
        return True
