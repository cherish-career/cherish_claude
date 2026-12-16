"""Drive prompt_toolkit with a real input pipe and a headless terminal."""

import asyncio

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from cherish.cli import Terminal


async def until(condition):
    async with asyncio.timeout(10):
        while not condition():  # noqa: ASYNC110 - prompt_toolkit exposes state, not a ready event
            await asyncio.sleep(0.03)


async def test_terminal_approval_modes_and_idle(config):
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        cli = Terminal(config, True)
        out = []
        cli.say = out.append

        async def send(line):
            pipe.send_text(line + "\r")

        await cli.switch()
        task = asyncio.create_task(cli.interactive_loop())
        try:
            await until(lambda: cli.session.app.is_running)
            await send('!write_file {"path":"demo.txt","content":"abc"}')
            await until(lambda: cli.pending)
            await send("n")
            await until(lambda: cli.running is None)
            assert not (config.root / "demo.txt").exists()
            pipe.send_text("\x1b[Z")
            await until(lambda: cli.app.policy.mode == "acceptEdits")
            await send('!write_file {"path":"demo.txt","content":"ok"}')
            await until(lambda: (config.root / "demo.txt").is_file())
            await until(lambda: cli.running is None)
            cli.app.jobs.notify("TEST_EVENT")
            await until(lambda: any("TEST_EVENT" in t.prompt for t in cli.app.journal.turns))
            await until(lambda: cli.running is None)
            await send("/exit")
            await asyncio.wait_for(task, 5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await cli.app.close()


async def test_terminal_btw_while_running(config, monkeypatch):
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        cli = Terminal(config, True)
        out = []
        cli.say = out.append
        await cli.switch()
        waiting = asyncio.Event()

        async def slow(prompt, images):
            waiting.set()
            await asyncio.sleep(60)

        monkeypatch.setattr(cli.app, "turn", slow)
        task = asyncio.create_task(cli.interactive_loop())
        try:
            await until(lambda: cli.session.app.is_running)
            pipe.send_text("slow\r")
            await asyncio.wait_for(waiting.wait(), 4)
            pipe.send_text("/btw help\r")
            await until(lambda: any("旁路" in line for line in out))
            assert cli.running and not cli.running.done()
            pipe.send_text("/cancel\r")
            await until(lambda: cli.running is None)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await cli.app.close()
