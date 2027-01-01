"""真实执行 read_file 和子 Agent 工具循环，模型、文件和会话均在本地隔离。"""
import asyncio
import base64
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai import BinaryContent, models
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

with patch.dict(os.environ, API_KEY="offline-test"):
    import background_jobs
    import images
    import main
    import permissions
    import session
    import subagents
    import tasks_store
    from agent import AgentDeps
    from agent.tools import edit_file, read_file, run_agent, write_file


# 一个 1 × 1 的 PNG，不依赖本机图片、剪贴板或额外的图像库。
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class ImageToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(session, "STORAGE_ROOT", root / "history"))
        self.enterContext(patch.object(tasks_store, "_data_root", return_value=root))
        self.enterContext(patch.object(background_jobs, "JOBS_ROOT", root / "jobs"))
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(permissions, "state", permissions.PermissionState()))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.state = main.SessionState()
        self.ctx = SimpleNamespace(deps=AgentDeps(
            self.state.read_file_state, None, job_registry=self.state.job_registry,
        ))
        self.path = "原始 截图.PNG"
        Path(self.path).write_bytes(PNG)

    def assert_png(self, content):
        self.assertIsInstance(content, BinaryContent)
        self.assertEqual(content.media_type, "image/png")
        self.assertEqual(content.data, PNG)

    def test_image_ignores_paging_and_does_not_authorize_text_edits(self):
        self.assert_png(read_file(self.ctx, self.path, offset=100, limit=1))
        self.assert_png(read_file(self.ctx, self.path))
        self.assertEqual(self.state.read_file_state.paths(), [])
        with self.assertRaises(ModelRetry):
            edit_file(self.ctx, self.path, "a", "b")
        with self.assertRaises(ModelRetry):
            write_file(self.ctx, self.path, "替换")
        self.assertEqual(Path(self.path).read_bytes(), PNG)

    def test_missing_image_requests_correction_and_unreadable_image_returns_error(self):
        with self.assertRaisesRegex(ModelRetry, "不存在"):
            read_file(self.ctx, "missing.png")
        for error in (PermissionError("拒绝访问"), ValueError("不支持的格式")):
            with self.subTest(error=error), patch.object(images, "load_image", side_effect=error):
                self.assertIn("无法读取图片", read_file(self.ctx, self.path))
        self.assertEqual(self.state.read_file_state.paths(), [])

    async def test_model_receives_binary_tool_result_in_next_request(self):
        calls = []

        async def stream(messages, info):
            calls.append(messages[-1].parts)
            if len(calls) == 1:
                args = json.dumps({"path": self.path})
                yield {0: DeltaToolCall("read_file", args, tool_call_id="read-png")}
            else:
                yield "已收到截图"

        with (
            patch.object(permissions, "prompt_approval") as approval,
            main.agent.override(model=FunctionModel(stream_function=stream)),
        ):
            await main.run_agent_loop(f"请用 read_file 查看 {self.path}", self.state)
        approval.assert_not_awaited()
        self.assertEqual(len(calls), 2)
        result, = calls[1]
        self.assertIsInstance(result, ToolReturnPart)
        self.assertEqual((result.tool_name, result.tool_call_id), ("read_file", "read-png"))
        self.assert_png(result.content)
        self.assertEqual(self.state.read_file_state.paths(), [])
        saved = session.load_history(self.state.session_id)
        self.assert_png(saved[-2].parts[0].content)

    async def test_subagent_log_has_summary_and_transcript_keeps_image(self):
        async def respond(messages, info):
            if len(messages) == 1:
                call = ToolCallPart("read_file", {"path": self.path}, tool_call_id="child-png")
                return ModelResponse([call])
            self.assert_png(messages[-1].parts[0].content)
            return ModelResponse([TextPart("图片已收到")])

        child = subagents.get_agent_type("explore")
        registry = self.state.job_registry
        with child.agent.override(model=FunctionModel(respond)):
            await run_agent(self.ctx, "检查截图", f"读取 {self.path}", "explore")
            await asyncio.wait_for(registry.drain(), 5)
        job, = registry.list()
        self.assertEqual(job.result, "图片已收到")
        log = job.log_path.read_text(encoding="utf-8")
        self.assertIn(images.describe(BinaryContent(data=PNG, media_type="image/png")), log)
        for raw in ("BinaryContent", "iVBORw0KGgo", r"\x89PNG"):
            self.assertNotIn(raw, log)
        path = session.subagent_file(self.state.session_id, job.id)
        saved = session._parse_history(path.read_bytes())
        self.assert_png(saved[-2].parts[0].content)
