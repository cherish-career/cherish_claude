"""文件读写与编辑共用会话中的读取记录和文件版本校验。"""
import re
from codecs import BOM_UTF8
from contextlib import nullcontext
from pathlib import Path

from pydantic_ai import BinaryContent, RunContext
from pydantic_ai.exceptions import ModelRetry

import images
from settings import env_int
from ..pages import PageError, read_page
from background_jobs import JobRegistry
from ..deps import AgentDeps
from ..file_state import FILE_WRITES, ReadFileState, read_versioned, save_versioned


DEFAULT_MAX_LINES = 2000


def _with_line_numbers(content: str, start_line: int = 1) -> str:
    """只给返回给模型的文本加行号，保留文件原文用于精确替换。"""
    lines = content.splitlines()
    if not lines:
        return "(空文件)"
    width = len(str(start_line + len(lines) - 1))
    return "\n".join(f"{i:>{width}}\t{line}" for i, line in enumerate(lines, start_line))


def read_file(
    ctx: RunContext[AgentDeps], path: str, offset: int = 1, limit: int | None = None,
    char_offset: int = 0,
) -> str | BinaryContent:
    """读取 UTF-8 文本或 PNG、JPEG、GIF、WebP 图片。

    用户给出截图路径时用此工具查看。图片整张返回，忽略行范围，不登记为已读文本。
    文本返回带行号的内容。编辑时请去掉行号和分隔制表符。

    Args:
        path: 文件路径。
        offset: 起始行号，从 1 开始。
        char_offset: 超长行内从 0 开始的字符位置，根据续读提示传入。
        limit: 本次最多读取的行数，省略时最多 2000 行。
    """
    if images.is_image(path):
        try:
            return images.load_image(path)
        except FileNotFoundError:
            raise ModelRetry(f"图片 {path} 不存在，请确认路径或换一个文件")
        except (OSError, ValueError) as exc:
            return f"错误：无法读取图片 {path} ({exc})"

    if char_offset < 0 or offset < 1 or (limit is not None and limit < 1):
        raise ModelRetry("offset 和 limit 必须为正整数，第一行的 offset 为 1")
    try:
        return read_and_register(
            ctx.deps.read_file_state, path, offset, limit, skip_unchanged=True,
            job_registry=getattr(ctx.deps, "job_registry", None), char_offset=char_offset,
        )
    except FileNotFoundError:
        raise ModelRetry(f"文件 {path} 不存在，请确认路径或换一个文件")
    except (IsADirectoryError, PermissionError) as e:
        if isinstance(e, IsADirectoryError) or Path(path).is_dir():
            raise ModelRetry(f"{path} 是一个目录，请指定目录下的具体文件")
        raise ModelRetry(f"没有权限读取 {path}，请换一个可读的文件")
    except UnicodeDecodeError:
        return f"错误：无法按 UTF-8 文本读取 {path}"
    except PageError as exc:
        raise ModelRetry(str(exc)) from exc


def read_and_register(
    state: ReadFileState, path: str, offset: int = 1, limit: int | None = None,
    *, skip_unchanged: bool = False, job_registry: JobRegistry | None = None,
    char_offset: int = 0, budget: int | None = None,
) -> str:
    """工具读取和 @ 引用共用版本校验、分段与登记。显式 @ 每次都附上本轮的正文。"""
    is_log = job_registry is not None and job_registry.owns_log(path)
    page = read_page(path, offset, limit or DEFAULT_MAX_LINES, char_offset,
                     budget if budget is not None else env_int("READ_CHARS", 32000), log=is_log)
    record = state.get(path)
    if (not is_log and skip_unchanged and record and record["offset"] == offset
            and record["limit"] == limit and record["start_char"] == page.start
            and record["content"] == page.text and state.matches(record, page.version)):
        return "文件内容没有变化，请参考上次 read_file 的结果，不必重复读取"
    if offset > page.total and (page.total or offset > 1):
        return f"警告：文件只有 {page.total} 行，但 offset 是 {offset}，没有内容可读"
    if not page.text and page.truncated:
        raise ValueError("本次读取预算不足，请缩小引用范围")
    if not is_log:
        state.record(path, page.text, offset, limit, version=page.version,
                     complete=page.start == 0 and not page.truncated, start_char=page.start)
        state.get(path)["char_offset"] = char_offset
    result = _with_line_numbers(page.text, offset)
    if page.truncated and (limit is None or page.next_line < offset + limit):
        result += f"\n\n（文件共 {page.total} 行，用 offset={page.next_line}, char_offset={page.column} 继续读取）"
    return result


