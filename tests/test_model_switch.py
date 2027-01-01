"""模型切换不出网，不修改密钥或供应商。"""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pydantic_ai import models

with patch.dict(os.environ, API_KEY="offline-test"):
    import agent
    import agent.core as core
    import agent.model as config
    import compact
    import main
    import subagents
    from memory import background
    from model_switch import cmd_model, console


class ModelSwitchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(models, "ALLOW_MODEL_REQUESTS", False))
        self.enterContext(patch.object(background, "_background_tasks", set()))
        self.state = SimpleNamespace(
            model_name=config.model.model_name, job_registry=SimpleNamespace(busy=False), live_run=None,
            cache_safe_params=object(), compact_failures=2,
        )
        self.targets = [agent.agent, compact.summarizer, background.fork_agent]
        self.targets.extend(entry.agent for entry in subagents.list_agent_types())
        for target in (*self.targets, config, core, subagents, background, compact):
            self.addCleanup(setattr, target, "model", target.model)
        for module in (agent, core, config):
            self.addCleanup(setattr, module, "MODEL_NAME", module.MODEL_NAME)

    async def test_swap_shared_runtime_without_changing_provider_or_key(self):
        before = config.model
        with console.capture():
            self.assertEqual(await main.handle_command("/model demo/other-model", self.state), "continue")
        selected = config.model
        self.assertEqual(self.state.model_name, "demo/other-model")
        self.assertEqual(self.state.compact_failures, 0)
        self.assertIsNone(self.state.cache_safe_params)
        self.assertIs(selected.client, before.client)
        self.assertIs(selected.provider, before.provider)
        self.assertEqual(selected.settings, before.settings)
        self.assertIs(core.model, selected)
        self.assertIs(subagents.model, selected)
        self.assertTrue(all(target.model is selected for target in self.targets))

    async def test_busy_session_invalid_input_or_init_error_keep_model_and_cache(self):
        before = config.model
        cache = self.state.cache_safe_params
        with console.capture() as output:
            cmd_model(self.state)
            self.state.job_registry.busy = True
            cmd_model(self.state, "busy")
            self.state.job_registry.busy = False
            self.state.side_request_running = True
            cmd_model(self.state, "side")
            self.state.side_request_running = False
            task = Mock()
            task.done.return_value = False
            background._background_tasks.add(task)
            cmd_model(self.state, "pending")
            background._background_tasks.clear()
            cmd_model(self.state, "https://example.invalid")
            with patch("model_switch.OpenAIChatModel", side_effect=ValueError("internal")):
                cmd_model(self.state, "unavailable")
        messages = output.get()
        self.assertEqual(messages.count("正在运行"), 3)
        self.assertNotIn("example.invalid", messages)
        self.assertNotIn("internal", messages)
        self.assertIs(config.model, before)
        self.assertIs(self.state.cache_safe_params, cache)
