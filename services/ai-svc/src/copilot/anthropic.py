"""Opt-in Claude report writer and read-only tool-turn provider."""
import time

import httpx

from copilot.claude_wire import ClaudeProtocolError, decode_response, input_total, messages_payload
from copilot.llm import LLMResult, ToolTurn
from copilot.ollama import OllamaError, OllamaOutputError

ENDPOINT = "https://api.anthropic.com/v1/messages"


def schema_matches(value, schema: dict) -> bool:
    """Validate the JSON Schema subset used by report_schema and ASSET_SCHEMA."""
    types = schema.get("type")
    if isinstance(types, list):
        return any(schema_matches(value, {**schema, "type": t}) for t in types)
    if types == "object":
        if not isinstance(value, dict) or not all(k in value for k in schema.get("required", [])):
            return False
        props = schema.get("properties", {})
        return all(k in props and schema_matches(v, props[k]) for k, v in value.items())
    if types == "array":
        return (isinstance(value, list) and schema.get("minItems", 0) <= len(value)
                <= schema.get("maxItems", float("inf"))
                and all(schema_matches(v, schema.get("items", {})) for v in value))
    if types == "string":
        if not isinstance(value, str) or len(value) > schema.get("maxLength", float("inf")):
            return False
    elif types == "null":
        if value is not None:
            return False
    elif types is not None:
        return False  # fail closed for future schema types
    return "enum" not in schema or value in schema["enum"]


class AnthropicLLM:
    """Same provider implements the existing LLM and ToolLLM protocols."""
    def __init__(self, api_key: str, model: str, timeout_s: float, *, transport=None):
        if not api_key or not model.startswith("claude-"):
            raise ValueError("anthropic requires an API key and explicit Claude model ID")
        self.name, self._key, self._timeout, self._transport = model, api_key, timeout_s, transport

    def _request(self, history, tools, *, force=None):
        start = time.perf_counter()
        try:
            system, messages = messages_payload(history)
            request = {"model": self.name, "system": system, "messages": messages,
                       "max_tokens": 2048, "tools": tools}
            if force:
                request["tool_choice"] = {"type": "tool", "name": force}
                request["thinking"] = {"type": "disabled"}
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                response = client.post(ENDPOINT, json=request, headers={
                    "x-api-key": self._key, "anthropic-version": "2023-06-01"})
                response.raise_for_status()
                raw = response.json()
        except httpx.HTTPStatusError as exc:
            raise OllamaError(f"anthropic HTTP {exc.response.status_code}") from None
        except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError, ClaudeProtocolError) as exc:
            raise OllamaError(f"anthropic {type(exc).__name__}") from None
        seconds = time.perf_counter() - start
        try:
            text, calls, blocks, reason, counts = decode_response(raw)
        except (KeyError, TypeError, ValueError, AttributeError, ClaudeProtocolError):
            # An incomplete response is a failed draft, not a dependency outage.
            raw = raw if isinstance(raw, dict) else {}
            usage = raw.get("usage", {})
            usage = usage if isinstance(usage, dict) else {}
            usage = {k: v for k, v in usage.items() if type(v) is int and v >= 0}
            raise OllamaOutputError("invalid or incomplete Claude response", usage={
                "prompt_tokens": sum(usage.get(k, 0) for k in
                                     ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
                "completion_tokens": usage.get("output_tokens", 0), "seconds": seconds,
                "done_reason": raw.get("stop_reason") or ""}) from None
        return text, calls, blocks, reason, counts, seconds

    def generate_json(self, system: str, user: str, schema: dict) -> LLMResult:
        result = self._request([{"role": "system", "content": system}, {"role": "user", "content": user}],
                               [{"name": "submit_json", "description": "Return the requested structured answer.",
                                 "input_schema": schema}], force="submit_json")
        _, calls, blocks, reason, counts, seconds = result
        inputs = [b["input"] for b in blocks if b["type"] == "tool_use" and b["name"] == "submit_json"]
        if len(calls) != 1 or len(inputs) != 1 or not schema_matches(inputs[0], schema):
            raise OllamaOutputError("Claude draft did not match output schema", usage={
                "prompt_tokens": input_total(counts), "completion_tokens": counts["output_tokens"],
                "seconds": seconds, "done_reason": reason})
        return LLMResult(inputs[0], input_total(counts), counts["output_tokens"], seconds, reason)

    def chat(self, messages: list[dict], tools: list[dict]) -> ToolTurn:
        specs = [{"name": t["function"]["name"], "description": t["function"]["description"],
                  "input_schema": t["function"]["parameters"]} for t in tools]
        text, calls, blocks, _, counts, seconds = self._request(messages, specs)
        return ToolTurn({"role": "assistant", "content": text, "tool_calls": calls, "claude_content": blocks},
                        input_total(counts), counts["output_tokens"], seconds)
