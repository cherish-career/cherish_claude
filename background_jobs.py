"""会话内管理命令、子 Agent 和监控。恢复状态及待发通知，绝不重放命令。"""
from __future__ import annotations

import asyncio
import logging
import os
import secrets
import signal
import string
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from threading import RLock
from typing import Literal

from job_storage import JobLog, load_jobs, save_job, windows_process_active
from privacy import redact, sanitize
from settings import env_int


JOBS_ROOT = Path.home() / ".my-claude-code" / "jobs"
JobKind = Literal["shell", "agent", "monitor"]
JobStatus = Literal["running", "completed", "failed", "killed"]
_STATUS_TEXT = {"running": "运行中", "completed": "执行成功", "failed": "执行失败", "killed": "已被终止"}
_KIND_TEXT = {"shell": "后台命令", "agent": "子 Agent", "monitor": "监控"}

EVENT_WINDOW = 10.0
MAX_EVENTS_PER_WINDOW = 20
MAX_PENDING_EVENTS = 200
MAX_DROPPED_EVENTS = 100
MAX_EVENT_CHARS = 500


@dataclass
class _Capacity:
    """父任务和所有分支共用进程计数，排队的 Agent 不占进程槽。"""
    processes: int = 0
    process_limit: int = field(default_factory=lambda: env_int("MAX_PROCESSES", 8))
    concurrency: int = field(default_factory=lambda: env_int("SUBAGENT_CONCURRENCY", 3))
    queue_size: int = field(default_factory=lambda: env_int("SUBAGENT_QUEUE", 16, 0))
    slots: asyncio.Semaphore = field(init=False)

    def __post_init__(self):
        self.slots = asyncio.Semaphore(self.concurrency)


def _new_job_id(prefix: str) -> str:
    # 恢复会话时不依赖内存中的计数器，创建日志时还会检查重名。
    return prefix + "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(8))


def decode_log(data: bytes) -> str:
    """Python 等程序常输出 UTF-8，而 Windows 的 cmd 内置命令默认使用本机 OEM 代码页。"""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("oem" if os.name == "nt" else "utf-8", errors="replace")


@dataclass
class Job:
    id: str
    kind: JobKind
    description: str
    log_path: Path
    status: JobStatus = "running"
    returncode: int | None = None
    notified: bool = False
    background: bool = True
    kill_func: Callable[[], None] | None = field(default=None, repr=False)
    # 完成和转后台都可以让前台工具立即返回。
    foreground_done: asyncio.Event = field(default_factory=asyncio.Event, repr=False, compare=False)
    # 已尝试的通知随下一轮补发，避免空闲时每秒唤醒一次模型。
    notification_attempted: bool = False
    # 子 Agent 的最终报告随完成通知发送。shell 只提供日志路径。
    result: str | None = None
    # monitor 在进程运行期间就能推送多批事件。累计省略数只增不减，用于自动停机。
    pending_events: list[str] = field(default_factory=list)
    dropped_events: int = 0
    dropped_total: int = 0
    window_start: float = 0.0
    window_count: int = 0
    queued: bool = False
    report: dict = field(default_factory=dict)
    # None 允许未被其他任务预留的路径，空元组禁用文件写工具。
    write_scope: tuple[Path, ...] | None = None
    owner: JobRegistry | None = field(default=None, repr=False, compare=False)
    log: JobLog | None = field(default=None, repr=False, compare=False)

    def summary(self) -> str:
        detail = "排队中" if self.queued else _STATUS_TEXT[self.status]
        if self.returncode is not None:
            detail += f"，exit code {self.returncode}"
        return f"{_KIND_TEXT[self.kind]}「{self.description}」{detail}"

    def push_event(self, line: str) -> None:
        """只限制发给模型的事件。原始行已经写进任务日志。"""
        now = time.monotonic()
        if not self.window_count or now - self.window_start >= EVENT_WINDOW:
            self.window_start = now
            self.window_count = 0
        self.window_count += 1
        if self.window_count > MAX_EVENTS_PER_WINDOW or len(self.pending_events) >= MAX_PENDING_EVENTS:
            self.dropped_events += 1
            self.dropped_total += 1
            return
        self.pending_events.append(line[:MAX_EVENT_CHARS])
        self.persist()

    def persist(self) -> None:
        if self.owner is not None:
            self.owner.save(self)

    def mark_attempted(self) -> None:
        self.notification_attempted = True

    def confirm_notification(self) -> None:
        self.notified = True
        self.persist()


