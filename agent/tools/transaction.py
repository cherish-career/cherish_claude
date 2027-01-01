"""一组关联写入共享预检、历史登记和异常回滚。进程外的更改始终优先保留。"""
from codecs import BOM_UTF8
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelRetry
from typing_extensions import TypedDict

from workspace_access import long_path, path_allowed
from ..deps import AgentDeps
from ..file_state import FILE_WRITES, read_versioned, save_versioned
from .file import _checked_file


class ProposedFile(TypedDict):
    path: str
    content: str


@dataclass
class _Write:
    path: str
    content: str
    before: bytes | None
    expected: tuple[int, bytes] | None
    data: bytes
    saved: tuple[int, bytes] | None = None


def _prepare(state, files: list[ProposedFile]) -> list[_Write]:
    if not 2 <= len(files) <= 12:
        raise ModelRetry("一次事务需要 2 到 12 个关联文件")
    changes = []
    touched = set()
    for item in files:
        target = long_path(Path(item["path"]))
        if (not path_allowed(target) or target.resolve() != target
                or target in touched or not target.parent.is_dir()):
            raise ModelRetry("请检查目标文件的目录、权限和重复路径，事务不支持链接")
        touched.add(target)
        path = str(target)
        before = expected = None
        if target.exists():
            record, before, expected = _checked_file(state, path)
            if not record["complete"]:
                raise ModelRetry(f"请先完整读取 {path} 再提交")
        elif state.get(path) is not None:
            raise ModelRetry(f"{path} 已被删除或移动，已取消整组写入，请核对路径")
        encoding = "utf-8-sig" if before and before.startswith(BOM_UTF8) else "utf-8"
        changes.append(_Write(path, item["content"], before, expected, item["content"].encode(encoding)))
    return changes


def _rollback(changes: list[_Write]) -> None:
    conflicts = []
    for change in reversed(changes):
        if change.saved is None:
            continue
        try:
            target = Path(change.path)
            if not path_allowed(target) or target.resolve() != target:
                raise ValueError
            if change.before is None:
                if read_versioned(change.path)[1] != change.saved:
                    raise ValueError
                target.unlink()
            else:
                save_versioned(change.path, change.before, change.saved)
        except (OSError, ValueError, ModelRetry):
            conflicts.append(change.path)
    if conflicts:
        raise ModelRetry("事务未完成，部分文件已变化或无法回滚，请手动核对：" + "、".join(conflicts))


def commit_edits(ctx: RunContext[AgentDeps], files: list[ProposedFile]) -> str:
    """将 2 至 12 个必须一起成功的 UTF-8 文件写入，失败时回滚本次变更。

    每项包含 path 和完整 content。已有文件须先完整 read_file。仅限项目或明确允许的目录。
    """
    state = ctx.deps.read_file_state
    history = getattr(ctx.deps, "file_history", None)
    try:
        with FILE_WRITES, ExitStack() as backups:
            changes = _prepare(state, files)
            if history is not None:
                for change in changes:
                    backups.enter_context(history.track_edit(change.path, change.data))
            try:
                for change in changes:
                    if not path_allowed(change.path) or Path(change.path).resolve() != Path(change.path):
                        raise ModelRetry("提交期间路径已发生变化")
                    change.saved = save_versioned(change.path, change.data, change.expected)
            except BaseException:
                _rollback(changes)
                raise
            for change in changes:
                state.record(change.path, change.content, version=change.saved)
    except (OSError, ValueError) as exc:
        raise ModelRetry(f"事务未提交（{type(exc).__name__}）。请检查目录、权限并重新读取相关文件。") from exc
    return f"已提交 {len(changes)} 个文件：" + "、".join(item["path"] for item in files)
