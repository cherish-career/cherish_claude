import asyncio
import os
import signal
import subprocess
import uuid
from collections import deque
from dataclasses import dataclass

from .config import child_env


@dataclass
class Job:
    name: str
    status: str = "运行中"
    task: asyncio.Task | None = None


class Jobs:
    def __init__(self, journal, say):
        self.root = journal.root
        self.folder = journal.base / "jobs" / journal.sid
        self.folder.mkdir(parents=True, exist_ok=True)
        self.say = say
        self.jobs = {}
        self.events = deque(maxlen=80)
        self.ready = asyncio.Event()
        self.dropped = 0

    def notify(self, message):
        if len(self.events) == self.events.maxlen:
            self.dropped += 1
        self.events.append(message[:4000])
        self.ready.set()

    def drain(self):
        result = list(self.events)
        if self.dropped:
            result.insert(0, f"另有 {self.dropped} 条早期通知已合并，请查阅日志。")
        self.dropped = 0
        self.events.clear()
        self.ready.clear()
        return "\n".join(result)[:20000]

    def start(self, name, runner):
        key = uuid.uuid4().hex[:10]
        job = Job(name)
        self.jobs[key] = job

        async def work():
            try:
                report = await runner(key)
                job.status = "已结束"
            except asyncio.CancelledError:
                job.status = "已停止"
                return
            except Exception as e:
                job.status = "失败"
                report = f"{type(e).__name__} {e}"
            self.notify(f"<task-notification> {key} {name} {job.status} {report} </task-notification>")

        job.task = asyncio.create_task(work())
        return key

    def output(self, key):
        if key not in self.jobs:
            raise ValueError("找不到该任务")
        path = self.folder / (key + ".log")
        if not path.exists():
            return self.jobs[key].status
        with path.open("rb") as f:
            f.seek(max(0, path.stat().st_size - 16000))
            return f.read().decode("utf-8", errors="replace")

    async def shell(self, command, key=None, monitor=False, seconds=60):
        kwargs = {}
        if os.name == "nt":
            args = [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); " + command,
            ]
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            args = ["/bin/sh", "-c", command]
            kwargs["start_new_session"] = True
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=self.root,
            env=child_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            limit=1024 * 1024,
            **kwargs,
        )
        log = (self.folder / (key + ".log")).open("wb") if key else None
        tail = b""
        try:
            async with asyncio.timeout(None if key else min(300, max(1, seconds))):
                while raw := await (proc.stdout.readline() if monitor else proc.stdout.read(8192)):
                    if log and log.tell() < 16_000_000:
                        log.write(raw)
                        log.flush()
                    tail = (tail + raw)[-16000:]
                    if monitor and raw.strip():
                        self.notify(
                            f"<monitor> {key} {raw.decode('utf-8', 'replace').strip()} </monitor>"
                        )
                code = await proc.wait()
                return f"exit={code}\n" + (
                    f"用 job_output({key}) 查日志" if key else tail.decode("utf-8", "replace")
                )
        except TimeoutError:
            return "命令超时，已中止。长任务可用 run_in_background。"
        finally:
            if log:
                log.close()
            if proc.returncode is None:
                if os.name == "nt":
                    await asyncio.to_thread(
                        subprocess.run,
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                        check=False,
                    )
                else:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                await proc.wait()

    async def stop(self, key):
        job = self.jobs[key]
        if not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
            job.status = "已停止"

    async def close(self):
        for key in list(self.jobs):
            await self.stop(key)
