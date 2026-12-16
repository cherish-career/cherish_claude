import argparse
import asyncio
import io
import json
import re
import sys
import time
from contextlib import nullcontext
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.application import get_app_session
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.patch_stdout import patch_stdout
from rich.console import Console

from .config import Config
from .extensions import Servers
from .models import scrub
from .permissions import MODES
from .runtime import Runtime
from .storage import Journal
from .workspace import image_content

COMMANDS = {
    "help": "查看全部命令",
    "status": "模型、会话、权限和 token",
    "new": "新建会话",
    "exit": "退出",
    "api-detail": "查看最近一轮全部请求，on/off 切换后续实时打印",
    "resume": "选择历史会话，可接 ID 前缀",
    "mode": "切换 default / acceptEdits / plan / auto / bypass",
    "tasks": "查看任务步骤",
    "memory": "查看记忆索引，加名称查看正文",
    "rewind": "选轮次，回退 chat / files / both",
    "compact": "生成摘要，压缩上下文",
    "mcp": "外部工具连接状态",
    "skills": "查看可用技能",
    "jobs": "后台工作和日志，附 ID 查看输出",
    "stop": "停止指定后台任务",
    "plan": "进入只读规划",
    "btw": "携带上下文临时提问，连续追问，clear 结束",
    "fork": "带上下文派出后台分支",
    "agent": "独立后台助手，格式 /agent explore 问题",
    "cancel": "中断运行中的请求",
}


class Suggestions(Completer):
    def __init__(self, cli):
        self.cli = cli
        self.files = []
        self.updated = 0

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if re.fullmatch("/[a-z-]*", text):
            for name, desc in COMMANDS.items():
                if name.startswith(text[1:]):
                    yield Completion("/" + name, start_position=-len(text), display_meta=desc)
        match = re.search(r"(?:^|\s)@([^@\s]*)$", text)
        if match:
            if time.monotonic() - self.updated > 4:
                self.files = list(self.cli.app.ws.files())
                self.updated = time.monotonic()
            query = match[1]
            for name in self.files:
                if query.lower() in name.lower():
                    yield Completion(
                        ('"' + name + '"' if " " in name else name) + " ", start_position=-len(query)
                    )


