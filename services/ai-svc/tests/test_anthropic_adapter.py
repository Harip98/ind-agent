import json
import unittest

import httpx

from copilot.anthropic import AnthropicLLM, schema_matches
from copilot.ollama import OllamaError, OllamaOutputError

SCHEMA = {"type": "object", "properties": {"ref": {"type": "string", "enum": ["O1"]}},
          "required": ["ref"]}


def client(value):
    def response(req):
        body = json.loads(req.content)
        assert body["tool_choice"] == {"type": "tool", "name": "submit_json"}
        assert body["tools"][0]["input_schema"] == SCHEMA
        return httpx.Response(200, json={"content": [{"type": "tool_use", "id": "t1",
            "name": "submit_json", "input": value}], "stop_reason": "tool_use",
            "usage": {"input_tokens": 100, "output_tokens": 20}})
    return AnthropicLLM("fake", "claude-test", 1, transport=httpx.MockTransport(response))


class TestAnthropic(unittest.TestCase):
    def test_structured_report(self):
        result = client({"ref": "O1"}).generate_json("policy", "user", SCHEMA)
        self.assertEqual(result.data, {"ref": "O1"})
        self.assertEqual(result.prompt_tokens, 100)

    def test_invalid_reference_is_failed_draft(self):
        with self.assertRaises(OllamaOutputError):
            client({"ref": "O999"}).generate_json("policy", "user", SCHEMA)

    def test_nested_caps_and_required_fields(self):
        schema = {"type": "array", "maxItems": 1, "items": SCHEMA}
        self.assertTrue(schema_matches([{"ref": "O1"}], schema))
        self.assertFalse(schema_matches([{}], schema))
        self.assertFalse(schema_matches([{"ref": "O1"}, {"ref": "O1"}], schema))
        self.assertTrue(schema_matches(None, {"type": ["string", "null"]}))

    def test_http_error_is_dependency_failure(self):
        llm = AnthropicLLM("fake", "claude-test", 1, transport=httpx.MockTransport(
            lambda req: httpx.Response(503, text="sensitive")))
        with self.assertRaisesRegex(OllamaError, "HTTP 503"):
            llm.generate_json("policy", "user", SCHEMA)

    def test_tool_turn_keeps_native_ids(self):
        llm = AnthropicLLM("fake", "claude-test", 1, transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"content": [{"type": "tool_use", "id": "test",
                "name": "list_assets", "input": {}}], "stop_reason": "tool_use",
                "usage": {"input_tokens": 1, "output_tokens": 2}})))
        turn = llm.chat([{"role": "user", "content": "go"}], [{"function": {
            "name": "list_assets", "description": "list", "parameters": {"type": "object"}}}])
        self.assertEqual(turn.message["tool_calls"][0]["id"], "test")
        self.assertEqual(turn.message["claude_content"][0]["id"], "test")


def test_hosted_provider_requires_explicit_opt_in(monkeypatch):
    from copilot import api
    from copilot.config import Settings

    def select(enabled):
        return Settings(_env_file=None, llm_provider="anthropic", llm_model="claude-test",
                        anthropic_api_key="fake", allow_hosted_llm=enabled)

    monkeypatch.setattr(api, "get_settings", lambda: select(False))
    deps = api.default_deps()
    assert deps.llm is None and deps.tool_llm is None
    monkeypatch.setattr(api, "get_settings", lambda: select(True))
    deps = api.default_deps()
    assert isinstance(deps.llm, AnthropicLLM) and deps.tool_llm is deps.llm
