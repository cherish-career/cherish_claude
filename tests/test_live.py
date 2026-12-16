"""Explicit opt-in only. No repository data is sent by these tests."""

import os
from dataclasses import replace

import pytest
from PIL import Image

from cherish.config import Config
from cherish.runtime import Runtime

pytestmark = pytest.mark.skipif(os.environ.get("CHERISH_LIVE") != "1", reason="手动开启真实 API 验收")


@pytest.fixture
async def live(tmp_path):
    root = tmp_path / "fixture"
    root.mkdir()
    config = replace(Config.load(root), home=tmp_path / "state", auto_memory=False)
    assert config.provider == "qwen"

    async def deny(prompt):
        return "n"

    app = Runtime(config, print, deny)
    try:
        yield app
    finally:
        print("requests/input/output", app.journal.usage)
        await app.close()


async def test_live_qwen_denial_and_btw(live):
    path = live.config.root / "a.txt"
    path.write_text("unique 729315", encoding="utf-8")
    await live.turn(
        "用 read_file 读取 a.txt 中的数字，然后用 edit_file 改成 000。若被拒绝，停止并报告原数字。"
    )
    assert path.read_text(encoding="utf-8") == "unique 729315"
    assert all(
        any(t in str(r["响应"]) for r in live.requests.details) for t in ("read_file", "edit_file")
    )
    n = len(live.journal.history())
    assert "729315" in await live.btw("原数字是什么？只说数字。")
    assert len(live.journal.history()) == n


async def test_live_qwen_auto_and_rewind(live):
    live.policy.change("auto")
    await live.turn(
        "请用 write_file 在当前项目中新建 hello.txt，内容只有 PING。禁止命令。只答是否成功。"
    )
    path = live.config.root / "hello.txt"
    assert path.read_text(encoding="utf-8").strip() == "PING"
    assert any(
        x["用途"] == "权限审查" and x["模型"] == live.config.review_model for x in live.requests.details
    )
    assert live.journal.rewind(0, "both", live.ws) == 1 and not path.exists()


async def test_live_qwen_image(live):
    Image.new("RGB", (96, 96), "red").save(live.config.root / "sample.png")
    assert "红" in await live.turn("@sample.png 这张图片主要是什么颜色？仅用中文答一个颜色。")


async def test_live_edit_compact_resume(live):
    path = live.config.root / "maths.py"
    path.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    live.policy.change("acceptEdits")
    await live.turn(
        "@maths.py 加法函数有错。只用 edit_file 把 a - b 改为 a + b，不要执行命令，简短回复。"
    )
    assert "return a + b" in path.read_text(encoding="utf-8")
    assert any("edit_file" in str(item["响应"]) for item in live.requests.details)
    assert "maths.py" in await live.compact()
    restored = Runtime(live.config, live.say, live.ask, sid=live.journal.sid)
    try:
        assert len(restored.journal.history()) == 2
        assert "maths.py" in await restored.btw("上次修改的文件名是什么？只回复文件名。")
        assert restored.journal.rewind(0, "both", restored.ws) == 1
        assert "return a - b" in path.read_text(encoding="utf-8")
    finally:
        await restored.close()