def check_write_scope(job: Job, args: dict) -> str | None:
    """权限检查之外，保证同一父会话的协作范围不交叉。目录包含其子路径。"""
    if job.owner is None:
        return None
    try:
        target = Path(args["path"]).resolve()
    except (KeyError, TypeError, ValueError, OSError, RuntimeError):
        return "无法确认子任务写入范围。"
    if job.write_scope is not None and not any(target.is_relative_to(p) for p in job.write_scope):
        return "该路径超出本子任务分配的写入范围，请向主任务汇报。"
    for peer in job.owner.running():
        if peer is not job and any(target.is_relative_to(p) for p in peer.write_scope or ()):
            return f"路径已由子任务 {peer.id} 负责，请勿重复编辑。"
    return None


@dataclass(frozen=True)
class MonitorBatch:
    """某一次模型请求前看到的事件快照。每轮只确认最后一次快照覆盖的队首。"""

    job: Job
    events: tuple[str, ...]
    dropped: int

    @property
    def id(self) -> str:
        return self.job.id

    def coalesced_events(self) -> list[str]:
        """相邻的重复行只展示一次。实际确认仍以原始事件条数为准。"""
        lines = []
        for line, repeated in groupby(self.events):
            count = sum(1 for _ in repeated)
            lines.append(line if count == 1 else f"{line}（连续 {count} 次）")
        return lines

    def since(self, previous: MonitorBatch) -> MonitorBatch:
        """同一轮工具调用后，只追加上次请求以来的增量，保留内容相同的两行。"""
        return MonitorBatch(
            self.job, self.events[len(previous.events):], self.dropped - previous.dropped
        )

    def mark_attempted(self) -> None:
        self.job.mark_attempted()

    def confirm_notification(self) -> None:
        # 请求期间进程仍在写入。队尾的新事件和新产生的省略计数留给下次。
        del self.job.pending_events[:len(self.events)]
        self.job.dropped_events -= self.dropped
        self.job.notification_attempted = False
        self.job.persist()


