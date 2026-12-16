"""The leading test number matches the 22 lessons and ACCEPTANCE.md."""

import asyncio
import io
import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from prompt_toolkit.document import Document
from pydantic_ai.messages import BinaryContent, ModelMessagesTypeAdapter, ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from cherish.cli import Suggestions, Terminal
from cherish.extensions import Catalog, Servers
from cherish.models import scrub
from cherish.runtime import Runtime
from cherish.storage import Journal
from cherish.workspace import Workspace


async def test_01_cli(config):
    cli = Terminal(config, False)
    output = []
    cli.say = output.append
    await cli.switch()
    await cli.command("/help")
    await cli.handle("!list_files {}")
    await cli.command("/status")
    await cli.command("/api-detail")
    assert len(cli.app.requests.details) == 2
    assert all(
        w in "\n".join(output)
        for w in ("/new", "/exit", "offline-script", "请求 2 次", "输入/输出 token", "list_files")
    )
    previous = cli.app.journal.sid
    await cli.command("/new")
    assert cli.app.journal.sid != previous and cli.app.journal.usage == [0, 0, 0]
    await cli.command("/resume " + previous[:10])
    assert cli.app.journal.sid == previous
    await cli.command("/exit")
    assert cli.quit
    await cli.app.close()


async def test_04_resume_on_start(config):
    first = Terminal(config, False)
    assert await first.start("keep this context") == 0
    sid = first.app.journal.sid
    second = Terminal(config, False)
    assert await second.start("/status", resume="latest") == 0
    assert second.app.journal.sid == sid
    assert second.app.policy.mode == "default"
    assert len(second.app.journal.history()) == 2
    third = Terminal(config, False)
    assert await third.start("follow up", resume=sid[:12]) == 0
    assert len(Journal(config, sid).history()) == 4
    with pytest.raises(ValueError, match="不存在"):
        await Terminal(config, False).start("should not run", resume="unknown")
    with pytest.raises(ValueError, match="不唯一"):
        Terminal.resolve_session([("a1", "first"), ("a2", "second")], "a")
    with pytest.raises(ValueError, match="没有已保存"):
        Terminal.resolve_session([], "latest")


async def test_02_steps(app):
    await app.turn("!list_files {}")
    steps = [m[:1] for m in app.output]
    assert steps == ["◇", "→", " ", "◇", "●"]


async def test_03_retry(config, app):
    calls = []

    async def flaky(messages, info):
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError()
        return ModelResponse(parts=[TextPart("recovered")])

    app.requests.model = FunctionModel(flaky)
    assert await app.turn("hi") == "recovered"
    assert len(calls) == 2 and app.requests.details[0]["错误"] == ""

    async def fail(messages, info):
        calls.append(1)
        raise ValueError("invalid key")

    app.requests.model = FunctionModel(fail)
    with pytest.raises(ValueError):
        await app.turn("no retry")
    assert len(calls) == 3
    assert len(app.journal.history()) == 2
    assert "secret" not in scrub("abc-secret-123", "abc-secret-123")


async def test_03_guard(app, monkeypatch):
    assert "操作未完成" in await app.turn('!read_file {"path":"missing.txt"}')

    def broken(*args):
        raise RuntimeError("test error")

    monkeypatch.setattr(app.ws, "read", broken)
    assert "工具异常" in await app.turn('!read_file {"path":"a"}')
    assert "still here" in await app.turn("still here")


async def test_04_resume(app, config):
    await app.turn("你好")
    previous = app.journal.file.read_bytes()
    await app.turn("!list_files {}")
    restored = Journal(config, app.journal.sid)
    assert restored.file.read_bytes().startswith(previous)
    assert restored.usage == app.journal.usage
    assert len(restored.history()) == 6
    assert len(Journal(replace(config, root=config.home)).choices()) == 0


async def test_05_modes(app):
    p = app.policy
    assert not await p.check("read_file", {})
    assert await p.check("write_file", {})
    app.answers.append("a")
    assert not await p.check("run_command", {"command": "a"})
    assert not await p.check("run_command", {"command": "a"})
    assert await p.check("run_command", {"command": "other"})
    p.change("acceptEdits")
    assert not await p.check("edit_file", {})
    assert await p.check("run_command", {})
    p.change("bypass")
    assert not await p.check("run_command", {})
    assert await p.check("write_file", {}, "fork")


async def test_06_review(app, monkeypatch):
    app.config = replace(app.config, provider="qwen")
    app.policy.change("auto")
    app.intent = "验证"
    decisions = iter(["ALLOW", "DENY", "not ALLOW", TimeoutError()])

    async def review(label, rules, prompt, review):
        assert review and json.loads(prompt)["用户目标"] == "验证"
        decision = next(decisions)
        if isinstance(decision, Exception):
            raise decision
        return decision

    monkeypatch.setattr(app.requests, "auxiliary", review)
    assert not await app.policy.check("write_file", {})
    for _ in range(3):
        assert await app.policy.check("run_command", {})