def _checked_file(state: ReadFileState, path: str):
    """权限检查已通过。这里独立检查本次编辑依据的文件版本。"""
    record = state.get(path)
    if record is None:
        raise ModelRetry(f"还没读过 {path}，请先用 read_file 读取它再修改")
    try:
        raw, version = read_versioned(path)
    except FileNotFoundError:
        raise ModelRetry(f"{path} 已不存在，无法修改")
    except (IsADirectoryError, PermissionError):
        raise ModelRetry(f"无法读取 {path}，请确认路径和访问权限")
    if not state.matches(record, version):
        raise ModelRetry(f"{path} 在你读取之后被改动过，请重新 read_file 拿到最新内容再修改")
    return record, raw, version


def _save(deps, path, data, version, snapshot, *, complete=True, start_char=0) -> str | None:
    """写入成功后才更新读取记录。局部编辑不会扩大已读范围。"""
    from memory import store
    from privacy import redact

    if store.is_memory_path(path):
        body = data.decode("utf-8-sig")
        if redact(body) != body:
            return "错误：记忆包含疑似凭据，请移除敏感内容"
    history = getattr(deps, "file_history", None)
    try:
        # 两个写工具共用这个落盘入口，备份在校验通过后、真正修改前进行。
        with FILE_WRITES, (history.track_edit(path, data) if history is not None else nullcontext()):
            new_version = save_versioned(path, data, version)
    except FileExistsError:
        raise ModelRetry(f"{path} 已被创建，请先用 read_file 读取它")
    except FileNotFoundError:
        raise ModelRetry(f"文件或目录不存在，无法写入 {path}，请确认路径")
    except PermissionError:
        raise ModelRetry(f"没有权限写入 {path}，请换一个可写的路径")
    except OSError as e:
        return f"错误：写入 {path} 失败 ({e})"
    deps.read_file_state.record(path, snapshot, version=new_version, complete=complete, start_char=start_char)
    return None


def edit_file(
    ctx: RunContext[AgentDeps], path: str, old_string: str, new_string: str, replace_all: bool = False
) -> str:
    """对已读文件做精确替换。传原文片段，不带 read_file 的行号，保留缩进。

    Args:
        path: 要编辑的文件路径。
        old_string: 已读到的非空原文。默认必须在整个文件中唯一。
        new_string: 替换后的文本，传空字符串可删除原文片段。
        replace_all: 为 true 时替换所有匹配项，需要先读到全部匹配位置。
    """
    if not old_string or old_string == new_string:
        raise ModelRetry("old_string 不能为空，且新旧内容必须不同")
    state = ctx.deps.read_file_state
    record, raw, version = _checked_file(state, path)
    content = raw.decode("utf-8-sig")
    # 模型拿到的行间分隔符为 LF。把传入片段转换成文件的换行格式，未改动的部分原样保留。
    match = re.search(r"\r\n|\r|\n", content)
    newline = match.group() if match else "\n"
    old = re.sub(r"\r\n|\r|\n", newline, old_string)
    new = re.sub(r"\r\n|\r|\n", newline, new_string)
    if old == new:
        raise ModelRetry("新旧内容相同，这次编辑没有任何改动")

    first = content.find(old)
    if first == -1:
        raise ModelRetry("old_string 在文件中找不到，请核对原文、空格和缩进")
    # 两个匹配可能重叠，单看 count() 会漏掉。检查首末位置是否都在读过的范围内。
    last = content.rfind(old)
    if first != last and not replace_all:
        raise ModelRetry("old_string 在文件中出现多次，请补充上下文使它唯一，或传 replace_all=true")
    start = record["start_char"]
    if first < start or last + len(old) > start + len(record["content"]):
        raise ModelRetry("有匹配项位于上次读取范围之外，请用 read_file 读取包含所有待改位置的范围")

    # 只替换已读片段，前后未读部分逐字保留。
    count = record["content"].count(old)
    snapshot = record["content"].replace(old, new)
    updated = content[:start] + snapshot + content[start + len(record["content"]):]
    encoding = "utf-8-sig" if raw.startswith(BOM_UTF8) else "utf-8"
    error = _save(
        ctx.deps, path, updated.encode(encoding), version, snapshot,
        complete=record["complete"], start_char=start,
    )
    return error or f"已编辑 {path}（替换 {count} 处）"


def write_file(ctx: RunContext[AgentDeps], path: str, content: str) -> str:
    """新建 UTF-8 文件或整体重写。覆盖已有文件前须完整读过，局部修改优先使用 edit_file。"""
    state = ctx.deps.read_file_state
    version = None
    encoding = "utf-8"
    if Path(path).exists():
        record, raw, version = _checked_file(state, path)
        if not record["complete"]:
            raise ModelRetry("只读取了文件的一部分，请从第一行用足够大的 limit 完整读取后再覆盖")
        if raw.startswith(BOM_UTF8):
            encoding = "utf-8-sig"
    error = _save(ctx.deps, path, content.encode(encoding), version, content)
    return error or f"已写入 {path}"
