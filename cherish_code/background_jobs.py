"""
后台任务执行层：把 shell 命令作为后台 job 运行，输出落盘到日志文件，并跟踪完成状态用于通知。
"""

from __future__ import annotations

import asyncio
import os
import random
import signal
import string
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from cherish_code.config import child_env

JOBS_ROOT = Path.home() / ".cherish-code" / "jobs"

# monitor 的事件速率上限：窗口内超额、或队列已经堆到上限的行都只计数不推送，累计丢弃到上限就自停
EVENT_WINDOW = 10.0
MAX_EVENTS_PER_WINDOW = 20
MAX_PENDING_EVENTS = 200
MAX_DROPPED_EVENTS = 100
MAX_EVENT_CHARS = 500

_ID_ALPHABET = string.digits + string.ascii_lowercase


def _new_job_id(prefix: str) -> str:
    # 随机 id 而非自增计数：重启进程后恢复会话也不会撞车、不会覆盖旧日志；前缀标 job 类型（b=shell，a=agent，m=monitor）
    return prefix + "".join(random.choices(_ID_ALPHABET, k=8))


JobStatus = Literal["running", "completed", "failed", "killed"]
JobKind = Literal["shell", "agent", "monitor"]

_STATUS_TEXT = {
    "completed": "执行成功",
    "failed": "执行失败",
    "killed": "已被终止",
}


@dataclass
class Job:
    id: str
    kind: JobKind
    description: str
    # Job 的日志输出存储到文件
    log_path: Path
    status: JobStatus = "running"
    returncode: int | None = None
    notified: bool = False
    # False 表示前台 job：结果随 tool result 返回、不发完成通知；用户按 ctrl+b 会翻成 True
    background: bool = True
    # 创建方注入的终止回调
    kill_func: Callable[[], None] | None = None
    # agent 型 job 的最终报告，shell 型 job 不用（输出都在日志文件里）
    result: str | None = None
    # monitor 型 job 攒着还没推送的事件行；dropped_events 是留着随下次通知上报的丢弃数，dropped_total 只增不减，供熔断判断
    pending_events: list[str] = field(default_factory=list)
    dropped_events: int = 0
    dropped_total: int = 0
    window_start: float = 0.0
    window_count: int = 0

    def summary(self) -> str:
        """
        一句话描述这个 job 的结局，通知用。
        """
        detail = _STATUS_TEXT[self.status]
        if self.returncode is not None:
            detail += f"，exit code {self.returncode}"
        noun = "sub agent" if self.kind == "agent" else "后台命令"
        return f"{noun}「{self.description}」{detail}"

    def push_event(self, line: str) -> None:
        """
        把一行事件放进待推送队列，受速率限制：超出窗口预算、或队列已经堆满的行只累加丢弃计数。
        """
        now = time.monotonic()
        if now - self.window_start >= EVENT_WINDOW:
            self.window_start = now
            self.window_count = 0
        self.window_count += 1
        if self.window_count > MAX_EVENTS_PER_WINDOW or len(self.pending_events) >= MAX_PENDING_EVENTS:
            self.dropped_events += 1
            self.dropped_total += 1
            return
        self.pending_events.append(line[:MAX_EVENT_CHARS])


