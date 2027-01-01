"""构造发给模型的文件变更、任务进度提醒、后台任务通知和监控事件。"""
import json
import re
from xml.sax.saxutils import escape

from background_jobs import Job, MonitorBatch
from tasks_store import TasksStore
from ui.render import console
from .file_state import ReadFileState


TASK_REMINDER_PREFIX = "task 工具最近没有被使用"


def _wrap(lines: list[str]) -> str:
    return "\n".join(["<system-reminder>", *lines, "</system-reminder>"])


def build_reminder_text(state: ReadFileState) -> str | None:
    """只传路径，模型需要使用最新正文时再调用 read_file。"""
    stale = state.stale_paths()
    missing = state.missing_paths()
    if not stale and not missing:
        return None
    lines = ["以下文件在上次读取后发生了变化，已有内容可能过时。使用前请重新调用 read_file 读取。"]
    lines.extend(f"- {escape(path)}" for path in stale)
    lines.extend(f"- 已删除或移动，先核实路径再操作：{escape(path)}" for path in missing)
    return _wrap(lines)


def build_task_reminder_text(store: TasksStore) -> str:
    """只附带任务摘要，长描述按需通过 task_get 获取。"""
    lines = [
        f"{TASK_REMINDER_PREFIX}。若当前工作需要分步跟踪，请用 task_create 建立待办，"
        "用 task_update 维护进度。简单问答或与当前工作无关时请忽略。",
    ]
    tasks = store.list()
    if tasks:
        lines.append("当前会话的任务列表（仅供参考）")
        for task in tasks:
            title = " ".join(task.subject.split())
            lines.append(f"#{task.id}. [{task.status}] {title}")
    return _wrap(lines)


def build_job_reminder_text(jobs: list[Job], *, announce: bool = True) -> str | None:
    """仅为选中的任务构造通知，不确认送达，也不自动发送日志正文。"""
    blocks = []
    for job in jobs:
        summary = _clean_output(job.summary())
        if announce:
            color = "green" if job.status == "completed" else "red"
            console.print(f"● {job.id} {summary}", style=color, markup=False)
        # 子 Agent 报告可能包含代码和 XML 标签，只当作文本传递。
        result = f"<result>{escape(_clean_output(job.result))}</result>\n" if job.result else ""
        if job.report:
            # 状态字段单独编码，模型生成的正文不能伪造子任务统计或关闭标签。
            report = _clean_output(json.dumps(job.report, ensure_ascii=False))
            result += f"<agent-report>{escape(report)}</agent-report>\n"
        blocks.append(
            "<task-notification>\n"
            f"<task-id>{job.id}</task-id>\n"
            f"<task-type>{job.kind}</task-type>\n"
            f"<output-file>{escape(str(job.log_path))}</output-file>\n"
            f"<status>{job.status}</status>\n"
            f"<summary>{escape(summary)}，可用 read_file 读取输出文件。</summary>\n"
            f"{result}"
            "</task-notification>"
        )
    return "\n\n".join(blocks) or None


def _clean_output(text: str) -> str:
    """替换无法写进 XML 的控制字符，避免终端执行来自命令输出的转义序列。"""
    return re.sub(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f-\x9f\ufffe\uffff]", "�", text)


def build_monitor_event_text(batches: list[MonitorBatch], *, announce: bool = True) -> str | None:
    blocks = []
    for batch in batches:
        description = _clean_output(batch.job.description)
        events = _clean_output("\n".join(batch.coalesced_events()))
        omitted = ""
        if batch.dropped:
            omitted = f"<dropped>另有 {batch.dropped} 条事件被省略，请缩小监控范围。</dropped>\n"
        if announce:
            notice = f"● {batch.id} 监控「{description}」收到 {len(batch.events)} 条事件"
            if batch.dropped:
                notice += f"（另有 {batch.dropped} 条被省略）"
            console.print(notice, style="cyan", markup=False)
        blocks.append(
            "<monitor-event>\n"
            f"<task-id>{batch.id}</task-id>\n"
            f"<description>{escape(description)}</description>\n"
            f"<events>\n{escape(events)}\n</events>\n"
            f"{omitted}"
            "</monitor-event>"
        )
    return "\n\n".join(blocks) or None


def build_job_notifications(updates: list[Job | MonitorBatch], *, announce: bool = True) -> str | None:
    """完成通知和监控事件可以共用一次模型请求。"""
    jobs = [item for item in updates if isinstance(item, Job)]
    batches = [item for item in updates if isinstance(item, MonitorBatch)]
    sections = (
        build_job_reminder_text(jobs, announce=announce),
        build_monitor_event_text(batches, announce=announce),
    )
    return "\n\n".join(section for section in sections if section) or None
