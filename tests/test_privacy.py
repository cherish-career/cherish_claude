import unittest
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from privacy import redact, sanitize_messages, is_sensitive


class PrivacyTests(unittest.TestCase):
    def test_copy_masks_private_tool_results(self):
        messages = [ModelResponse([ToolCallPart("read_file", {"path": ".env"}, "t")]),
                    ModelRequest([ToolReturnPart("read_file", "private", "t")])]
        clone = sanitize_messages(messages)
        self.assertEqual(messages[-1].parts[0].content, "private")
        self.assertEqual(clone[-1].parts[0].content, "[REDACTED]")
        self.assertTrue(is_sensitive("demo/.env.local"))
        self.assertFalse(is_sensitive("config.py"))

    def test_mask_credentials(self):
        value = "x" * 24
        for prefix in ("api_key=", "Bearer ", "password: ", "sk-"):
            self.assertNotIn(value, redact(prefix + value))