class JobRegistry:
    """
    会话级 job 注册表：创建/查询/终止后台 job，并把「已完成但还没通知」的 job 交给通知方。
    """

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._jobs: dict[str, Job] = {}
        self._jobs_dir = JOBS_ROOT / session_id
        # 持有 watcher 引用防止被垃圾回收提前取消
        self._watchers: set = set()

    async def spawn_shell(self, command: str, background: bool = True) -> Job:
        job_id = _new_job_id("b")
        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        log_path = self._jobs_dir / f"{job_id}.log"
        with await asyncio.to_thread(log_path.open, "wb") as log_file:
            proc = await _spawn(command, stdout=log_file)
        pid = proc.pid
        job = Job(
            id=job_id,
            kind="shell",
            description=command,
            log_path=log_path,
            background=background,
            kill_func=lambda: _kill_process_tree(pid),
        )
        self._jobs[job_id] = job
        watcher = asyncio.create_task(self._watch(job, proc))
        self._watchers.add(watcher)
        watcher.add_done_callback(self._watchers.discard)
        return job

    async def _watch(self, job: Job, proc: asyncio.subprocess.Process) -> None:
        returncode = await proc.wait()
        if job.status == "killed":
            return
        job.returncode = returncode
        job.status = "completed" if returncode == 0 else "failed"

    async def spawn_agent(self, description: str, run) -> Job:
        """
        spawn_shell 的姊妹方法，创建 agent 型 job（一律后台运行）：run 是接收 Job 的异步函数，负责干活并填好 job.result。
        """
        job_id = _new_job_id("a")
        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        log_path = self._jobs_dir / f"{job_id}.log"
        log_path.touch()
        job = Job(id=job_id, kind="agent", description=description, log_path=log_path)
        task = asyncio.create_task(run(job))
        # shell job 终止是杀进程树，agent job 终止就是取消协程
        job.kill_func = task.cancel
        self._jobs[job_id] = job
        watcher = asyncio.create_task(self._watch_agent(job, task))
        self._watchers.add(watcher)
        watcher.add_done_callback(self._watchers.discard)
        return job

    async def _watch_agent(self, job: Job, task: asyncio.Task) -> None:
        try:
            await task
        except asyncio.CancelledError:
            return
        except Exception as e:  # noqa: BLE001 - 记录任意子任务异常，保证主会话可继续
            job.result = f"sub agent 运行出错：{type(e).__name__}: {e}"
            status = "failed"
        else:
            status = "completed"
        if job.status == "running":
            job.status = status

    async def spawn_monitor(self, command: str, description: str, timeout: float | None) -> Job:
        """
        第三个创建方法：把命令作为 monitor 型 job 运行，非空 stdout 行会成为事件；timeout 传 None 就一直运行到被终止。
        """
        job_id = _new_job_id("m")
        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        log_path = self._jobs_dir / f"{job_id}.log"
        # 和 spawn_shell 的关键差异：输出必须通过 PIPE 逐行读取并转换为事件
        proc = await _spawn(command, stdout=asyncio.subprocess.PIPE, limit=1024 * 1024)
        pid = proc.pid
        job = Job(
            id=job_id,
            kind="monitor",
            description=description,
            log_path=log_path,
            kill_func=lambda: _kill_process_tree(pid),
        )
        self._jobs[job_id] = job
        watcher = asyncio.create_task(self._pump_monitor(job, proc, timeout))
        self._watchers.add(watcher)
        watcher.add_done_callback(self._watchers.discard)
        return job

    async def _pump_monitor(
        self, job: Job, proc: asyncio.subprocess.Process, timeout: float | None
    ) -> None:
        # 按行写入，方便任务运行时直接查看日志。
        with await asyncio.to_thread(job.log_path.open, "w", encoding="utf-8", buffering=1) as log_file:
            timer = (
                asyncio.create_task(self._monitor_timeout(job, timeout)) if timeout is not None else None
            )
            try:
                # 每行既写日志留档，也进事件队列等着推给模型
                try:
                    async for raw in proc.stdout:
                        line = raw.decode(errors="replace").rstrip("\r\n")
                        log_file.write(line + "\n")
                        if not line:
                            continue
                        job.push_event(line)
                        if job.dropped_total >= MAX_DROPPED_EVENTS:
                            self._stop_monitor(
                                job, "monitor 已停止：输出太多，请用更精确的过滤条件重新挂载"
                            )
                            break
                except ValueError:
                    # 超长单行会终止监控并生成终态事件
                    self._stop_monitor(job, "monitor 已停止：单行输出过长，请先在命令中截断或过滤")
                    await proc.wait()
                    return
                returncode = await proc.wait()
                if job.status == "killed":
                    return
                job.returncode = returncode
                job.status = "completed" if returncode == 0 else "failed"
                # 结束消息也走事件通道，标记已通知就不会再走一遍 job 完成通知
                job.notified = True
                job.pending_events.append(
                    f"[monitor 已停止：被监控的命令自己退出了，exit code {returncode}]"
                )
            finally:
                if timer:
                    timer.cancel()

    async def _monitor_timeout(self, job: Job, timeout: float) -> None:
        await asyncio.sleep(timeout)
        if job.status == "running":
            self._stop_monitor(
                job, f"monitor 已停止：到了 {int(timeout)} 秒的超时上限，还需要监控就重新挂载"
            )

    def _stop_monitor(self, job: Job, note: str) -> None:
        # 停止说明直接入队，不受限流影响
        job.pending_events.append(f"[{note}]")
        self.kill(job.id)

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def list(self) -> list[Job]:
        return list(self._jobs.values())

    def running(self, background: bool | None = None) -> list[Job]:
        """
        还在跑的 job；传 background 可只筛前台命令（False）或后台 job（True）。
        """
        return [
            j
            for j in self._jobs.values()
            if j.status == "running" and (background is None or j.background is background)
        ]

    def move_to_background(self) -> None:
        """
        把所有还在跑的前台命令转为后台 job（绑定用户的 ctrl+b）。
        """
        for job in self.running(background=False):
            job.background = True

    def kill(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None or job.status != "running":
            return False
        # 先置 killed + 已通知再动手终止，防 watcher 随后改成 completed 又通知一遍
        job.status = "killed"
        job.notified = True
        if job.kill_func:
            job.kill_func()
        return True

    def pop_unnotified(self) -> list[Job]:
        done = [
            j for j in self._jobs.values() if j.background and j.status != "running" and not j.notified
        ]
        for job in done:
            job.notified = True
        return done

    def pop_events(self) -> list[tuple[Job, list[str], int]]:
        """
        取走各 monitor job 攒下的事件并清空；取出即清空，两条通知通道就不会把同一行推两遍。
        """
        out = []
        for job in self._jobs.values():
            if not job.pending_events and not job.dropped_events:
                continue
            out.append((job, job.pending_events, job.dropped_events))
            job.pending_events = []
            job.dropped_events = 0
        return out

    def shutdown(self) -> int:
        """
        终止所有还在跑的 job（进程不应活过会话），返回终止的数量。
        """
        running = self.running()
        for job in running:
            self.kill(job.id)
        return len(running)


async def _spawn(command: str, **kwargs) -> asyncio.subprocess.Process:
    kwargs.update(env=child_env(), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    if os.name == "nt":
        return await asyncio.create_subprocess_exec(
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); " + command,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            **kwargs,
        )
    return await asyncio.create_subprocess_shell(command, start_new_session=True, **kwargs)


def _kill_process_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False)
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
