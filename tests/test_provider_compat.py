from __future__ import annotations

import json
import httpx
import pytest
import yaml

from revit_harness import llm as llm_module
from revit_harness.config_file import ConfigError
from revit_harness.llm import (
    LLMSettings, ProviderMemory, ToolCall, responses_input, stream_completion, with_call_extras,
)
from revit_harness.models import parse_models
from tests.fake_model import FakeModel


class Provider:
    """``/responses`` answers the next of ``replies`` (a Responses object, or an httpx.Response);
    ``/chat/completions`` goes to a role-scripted chat model. Every request is kept with its URL,
    Authorization and the read timeout of the client that sent it."""

    def __init__(self):
        self.chat = FakeModel([])
        self.replies: list = []
        self.sent: list[dict] = []
        self.timeouts: list[float | None] = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        self.sent.append({"url": str(request.url), "authorization": request.headers.get("authorization"),
                          "title": request.headers["x-title"], "body": body})
        if str(request.url).endswith("/responses"):
            if not self.replies:
                return httpx.Response(500, text='{"error": "no reply scripted"}')
            reply = self.replies.pop(0)
            return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)
        return self.chat._handle(request)

    def responses_bodies(self) -> list[dict]:
        return [s["body"] for s in self.sent if s["url"].endswith("/responses")]


@pytest.fixture
def provider(monkeypatch):
    fake = Provider()
    real_client = httpx.AsyncClient

    def patched(*args, **kwargs):
        timeout = kwargs.get("timeout")
        fake.timeouts.append(timeout.read if isinstance(timeout, httpx.Timeout) else None)
        kwargs["transport"] = fake.transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(llm_module.httpx, "AsyncClient", patched)
    return fake


USAGE = {"input_tokens": 9668, "input_tokens_details": {"cached_tokens": 9594, "cache_write_tokens": 71},
         "output_tokens": 255, "output_tokens_details": {"reasoning_tokens": 40}, "total_tokens": 9923}


def test_responses_short_key_in_text_passes_and_echoed_error_body_is_dropped(provider, runner):
    """Mutation: reject a short key in successful Responses output or disclose an HTTP error echo of it."""
    text = "Grid spacing is 600 x 600."
    provider.replies.extend([{"status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": text}]}]},
        httpx.Response(400, text="bad value x")])

    async def read():
        settings = LLMSettings("https://fake.example/v1", "fake-model", "x")
        return [part async for part in stream_completion(settings, [], api="responses")]

    assert runner.run(read()) == [text]
    with pytest.raises(llm_module.LLMError) as error:
        runner.run(read())
    assert str(error.value) == "Model endpoint returned HTTP 400"


@pytest.mark.parametrize("key,code,detail", [
    ("x", "context_length_exceeded", "Model endpoint reported the response failed (context_length_exceeded)"),
])
def test_failed_responses_code_uses_registered_key_length(provider, runner, key, code, detail):
    """Mutation: hide an ordinary failure code for key x, or expose a registered key echoed in that code."""
    provider.replies.append({"status": "failed", "error": {"code": code}})

    async def read():
        settings = LLMSettings("https://fake.example/v1", "fake-model", key)
        return [part async for part in stream_completion(settings, [], api="responses")]

    with pytest.raises(llm_module.LLMError) as error:
        runner.run(read())
    assert str(error.value) == detail


def test_responses_input_mapping_without_memory():
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": [{"type": "text", "text": "hi"}]},
                {"role": "assistant", "content": "Reading.", "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "query", "arguments": '{"kind":"levels"}'}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "[1]"},
                {"role": "assistant", "content": None}]
    assert responses_input(messages) == [
        {"role": "system", "content": "sys"}, {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "Reading."},
        {"type": "function_call", "call_id": "c1", "name": "query", "arguments": '{"kind":"levels"}'},
        {"type": "function_call_output", "call_id": "c1", "output": "[1]"}]


def test_extra_keys_are_kept_per_call_and_provider(monkeypatch):
    memory = ProviderMemory(limit=2)
    first = ToolCall("call_0", "query", "{}", extra={"extra_content": 1})
    memory.remember("u\nm", first, {"extra_content": 1})
    part = first.as_message_part()
    messages = [{"role": "assistant", "content": None, "tool_calls": [part]}]
    assert with_call_extras(messages, memory, "u\nm")[0]["tool_calls"][0]["extra_content"] == 1
    assert with_call_extras(messages, memory, "other\nm") is messages             # another endpoint
    same_id = {**part, "function": {"name": "query", "arguments": '{"kind": "x"}'}}
    assert memory.recall("u\nm", same_id) is None                                # same id, another call
    assert messages[0]["tool_calls"][0] == part                                  # never changed in place
    for i in range(3):
        memory.remember("u\nm", ToolCall(f"c{i}", "q", "{}"), {"k": i})
    assert len(memory) == 2 and memory.recall("u\nm", part) is None              # oldest forgotten
    assert with_call_extras(messages, None, "u\nm") is messages


GOOD = "models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K%s}\nroles: {planner: main}\n"


@pytest.mark.parametrize("fields,problem", [
    (", api: Responses", "models.main.api: must be one of chat, responses"),
    (", api: responses, max_tokens_param: max_completion_tokens", "max_tokens_param: chat api only"),
    (", timeout_s: '60'", "models.main.timeout_s: must be a whole number"),
])
def test_bad_provider_options_refuse_the_start(tmp_path, fields, problem):
    with pytest.raises(ConfigError) as exc:
        parse_models(yaml.safe_load(GOOD % fields), tmp_path / "models.yml")
    assert problem in str(exc.value)
    assert "test-made-up" not in str(exc.value)


def call_item(name: str, args: dict, call_id: str) -> dict:
    return {"type": "function_call", "id": f"fc_{call_id}", "call_id": call_id, "name": name,
            "arguments": json.dumps(args), "status": "completed"}


def message_item(text: str) -> dict:
    return {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def reply(*output, usage=None, status="completed", incomplete=None) -> dict:
    return {"id": "resp_1", "object": "response", "status": status, "output": list(output), "usage": usage,
            "incomplete_details": incomplete}
