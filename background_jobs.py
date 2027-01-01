"""每个会话管理自己的命令、子 Agent 和监控。日志保留在磁盘，任务只在当前会话内有效。"""
from __future__ import annotations

import asyncio
import os
import secrets
import signal
import string
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal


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

    def summary(self) -> str:
        detail = _STATUS_TEXT[self.status]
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

    def mark_attempted(self) -> None:
        self.notification_attempted = True

    def confirm_notification(self) -> None:
        self.notified = True


@dataclass(frozen=True)
class MonitorBatch:
    """某一次模型请求前看到的事件快照。每轮只确认最后一次快照覆盖的队首。"""

    job: Job
    events: tuple[str, ...]
    dropped: int

    @property
    def id(self) -> str:
        return self.job.id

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


def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    """只处理本次启动的进程组。Windows 下只杀 cmd.exe 会留下实际运行的程序。"""
    if proc.returncode is not None:
        return
    if os.name == "nt":
        taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
        result = subprocess.run(
            [str(taskkill), "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=5,
        )
        if result.returncode and proc.returncode is None:
            raise OSError(f"无法终止进程树（taskkill 返回 {result.returncode}）")
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


class JobRegistry:
    def __init__(self, session_id: str):
        self.session_id = session_id
        self._log_parts = (session_id,)
        self._jobs: dict[str, Job] = {}
        self._watchers: set[asyncio.Task] = set()

    def child(self, job: Job) -> JobRegistry:
        """子 Agent 单独管理自己启动的命令，日志放在对应任务的子目录。"""
        if job.kind != "agent" or self.get(job.id) is not job:
            raise ValueError("只能为本会话的子 Agent 创建命令注册表")
        registry = JobRegistry(self.session_id)
        registry._log_parts = (*self._log_parts, job.id)
        return registry

    def _log_path(self, job_id: str) -> Path:
        directory = JOBS_ROOT.resolve()
        for part in self._log_parts:
            if not part or part == ".." or Path(part).name != part or ":" in part:
                raise OSError("无效的任务日志目录")
            directory /= part
            if directory.resolve() != directory:
                raise OSError("任务日志目录已重定向")
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{job_id}.log"

    def _track(self, watcher: asyncio.Task) -> None:
        self._watchers.add(watcher)
        watcher.add_done_callback(self._watchers.discard)

    @staticmethod
    async def _start_process(command: str, stdout) -> asyncio.subprocess.Process:
        """普通命令直接写日志，监控命令通过管道逐行读取，二者共用进程组和取消清理。"""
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
        """前后台共用一次启动，标准输出和错误输出从第一行就写入同一份日志。"""
        job_id = _new_job_id("b")
        log_path = self._log_path(job_id)
        with log_path.open("xb") as log:
            proc = await self._start_process(command, log)

        job = Job(
            job_id, "shell", command, log_path, background=background,
            kill_func=lambda: _kill_process_tree(proc),
        )
        self._jobs[job.id] = job
        self._track(asyncio.create_task(self._watch(job, proc)))
        return job

    async def _watch(self, job: Job, proc: asyncio.subprocess.Process) -> None:
        job.returncode = await proc.wait()
        job.kill_func = None
        if job.status != "killed":
            job.status = "completed" if job.returncode == 0 else "failed"
        job.foreground_done.set()

    async def spawn_monitor(self, command: str, description: str, timeout: float | None) -> Job:
        """启动后立即返回，后台协程负责写日志、推送事件和回收进程。"""
        job_id = _new_job_id("m")
        log_path = self._log_path(job_id)
        log = log_path.open("x", encoding="utf-8", buffering=1)
        try:
            proc = await self._start_process(command, asyncio.subprocess.PIPE)
        except BaseException:
            log.close()
            raise
        job = Job(
            job_id, "monitor", description, log_path,
            kill_func=lambda: _kill_process_tree(proc),
        )
        self._jobs[job.id] = job
        self._track(asyncio.create_task(self._pump_monitor(job, proc, log, timeout)))
        return job

    async def _pump_monitor(
        self, job: Job, proc: asyncio.subprocess.Process, log, timeout: float | None,
    ) -> None:
        reason = None
        try:
            async with asyncio.timeout(timeout):
                with log:
                    async for raw in proc.stdout:
                        line = decode_log(raw).rstrip("\r\n")
                        log.write(line + "\n")
                        if not line.strip() or job.status == "killed":
                            continue
                        job.push_event(line)
                        if job.dropped_total >= MAX_DROPPED_EVENTS:
                            reason = "输出太多，请用更精确的过滤条件重新挂载"
                            break
                if reason is None:
                    job.returncode = await proc.wait()
        except TimeoutError:
            reason = f"到了 {timeout:g} 秒的超时上限，还需要监控就重新挂载"
        except ValueError:
            # StreamReader.readline 超过启动时设置的 1 MiB 单行上限。
            reason = "单行输出过长，请先在命令中截断或过滤"
        except OSError:
            reason = "读取命令输出或写入日志失败"
        finally:
            if job.returncode is None:
                # 超时、超限或协程被取消。管道可能已满，直接 wait 会卡住。
                if not await asyncio.to_thread(self.kill, job.id):
                    reason = None  # 用户已手动停止。
                await proc.communicate()
                job.returncode = proc.returncode
            elif job.status != "killed":
                job.status = "completed" if job.returncode == 0 else "failed"
                reason = f"被监控的命令自己退出了，exit code {job.returncode}"
            job.kill_func = None
            if reason:
                # 停止说明不占用普通事件的限流额度。
                job.pending_events.append(f"[monitor 已停止：{reason}]")

    async def spawn_agent(self, description: str, run: Callable[[Job], Awaitable[None]]) -> Job:
        """登记后台任务后立刻返回，由 run(job) 将最终报告写入 job.result。"""
        job_id = _new_job_id("a")
        log_path = self._log_path(job_id)
        log_path.touch(exist_ok=False)
        job = Job(job_id, "agent", description, log_path)
        self._jobs[job_id] = job
        loop = asyncio.get_running_loop()
        task = loop.create_task(self._watch_agent(job, run))
        # job_kill 和退出清理可能在工作线程里，取消操作交回任务所属的事件循环。
        job.kill_func = lambda: loop.call_soon_threadsafe(task.cancel)
        self._track(task)
        return job

    async def _watch_agent(self, job: Job, run: Callable[[Job], Awaitable[None]]) -> None:
        try:
            if job.status == "killed":  # 任务排队后、第一次调度前就被终止。
                return
            await run(job)
        except asyncio.CancelledError:
            job.status = "killed"
            job.notified = True
        except Exception as exc:
            if job.status == "running":
                # 模型接口异常的正文可能包含凭据，通知中只保留异常类型。
                job.result = f"子 Agent 运行失败（{type(exc).__name__}）"
                job.status = "failed"
        else:
            if job.status == "running":
                job.status = "completed"
        finally:
            job.kill_func = None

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
        killed = 0
        failed = []
        for job in self.running():
            try:
                killed += self.kill(job.id)
            except OSError:
                failed.append(job.id)
        if failed:
            raise OSError("以下命令未能终止：" + "、".join(failed))
        return killed

    async def drain(self) -> None:
        """等待进程回收、子 Agent 清理和任务状态更新，打断等待不取消清理。"""
        if self._watchers:
            await asyncio.shield(asyncio.gather(*self._watchers))