async def test_07_editor(app):
    ws = app.ws
    app.journal.record("begin", prompt="edit")
    p = ws.root / "data.txt"
    p.write_bytes(b"\xef\xbb\xbfa\r\na\r\nb\r\n")
    with pytest.raises(ValueError, match="未读"):
        ws.write(p.name, "x")
    assert "2 | a" in ws.read(p.name, 2, 1)
    with pytest.raises(ValueError, match="不唯一"):
        ws.write(p.name, "other", "a")
    ws.write(p.name, "hello", "a", True)
    ws.write(p.name, "HELLO", "b")
    assert p.read_bytes() == b"\xef\xbb\xbfhello\r\nhello\r\nHELLO\r\n"
    p.write_text("external")
    with pytest.raises(ValueError, match="外部"):
        ws.write(p.name, "not permitted")
    for name in ("../bad.txt", ".env", ".env.local", ".git/config", "qwen.key"):
        with pytest.raises(ValueError):
            ws.resolve(name)


async def test_08_mentions(app):
    (app.ws.root / "hello world.md").write_text("UNIQUE_SAMPLE")
    (app.ws.root / ".env").write_text("private")
    c = Suggestions(SimpleNamespace(app=app))
    assert [v.text for v in c.get_completions(Document("@hel"), None)] == ['"hello world.md" ']
    await app.turn('查看 @"hello world.md" @.env')
    detail = str(app.requests.details[0]["消息"])
    assert "UNIQUE_SAMPLE" in detail and "private" not in detail
    assert "tool-call" in detail and "tool-return" in detail
    app.ws.write("hello world.md", "ok", "UNIQUE_SAMPLE")


async def test_09_context(app):
    p = app.ws.root / "AGENTS.md"
    p.write_text("use snake_case")
    await app.turn("@AGENTS.md")
    assert "snake_case" in app.instructions
    p.write_text("use PascalCase")
    await app.turn("next")
    assert "PascalCase" in app.instructions
    assert "外部改动" in str(app.requests.details[0]["消息"])


async def test_10_ask(app):
    app.answers.extend(["2", "1,3", "蓝色"])
    result = await app.turn(
        '!ask_user_question {"questions":[{"question":"前端","options":["A","B"]},{"question":"功能","multi_select":true,"options":["x","y","z"]},{"question":"配色"}]}'
    )
    assert all(v in result for v in ('"B"', '"x"', '"z"', "蓝色"))


async def test_11_tasks(app, config):
    await app.turn('!task_create {"subject":"validate"}')
    await app.turn('!task_update {"task_id":"1","status":"in_progress"}')
    assert "validate" in await app.turn('!task_get {"task_id":"1"}')
    assert "in_progress" in await app.turn("!task_list {}")
    assert Journal(config, app.journal.sid).tasks["1"]["status"] == "in_progress"
    await app.compact()
    assert "validate" in app.tasks()


async def test_12_memory(app, config):
    app.policy.change("acceptEdits")
    await app.turn('!memory_write {"name":"commits","title":"约定","body":"prefix feat"}')
    second = Runtime(config, app.say, app.ask)
    assert "commits" in second.context() and "prefix feat" not in second.context()
    assert "prefix feat" in await second.turn('!memory_read {"name":"commits"}')
    second.memory.write("commits", "约定", "prefix fix")
    assert "prefix fix" in app.memory.read("commits")
    await second.close()


async def test_12_merge(app, monkeypatch):
    for i in range(5):
        app.journal.record("begin", prompt="约定")
        app.memory.write("item" + str(i), "约定", "重复")

    async def extract(kind, *args):
        assert kind == "记忆整理"
        return '{"name":"item0","title":"合并","body":"整理","merge":["item1"]}'

    monkeypatch.setattr(app.requests, "auxiliary", extract)
    await app.memory.extract(app.requests, "重复")
    assert "item1" not in app.memory.index()
    assert (app.memory.folder / "archive/item1.md").is_file()


@pytest.mark.parametrize("choice", ["both", "chat", "files"])
async def test_13_rewind(app, config, choice):
    app.policy.change("acceptEdits")
    await app.turn('!write_file {"path":"a.txt","content":"A"}')
    await app.turn('!edit_file {"path":"a.txt","old_string":"A","new_string":"B"}')
    await app.turn('!write_file {"path":"created.txt","content":"data"}')
    j = Journal(config, app.journal.sid)
    j.rewind(1, choice, Workspace(j))
    assert (app.ws.root / "a.txt").read_text() == ("B" if choice == "chat" else "A")
    assert (app.ws.root / "created.txt").exists() == (choice == "chat")
    assert len(Journal(config, j.sid).turns) == (3 if choice == "files" else 1)


async def test_13_conflict(app):
    app.policy.change("acceptEdits")
    await app.turn('!write_file {"path":"a.txt","content":"A"}')
    p = app.ws.root / "a.txt"
    p.write_text("user")
    with pytest.raises(ValueError, match="外部"):
        app.journal.rewind(0, "both", app.ws)
    assert p.read_text() == "user"


async def test_14_compact(app, config):
    (app.ws.root / "a").write_text("recent")
    await app.turn("@a")
    await app.turn("hello")
    await app.compact()
    j = Journal(config, app.journal.sid)
    assert len(j.turns) == 3 and len(j.history()) == 2 and "recent" in str(j.history())
    app.config = replace(config, compact_at=1)
    await app.turn("more")
    assert app.journal.turns[-2].summary