def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    """只处理本次启动的进程组。Windows 下只杀 cmd.exe 会留下实际运行的程序。"""
    if proc.returncode is not None:
        return
    if os.name == "nt":
        taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
        try:
            result = subprocess.run(
                [str(taskkill), "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=5,
            )
            if result.returncode:
                raise OSError(f"无法终止进程树（taskkill 返回 {result.returncode}）")
        except (OSError, subprocess.TimeoutExpired):
            # 命令可能在 taskkill 启动前自行退出，而 asyncio 的退出回调还在排队。
            if proc.returncode is None and windows_process_active(proc.pid, wait_ms=100):
                raise
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


class JobRegistry:
    def __init__(self, session_id: str, *, parent: Job | None = None):
        self.session_id = session_id
        self._parent = parent
        self._log_parts = (session_id, parent.id) if parent else (session_id,)
        self._jobs: dict[str, Job] = {}
        self._watchers: set[asyncio.Task] = set()
        self._lock = RLock()
        self._capacity = parent.owner._capacity if parent else _Capacity()
        self._starting = 0
        self._closed = False
        self._storage_warning = False
        if parent is None:
            self._restore()

    def __deepcopy__(self, memo):
        """运行中的进程句柄、锁和通知归原注册表所有，状态快照只保留同一引用。"""
        memo[id(self)] = self
        return self

    @property
    def busy(self) -> bool:
        """回退前连同启动中、排队中和正在收尾的任务一起检查。"""
        return bool(self._starting or self.running() or any(not w.done() for w in self._watchers))

    def save(self, job: Job) -> None:
        """退出和确认可能由不同线程触发。保存失败时任务仍能在内存中完成。"""
        if self._parent is not None:
            # 分支内的命令由本分支消费，不能重启后再次通知主会话。
            return
        with self._lock:
            try:
                if self._directory() != job.log_path.parent:
                    raise OSError("任务目录已变更")
                save_job(job.log_path, {
                    "owner": os.getpid(),
                    "description": redact(job.description)[:2048],
                    "status": job.status,
                    "returncode": job.returncode,
                    "notified": job.notified,
                    "background": job.background,
                    "result": redact(job.result) if job.result else None,
                    "report": sanitize(job.report),
                    "pending_events": [redact(s) for s in job.pending_events],
                    "dropped": job.dropped_events,
                })
            except (OSError, ValueError, TypeError, RuntimeError):
                if not self._storage_warning:
                    logging.getLogger(__name__).warning("后台任务状态保存失败，重启后可能缺少通知。")
                    self._storage_warning = True

    def _restore(self) -> None:
        try:
            directory = self._directory()
            if not directory.is_dir():
                return
            for job_id, path, record in load_jobs(directory):
                description = record.get("description")
                status = record.get("status")
                events = record.get("pending_events", [])
                if (not isinstance(description, str) or not isinstance(status, str)
                        or status not in _STATUS_TEXT or not isinstance(events, list)
                        or not all(isinstance(line, str) for line in events)):
                    continue
                kind = {"a": "agent", "b": "shell", "m": "monitor"}[job_id[0]]
                job = Job(job_id, kind, redact(description)[:2048], path, status=status, owner=self)
                job.background = record.get("background") is True
                job.notified = record.get("notified") is True
                job.notification_attempted = True  # 先等用户主动提问，避免重启调用模型。
                if type(record.get("returncode")) is int:
                    job.returncode = record["returncode"]
                if isinstance(record.get("result"), str):
                    job.result = redact(record["result"])[:env_int("SUBAGENT_REPORT_CHARS", 12000)]
                if isinstance(record.get("report"), dict):
                    job.report = sanitize(record["report"])
                job.pending_events = [redact(line) for line in events[:MAX_PENDING_EVENTS + 1]]
                if type(record.get("dropped")) is int:
                    job.dropped_events = max(record["dropped"], 0)
                if status == "running":
                    job.status = "failed"
                    note = "上次程序中断，无法确认执行结果，未重放任务"
                    job.result = note
                    if kind == "monitor":
                        job.pending_events.append(f"[monitor 已停止：{note}]")
                self._jobs[job_id] = job
        except (OSError, RuntimeError, ValueError, RecursionError):
            logging.getLogger(__name__).warning("无法完整恢复本会话的后台任务状态。")

    def child(self, job: Job) -> JobRegistry:
        """子 Agent 单独管理自己启动的命令，日志放在对应任务的子目录。"""
        if job.kind != "agent" or self.get(job.id) is not job:
            raise ValueError("只能为本会话的子 Agent 创建命令注册表")
        return JobRegistry(self.session_id, parent=job)

    def _directory(self) -> Path:
        directory = JOBS_ROOT.resolve()
        for part in self._log_parts:
            if not part or part == ".." or Path(part).name != part or ":" in part:
                raise OSError("无效的任务日志目录")
            directory /= part
            if directory.resolve() != directory:
                raise OSError("任务日志目录已重定向")
        return directory

    def _log_path(self, job_id: str) -> Path:
        if self._closed or (self._parent and self._parent.status != "running"):
            raise OSError("本会话或所属子任务已结束")
        directory = self._directory()
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{job_id}.log"

    def _track(self, watcher: asyncio.Task) -> None:
        self._watchers.add(watcher)
        watcher.add_done_callback(self._watchers.discard)

    @staticmethod
    async def _start_process(command: str, stdout) -> asyncio.subprocess.Process:
        """shell 和监控共用管道、进程组和取消清理。"""
        if os.name == "nt":
            group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
        else:
            group = {"start_new_session": True}
        # 启动期间按 Esc 时，先拿到进程句柄再清理，避免子进程无人管理。
        starting = asyncio.create_task(asyncio.create_subprocess_shell(
            command, stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.STDOUT,
            limit=1024 * 1024, **group,
        ))
        try:
            return await asyncio.shield(starting)
        except asyncio.CancelledError:
            proc = await starting
            await asyncio.to_thread(_kill_process_tree, proc)
            await proc.communicate()
            raise

    async def spawn_shell(self, command: str, background: bool = True) -> Job:
        return await self._spawn_process(
            "shell", command, command, env_int("SHELL_TIMEOUT", 1800), background,
        )

    async def spawn_monitor(self, command: str, description: str, timeout: float | None) -> Job:
        maximum = env_int("MONITOR_TIMEOUT", 3600)
        return await self._spawn_process(
            "monitor", command, description, min(timeout or maximum, maximum), True,
        )

    async def _spawn_process(
        self, kind: JobKind, command: str, description: str, timeout: float, background: bool,
    ) -> Job:
        """先预留名额再等待创建进程。失败、取消、配额耗尽都不会留下空任务。"""
        if self._capacity.processes >= self._capacity.process_limit:
            raise OSError("命令和监控已达并发上限，请等已有任务结束")
        job_id = _new_job_id("b" if kind == "shell" else "m")
        log_path = self._log_path(job_id)
        log = JobLog(log_path)
        self._starting += 1
        self._capacity.processes += 1
        try:
            proc = await self._start_process(command, asyncio.subprocess.PIPE)
            if self._closed or (self._parent and self._parent.status != "running"):
                await asyncio.to_thread(_kill_process_tree, proc)
                await proc.communicate()
                raise OSError("任务启动期间会话已关闭")
        except BaseException:
            self._capacity.processes -= 1
            log.close()
            raise
        finally:
            self._starting -= 1

        job = Job(
            job_id, kind, redact(description), log_path, background=background,
            kill_func=lambda: _kill_process_tree(proc), owner=self,
        )
        self._jobs[job.id] = job
        job.persist()
        self._track(asyncio.create_task(self._watch_process(job, proc, log, timeout)))
        return job

    async def _watch_process(
        self, job: Job, proc: asyncio.subprocess.Process, log: JobLog, timeout: float,
    ) -> None:
        reason = None
        monitor = job.kind == "monitor"
        try:
            async with asyncio.timeout(timeout):
                async for raw in proc.stdout:
                    text = decode_log(raw)
                    if monitor:
                        text = text.rstrip("\r\n") + "\n"
                    line = log.write(text).rstrip("\r\n")
                    if not monitor or not line.strip() or job.status == "killed":
                        continue
                    job.push_event(line)
                    if job.dropped_total >= MAX_DROPPED_EVENTS:
                        reason = "输出太多，请用更精确的过滤条件重新挂载"
                        break
                if reason is None:
                    job.returncode = await proc.wait()
        except TimeoutError:
            reason = f"到了 {timeout:g} 秒的超时上限"
        except ValueError:
            # StreamReader.readline 超过启动时设置的 1 MiB 单行上限。
            reason = "单行输出过长，请先在命令中截断或过滤"
        except OSError:
            reason = "读取命令输出或写入日志失败"
        finally:
            try:
                if job.returncode is None:
                    # 超时、超限或协程被取消。管道可能已满，不能直接 wait。
                    if not await asyncio.to_thread(self.kill, job.id):
                        reason = None  # 用户已手动停止。
                    await proc.communicate()
                    job.returncode = proc.returncode
                    if reason and not monitor:
                        job.status = "failed"
                        job.notified = False
                        job.result = reason
                        try:
                            log.write(f"\n[命令已停止：{reason}]\n")
                        except OSError:
                            pass
                elif job.status != "killed":
                    job.status = "completed" if job.returncode == 0 else "failed"
                    reason = f"被监控的命令自己退出了，exit code {job.returncode}"
                if monitor and reason:
                    job.pending_events.append(f"[monitor 已停止：{reason}]")
            finally:
                self._capacity.processes -= 1
                job.kill_func = None
                job.foreground_done.set()
                job.persist()
                log.close()

    async def spawn_agent(
        self, description: str, run: Callable[[Job], Awaitable[None]], *,
        write_scope: list[str] | None = None,
    ) -> Job:
        """队列也有上限。执行名额由同一父会话的普通子 Agent 和 fork 共用。"""
        workers = [job for job in self.running() if job.kind == "agent"]
        capacity = self._capacity
        if len(workers) >= capacity.concurrency + capacity.queue_size:
            raise OSError("子 Agent 队列已满，请等已有任务完成再委派")
        scope = None
        if write_scope is not None:
            if any(not p.strip() for p in write_scope):
                raise ValueError("分配的写入路径不能为空")
            scope = tuple(Path(p).resolve() for p in write_scope)
            for peer in workers:
                if any(a.is_relative_to(b) or b.is_relative_to(a)
                       for a in scope for b in peer.write_scope or ()):
                    raise ValueError(f"写入范围和任务 {peer.id} 重叠，请先等待它完成")
        job_id = _new_job_id("a")
        log_path = self._log_path(job_id)
        job = Job(
            job_id, "agent", redact(description), log_path, owner=self,
            queued=len(workers) >= capacity.concurrency, write_scope=scope, log=JobLog(log_path),
        )
        self._jobs[job_id] = job
        job.persist()
        loop = asyncio.get_running_loop()
        task = loop.create_task(self._watch_agent(job, run))
        # job_kill 和退出清理可能在工作线程里，取消操作交回任务所属的事件循环。
        job.kill_func = lambda: loop.call_soon_threadsafe(task.cancel)
        self._track(task)
        return job

    async def _watch_agent(self, job: Job, run: Callable[[Job], Awaitable[None]]) -> None:
        try:
            async with self._capacity.slots:
                job.queued = False
                if job.status != "running" or self._closed:
                    return
                async with asyncio.timeout(env_int("SUBAGENT_TIMEOUT", 600)):
                    await run(job)
        except asyncio.CancelledError:
            job.status = "killed"
            job.notified = True
        except Exception as exc:
            if job.status == "running":
                # 网络错误在模型请求钩子中重试。不能重跑执行过写入操作的整个任务。
                reason = "超时" if isinstance(exc, TimeoutError) else type(exc).__name__
                job.result = f"子 Agent 运行失败（{reason}）"
                job.status = "failed"
        else:
            if job.status == "running":
                job.status = "completed"
        finally:
            job.queued = False
            job.kill_func = None
            if job.result:
                limit = env_int("SUBAGENT_REPORT_CHARS", 12000)
                result = redact(job.result)
                job.result = result if len(result) <= limit else result[:limit] + "\n[详见任务日志]"
            job.report.setdefault("outcome", job.status)
            job.persist()
            job.log.close()
            job.log = None

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def owns_log(self, path: str) -> bool:
        target = Path(path)
        job = self.get(target.stem)
        return job is not None and target.resolve() == job.log_path

    def list(self) -> list[Job]:
        return list(self._jobs.values())

    def running(self, background: bool | None = None) -> list[Job]:
        return [
            job for job in self._jobs.values()
            if job.status == "running" and (background is None or job.background is background)
        ]

    def move_to_background(self) -> None:
        for job in self.running(background=False):
            job.background = True
            job.persist()
            job.foreground_done.set()

    def kill(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None or job.status != "running":
            return False
        # 终止进程时 watcher 可能先收到退出码，提前标记以免误发失败通知。
        job.status = "killed"
        terminate = job.kill_func
        try:
            if terminate:
                terminate()
        except (OSError, subprocess.TimeoutExpired) as exc:
            if job.returncode is None:
                job.status = "running"
                raise OSError(f"无法终止命令 {job.id}") from exc
        job.notified = True
        job.persist()
        return True

    def pending_notifications(self, *, idle: bool = False) -> list[Job]:
        """普通命令、子 Agent 完成时通知一次。监控的退出原因随事件一起发送。"""
        return [
            job for job in self._jobs.values()
            if job.kind != "monitor" and job.background
            and job.status in ("completed", "failed") and not job.notified
            and not (idle and job.notification_attempted)
        ]

    def pending_updates(self, *, idle: bool = False) -> list[Job | MonitorBatch]:
        """忙时和空闲时共用。已尝试过的通知等下次请求补发，避免失败后不断唤醒。"""
        updates: list[Job | MonitorBatch] = [*self.pending_notifications(idle=idle)]
        for job in self._jobs.values():
            if job.kind != "monitor" or (idle and job.notification_attempted):
                continue
            if job.pending_events or job.dropped_events:
                updates.append(MonitorBatch(job, tuple(job.pending_events), job.dropped_events))
        return updates

    def shutdown(self) -> int:
        """切换会话和退出时只终止自己管理的进程和子 Agent。"""
        self._closed = True
        killed = 0
        failed = []
        for job in self.running():
            try:
                killed += self.kill(job.id)
            except OSError:
                failed.append(job.id)
        if failed:
            self._closed = False
            raise OSError("以下命令未能终止：" + "、".join(failed))
        return killed

    async def drain(self) -> None:
        """等待进程回收、子 Agent 清理和任务状态更新，打断等待不取消清理。"""
        while self._starting:
            await asyncio.sleep(0.01)
        if self._watchers:
            await asyncio.shield(asyncio.gather(*self._watchers))