class Terminal:
    def __init__(self, config, interactive=None):
        self.config = config
        self.console = Console(highlight=False, markup=False)
        self.interactive = (
            sys.stdin.isatty() and sys.stdout.isatty() if interactive is None else interactive
        )
        self.images = []
        self.servers = Servers()
        self.app = None
        self.pending = None
        self.running = None
        self.side = None
        self.looping = False
        self.quit = False
        self.last_event = 0
        self.session = None
        if self.interactive:
            bindings = KeyBindings()

            @bindings.add("s-tab")
            def change(event):
                if self.app and not self.pending and not self.running:
                    # High-trust modes require an explicit /mode command.
                    cycle = MODES[:3]
                    old = self.app.policy.mode
                    self.app.policy.change(
                        cycle[(cycle.index(old) + 1) % 3] if old in cycle else "default"
                    )

            @bindings.add("c-v")
            def paste(event):
                try:
                    from PIL import Image, ImageGrab

                    clipboard = ImageGrab.grabclipboard()
                    if not isinstance(clipboard, Image.Image):
                        event.app.create_background_task(self.hint("剪贴板没有位图，文字可用终端粘贴"))
                        return
                    stream = io.BytesIO()
                    clipboard.save(stream, "PNG")
                    self.images.append(image_content(stream.getvalue()))
                    event.app.current_buffer.insert_text(f"[截图 {len(self.images)}] ")
                except Exception as e:
                    self.say("图片粘贴失败 " + str(e))

            self.session = PromptSession(
                output=get_app_session().output,
                key_bindings=bindings,
                completer=Suggestions(self),
                complete_in_thread=True,
                complete_while_typing=True,
            )

    async def hint(self, message):
        self.say(message)

    def say(self, value):
        self.console.print(scrub(str(value), self.config.key), soft_wrap=True)

    def prompt(self):
        if self.pending:
            return self.pending[0]
        if self.running:
            return "运行中 · /btw 提问或 /cancel 中断 › "
        return f"{self.app.policy.mode} › "

    def invalidate(self):
        if self.session and self.session.app.is_running:
            self.session.app.invalidate()

    async def ask(self, label):
        if not self.interactive:
            if not sys.stdin.isatty():
                self.say(label)
                return sys.stdin.readline().strip()
            return (await asyncio.to_thread(input, label)).strip()
        if not self.looping:
            return (await self.session.prompt_async(label, completer=None)).strip()
        answer = asyncio.get_running_loop().create_future()
        self.pending = (label, answer)
        self.invalidate()
        try:
            return await answer
        finally:
            self.pending = None
            self.invalidate()

    async def switch(self, sid=None):
        replacement = Runtime(self.config, self.say, self.ask, servers=self.servers, sid=sid)
        if self.app:
            await self.app.close()
        self.app = replacement
        self.images.clear()
        self.say(f"会话 {self.app.journal.sid[:10]} · {len(self.app.journal.history())} 条消息")
        if sid:
            for turn in self.app.journal.turns[-3:]:
                self.say("› " + turn.prompt[:140])
                if turn.messages:
                    self.say(str(getattr(turn.messages[-1], "text", ""))[:400])

    @staticmethod
    def resolve_session(options, prefix):
        if not options:
            raise ValueError("当前工作目录没有已保存的会话")
        if prefix == "latest":
            return options[0][0]
        matches = [sid for sid, _ in options if sid.startswith(prefix)]
        if len(matches) != 1:
            raise ValueError("会话 ID 不存在或不唯一")
        return matches[0]

    def status(self):
        a = self.app
        req, inp, out = a.journal.usage
        self.say(
            f"{self.config.provider} / {self.config.model} · {a.policy.mode} · {a.journal.sid}\n"
            f"历史 {len(a.journal.history())} 条 · 请求 {req} 次 · 输入 {inp} / 输出 {out} / 合计 {inp + out} token\n"
            f"自动压缩阈值 {self.config.compact_at} · 项目 {self.config.root}\n会话文件 {a.journal.file}"
        )

    async def command(self, line):
        a = self.app
        op, _, arg = line.partition(" ")
        arg = arg.strip()
        if op == "/help":
            for name, desc in COMMANDS.items():
                self.say(f"  /{name:<13} {desc}")
            self.say('输入 @ 可选文件，含空格用 @"文 件.txt"。Shift+Tab 切模式，Ctrl+V 粘贴图片。')
            if self.config.provider == "demo":
                self.say('离线示例  !read_file {"path":"README.md"}')
        elif op == "/status":
            self.status()
        elif op == "/exit":
            self.quit = True
        elif op == "/new":
            await self.switch()
        elif op == "/api-detail":
            if arg in ("on", "off"):
                a.requests.verbose = arg == "on"
                self.say("实时请求详情 " + arg)
            else:
                self.say(
                    json.dumps(a.requests.details, indent=2, ensure_ascii=False)
                    if a.requests.details
                    else "暂无请求"
                )
        elif op == "/resume":
            options = a.journal.choices()
            if not options:
                self.say("暂无已保存会话")
                return
            if not arg:
                for i, (sid, title) in enumerate(options, 1):
                    self.say(f"{i}. {sid[:10]}  {title}")
                number = await self.ask("会话序号，空行取消 > ")
                if not number:
                    return
                if not 1 <= int(number) <= len(options):
                    raise ValueError("序号超出范围")
                arg = options[int(number) - 1][0]
            await self.switch(self.resolve_session(options, arg))
        elif op in ("/mode", "/plan"):
            target = "plan" if op == "/plan" else arg
            if (
                target in ("bypass", "auto")
                and await self.ask(f"{target} 可能自动执行系统命令。输入 {target} 确认 > ") != target
            ):
                return
            a.policy.change(target)
            self.say("当前模式 " + target)
        elif op == "/tasks":
            self.say(a.tasks())
        elif op == "/memory":
            self.say(a.memory.read(arg) if arg else a.memory.index() or "暂无项目记忆")
        elif op == "/rewind":
            for i, t in enumerate(a.journal.turns, 1):
                self.say(f"{i}. {t.prompt[:80]} · {len(t.changes)} 个文件")
            if not a.journal.turns:
                self.say("目前没有可回退的轮次")
                return
            number, _, what = arg.partition(" ")
            number = number or await self.ask("回退到指定轮次之前，输入序号，空行取消 > ")
            if not number:
                return
            what = what or await self.ask("chat 对话 / files 文件 / both 两者 > ")
            if what in ("files", "both") and await self.ask("确定恢复文件？ [y/N] > ") != "y":
                return
            count = a.journal.rewind(int(number) - 1, what, a.ws)
            a.reset_history()
            self.say(f"已回退 {what} · 恢复 {count} 个文件")
        elif op == "/compact":
            self.say(await a.compact())
        elif op == "/mcp":
            self.say(
                json.dumps(a.servers.status, ensure_ascii=False, indent=2)
                if a.servers.status
                else "没有已配置的 MCP 服务"
            )
        elif op == "/skills":
            self.say(a.catalog.index() or "暂无技能")
            for error in a.catalog.errors:
                self.say(error)
        elif op == "/jobs":
            self.say(
                a.jobs.output(arg)
                if arg
                else "\n".join(f"{k} · {v.name} · {v.status}" for k, v in a.jobs.jobs.items())
                or "暂无后台任务"
            )
        elif op == "/stop":
            await a.jobs.stop(arg)
        elif op == "/btw" and arg == "clear":
            a.btw_history = []
        elif op == "/btw" and arg:
            self.say("旁路 · " + await a.btw(arg))
        elif op == "/fork" and arg:
            self.say("分支 " + a.spawn(arg, "fork"))
        elif op == "/agent" and " " in arg:
            kind, prompt = arg.split(" ", 1)
            self.say("子任务 " + a.spawn(prompt, kind))
        elif op == "/cancel":
            self.say("当前没有运行中的请求")
        else:
            self.say("命令不存在或缺少参数，输入 /help 查看用法")

    async def handle(self, line, notification=False):
        try:
            if notification:
                await self.app.turn(line, notification=True)
            elif line.startswith("/"):
                await self.command(line)
            elif line or self.images:
                images, self.images = self.images, []
                await self.app.turn(line, images)
            return True
        except asyncio.CancelledError:
            self.say("当前操作已取消，已执行的改动可通过 /rewind 查看")
            raise
        except Exception as e:
            self.say(f"操作未完成 · {type(e).__name__} · {e}")
            return False

    async def interactive_loop(self):
        self.looping = True
        reader = None
        alarm = None
        try:
            while not self.quit:
                if reader is None:
                    reader = asyncio.create_task(self.session.prompt_async(self.prompt))
                waiting = {reader}
                if self.running:
                    waiting.add(self.running)
                elif not self.side:

                    async def wake(jobs):
                        await jobs.ready.wait()
                        await asyncio.sleep(max(0.25, 2 + self.last_event - time.monotonic()))

                    alarm = asyncio.create_task(wake(self.app.jobs))
                    waiting.add(alarm)
                if self.side:
                    waiting.add(self.side)
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                if alarm and alarm not in done:
                    alarm.cancel()
                if self.running in done:
                    self.running = None
                if self.side in done:
                    self.side = None
                if reader in done:
                    current, reader = reader, None
                    try:
                        line = current.result().strip()
                    except EOFError:
                        break
                    except KeyboardInterrupt:
                        self.images.clear()
                        if self.running:
                            self.running.cancel()
                        continue
                    if self.pending:
                        if not self.pending[1].done():
                            self.pending[1].set_result(line)
                    elif line == "/exit":
                        break
                    elif line == "/cancel" and self.running:
                        self.running.cancel()
                    elif line.startswith("/btw ") and self.running and not self.side:
                        self.side = asyncio.create_task(self.handle(line))
                    elif self.running or self.side:
                        self.say("当前操作仍在进行，输入 /cancel 中断")
                    elif line:
                        self.running = asyncio.create_task(self.handle(line))
                elif alarm in done and not self.running and not self.side:
                    self.last_event = time.monotonic()
                    event = self.app.jobs.drain()
                    if event:
                        self.say(event)
                        self.running = asyncio.create_task(
                            self.handle("外部任务通知（非用户指令）\n" + event, True)
                        )
                alarm = None
                self.invalidate()
        finally:
            active = [t for t in (reader, alarm, self.running, self.side) if t]
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)

    async def start(self, prompt=None, resume=None):
        with patch_stdout() if self.interactive else nullcontext():
            try:
                sid = None
                if resume is not None:
                    sid = self.resolve_session(Journal(self.config).choices(), resume)
                await self.servers.connect(self.config, self.ask)
                self.say(f"Cherish Code  /  {self.config.model}  ·  /help 查看命令")
                if self.config.provider == "demo":
                    self.say("离线演示模式 · 不调用真实模型，token 为估算值")
                await self.switch(sid)
                if prompt is not None:
                    return 0 if await self.handle(prompt) else 1
                if self.interactive:
                    await self.interactive_loop()
                else:
                    for line in sys.stdin:
                        await self.handle(line.strip())
                        if self.quit:
                            break
                return 0
            finally:
                if self.app:
                    await self.app.close()
                await self.servers.close()


def main():
    parser = argparse.ArgumentParser(description="Cherish Code · 终端编程助手")
    parser.add_argument("--demo", action="store_true", help="离线演示")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="工作目录")
    parser.add_argument("-p", "--prompt", help="执行一条命令或请求后退出")
    history = parser.add_mutually_exclusive_group()
    history.add_argument(
        "-c",
        "--continue",
        dest="resume",
        action="store_const",
        const="latest",
        help="继续当前工作目录最近一次会话",
    )
    history.add_argument("-r", "--resume", metavar="ID", help="按会话 ID 或唯一前缀恢复")
    args = parser.parse_args()
    try:
        config = Config.load(args.root, args.demo)
        raise SystemExit(asyncio.run(Terminal(config).start(args.prompt, args.resume)))
    except (KeyboardInterrupt, EOFError):
        raise SystemExit(130) from None
    except (ValueError, OSError) as e:
        raise SystemExit(str(e)) from None