async def test_15_mcp(config, app):
    server = Path(__file__).parents[1] / "examples" / "echo_mcp.py"
    config.home.mkdir(exist_ok=True)
    (config.home / ".mcp.json").write_text('{"mcpServers":{"demo":{"command":"missing"}}}')
    spec = {"mcpServers": {"demo": {"command": "python", "args": [str(server)]}}}
    (config.root / ".mcp.json").write_text(json.dumps(spec))
    servers = Servers()
    try:
        app.answers.extend(["y", "y"])
        await servers.connect(config, app.ask)
        assert "mcp__demo__echo" in servers.status["demo"]
        client = Runtime(config, app.say, app.ask, servers=servers)
        assert "回显" in client.context()
        assert "MCP_OK" in await client.turn('!mcp__demo__echo {"text":"MCP_OK"}')
        assert "用户拒绝" in await client.turn('!mcp__demo__echo {"text":"denied"}')
        await client.close()
    finally:
        await servers.close()


async def test_16_job(app):
    command = "Write-Output hello" if os.name == "nt" else "echo hello"
    assert "hello" in await app.jobs.shell(command)
    key = app.jobs.start("shell", lambda key: app.jobs.shell(command, key))
    await asyncio.wait_for(app.jobs.ready.wait(), 15)
    await app.jobs.jobs[key].task
    assert "hello" in app.jobs.output(key)
    assert key in app.jobs.drain() and not app.jobs.ready.is_set()


async def test_17_agent(app):
    await app.turn("PRIVATE_HISTORY")
    key = app.spawn("investigate", "explore")
    await app.jobs.jobs[key].task
    assert "PRIVATE_HISTORY" not in (app.jobs.folder / (key + ".json")).read_text(encoding="utf-8")
    assert "investigate" in app.jobs.drain()
    assert len(app.journal.history()) == 2


async def test_18_events(app):
    command = (
        "Write-Output 'one'; Write-Output ''; Write-Output 'two'"
        if os.name == "nt"
        else "printf 'one\\n\\ntwo\\n'"
    )
    key = app.jobs.start("monitor", lambda key: app.jobs.shell(command, key, True))
    await app.jobs.jobs[key].task
    assert len(app.jobs.events) == 3
    await app.turn("收到事件了吗")
    assert "<monitor>" in str(app.requests.details[0]["消息"])
    for i in range(100):
        app.jobs.notify(str(i))
    assert app.jobs.dropped == 20
    assert "20 条" in app.jobs.drain()


async def test_19_image(app, config):
    buf = io.BytesIO()
    Image.new("RGB", (12, 12), "red").save(buf, "PNG")
    (app.ws.root / "img.png").write_bytes(buf.getvalue())
    assert isinstance(app.ws.read("img.png"), BinaryContent)
    await app.turn("@img.png")
    await app.turn('!read_file {"path":"img.png"}')
    assert "iVBOR" not in str(app.requests.details)
    assert b"image/png" in ModelMessagesTypeAdapter.dump_json(Journal(config, app.journal.sid).history())


async def test_20_skills(config, app):
    skill = config.root / ".claude/skills/test"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: do check\n---\nHIDDEN_BODY")
    (skill / "more.txt").write_text("resource")
    app.catalog = Catalog(config)
    assert "do check" in app.context() and "HIDDEN_BODY" not in app.context()
    assert "HIDDEN_BODY" in await app.turn('!load_skill {"name":"demo"}')
    assert app.catalog.load("demo", "more.txt") == "resource"
    with pytest.raises(ValueError):
        app.catalog.load("demo", "../../config")


async def test_21_plan(app):
    app.policy.change("acceptEdits")
    await app.turn("!enter_plan_mode {}")
    assert app.policy.mode == "plan"
    for name in ("run_command", "mcp__demo__echo", "write_file", "memory_write", "monitor"):
        assert await app.policy.check(name, {"path": "test.txt"})
    await app.turn('!write_file {"path":"PLAN.md","content":"draft"}')
    assert app.journal.plan.is_file() and not (app.ws.root / "PLAN.md").exists()
    app.answers.extend(["补充验证", "y"])
    assert "补充验证" in await app.turn("!exit_plan_mode {}")
    assert app.policy.mode == "plan"
    await app.turn("!exit_plan_mode {}")
    assert app.policy.mode == "acceptEdits"


async def test_22_btw_fork(app):
    await app.turn("MAIN_HISTORY")
    await app.btw("one")
    await app.btw("two")
    assert len(app.btw_history) == 6
    key = app.spawn("fork question", "fork")
    await app.jobs.jobs[key].task
    snapshot = (app.jobs.folder / (key + ".json")).read_text(encoding="utf-8")
    assert "MAIN_HISTORY" in snapshot and "fork question" in snapshot
    assert len(app.journal.history()) == 2
    assert app.requests.details[0]["工具"] == app.requests.details[-1]["工具"]
    assert app.requests.details[0]["消息"] == app.requests.details[-1]["消息"][:1]
