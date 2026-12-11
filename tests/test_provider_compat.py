from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import yaml

from revit_harness import llm as llm_module
from revit_harness.lean import functions
from revit_harness.config_file import ConfigError
from revit_harness.llm import (
    CallStats, LLMSettings, ProviderMemory, ToolCall, Usage, parse_responses_usage, responses_input,
    stream_completion, with_call_extras,
)
from revit_harness.models import load_models, parse_models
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
    ("long-fake-key-for-tests", "bad_long-fake-key-for-tests", "Model endpoint included a credential in its reply"),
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


def test_responses_usage_mapping():
    assert parse_responses_usage(USAGE) == Usage(input=9668, output=255, cache_read=9594, cache_write=71)
    # No cache fields: unknown, never 0; output_tokens already holds the reasoning.
    assert parse_responses_usage({"input_tokens": 10, "output_tokens": 5,
                                  "output_tokens_details": {"reasoning_tokens": 4}}) == Usage(10, 5, None, None)
    assert parse_responses_usage(None) == Usage()
    assert parse_responses_usage({"input_tokens": -1, "output_tokens": "3"}) == Usage()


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


def test_a_long_timeout_extends_the_call_deadline():
    assert llm_module.call_deadline(llm_module.DEFAULT_TIMEOUT) == llm_module.MODEL_CALL_DEADLINE
    assert llm_module.call_deadline(10) == llm_module.MODEL_CALL_DEADLINE
    assert llm_module.call_deadline(900) >= 900 + llm_module.MODEL_CALL_DEADLINE - llm_module.DEFAULT_TIMEOUT


GOOD = "models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K%s}\nroles: {planner: main}\n"


@pytest.mark.parametrize("fields, problem", [
    (", api: completions", "models.main.api: must be one of chat, responses"),
    (", api: Responses", "models.main.api: must be one of chat, responses"),
    (", max_tokens_param: max_output_tokens", "models.main.max_tokens_param: must be one of max_tokens, "
                                              "max_completion_tokens"),
    (", api: responses, max_tokens_param: max_completion_tokens", "max_tokens_param: chat api only"),
    (", reasoning_effort: minimal", "models.main.reasoning_effort: must be one of low, medium, high, xhigh"),
    (", reasoning_effort: none", "models.main.reasoning_effort: must be one of"),
    (", reasoning_effort: test-made-up-0123456789abcdef", "models.main.reasoning_effort: must be one of"),
    (", timeout_s: 9", "models.main.timeout_s: must be a whole number of seconds from 10 to 900"),
    (", timeout_s: 901", "models.main.timeout_s: must be a whole number"),
    (", timeout_s: '60'", "models.main.timeout_s: must be a whole number"),
    (", timeout_s: 60.5", "models.main.timeout_s: must be a whole number"),
    (", timeout_s: true", "models.main.timeout_s: must be a whole number"),
    (", vision: 'false'", "models.main.vision: must be a boolean"),
    (", top_p: 0.5", "models.main: 'top_p' is not a field of an entry (base_url, model, api_key_env, max_tokens, "
                     "temperature, api, max_tokens_param, reasoning_effort, timeout_s, vision)"),
])
def test_bad_provider_options_refuse_the_start(tmp_path, fields, problem):
    with pytest.raises(ConfigError) as exc:
        parse_models(yaml.safe_load(GOOD % fields), tmp_path / "models.yml")
    assert problem in str(exc.value)
    assert "test-made-up" not in str(exc.value)


def test_good_provider_options_are_read(tmp_path):
    models = parse_models(yaml.safe_load(GOOD % (", api: responses, reasoning_effort: xhigh, timeout_s: 900")),
                          tmp_path / "models.yml")
    entry = models.entries["main"]
    assert (entry.api, entry.max_tokens_param, entry.reasoning_effort, entry.timeout_s) == (
        "responses", None, "xhigh", 900)
    models = parse_models(yaml.safe_load(GOOD % (", api: chat, max_tokens_param: max_tokens, timeout_s: 10")),
                          tmp_path / "models.yml")
    entry = models.entries["main"]
    assert (entry.api, entry.max_tokens_param, entry.timeout_s) == ("chat", "max_tokens", 10)


def commented_examples(text: str) -> list[str]:
    """The commented example files of models.example.yml: each run of ``# `` lines from a
    ``# models:`` line to the next bare ``#``, uncommented."""
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in text.splitlines():
        if line == "# models:":
            current = []
            blocks.append(current)
        if current is not None:
            if not line.startswith("# "):
                current = None
                continue
            current.append(line[2:])
    return ["\n".join(lines) + "\n" for lines in blocks]


def test_the_example_file_and_its_commented_examples_are_valid(tmp_path):
    example = Path(__file__).resolve().parent.parent / "models.example.yml"
    models = load_models(example, explicit=True)
    assert models is not None and models.entry("planner")
    blocks = commented_examples(example.read_text(encoding="utf-8"))
    assert len(blocks) == 6                       # one model, two providers, OpenAI, Gemini, Grok, relay
    read = [parse_models(yaml.safe_load(text), tmp_path / "x.yml") for text in blocks]
    by_entry = {m.entry("planner").name: m.entry("planner") for m in read}
    assert by_entry["grok"].base_url == "https://api.x.ai/v1" and by_entry["grok"].api_key_env == "XAI_API_KEY"
    assert by_entry["grok"].model == "YOUR_GROK_MODEL_ID" and by_entry["grok"].api is None
    assert by_entry["relay"].api_key_env == "RELAY_API_KEY"
    assert by_entry["relay"].model == "YOUR_RELAY_MODEL_ID"
    openai = next(m for m in read if "api.openai.com" in m.entry("planner").base_url)
    assert openai.entry("planner").api == "responses" and openai.entry("planner").reasoning_effort == "low"
    gemini = next(m for m in read if "generativelanguage" in m.entry("planner").base_url)
    assert gemini.entry("planner").timeout_s == 600 and gemini.entry("planner").max_tokens == 16384


def test_a_cut_reply_with_text_or_a_call_is_still_a_reply(monkeypatch):
    """Mutation: discard streamed text or tool calls when finish_reason is length."""
    provider = Provider()
    provider.chat.script("planner", {"content": "Half a sen", "finish": "length"},
                         {"content": "", "finish": "length", "tool_calls": [{"name": "list_tools", "arguments": {}}]})
    real_client = httpx.AsyncClient
    monkeypatch.setattr(llm_module.httpx, "AsyncClient",
                        lambda *a, **k: real_client(*a, **{**k, "transport": provider.transport}))
    llm = LLMSettings(base_url="https://m.example/v1", model="m", api_key="made-up-key")

    async def run():
        return [item async for item in stream_completion(llm, [{"role": "user", "content": "x"}], stats=CallStats())]

    assert "".join(asyncio.run(run())) == "Half a sen"
    items = asyncio.run(run())
    assert [c.name for c in items[-1]] == ["list_tools"]


def test_the_memory_keeps_no_value_too_large_and_no_more_calls_than_the_history():
    assert llm_module.MEMORY_CALLS == 64 and llm_module.MEMORY_VALUE_MAX == 64 * 1024
    memory = ProviderMemory(limit=3, value_max=100)
    small, large = ToolCall("c1", "q", "{}"), ToolCall("c2", "q", "{}")
    memory.remember("o", small, {"sig": "x"})
    memory.remember("o", large, {"sig": "x" * 200})
    assert memory.recall("o", small.as_message_part()) == {"sig": "x"}
    assert memory.recall("o", large.as_message_part()) is None                  # not kept: goes back plain
    memory.remember("o", large, {"sig": "y"})                                     # and stays unusable
    assert memory.recall("o", large.as_message_part()) is None
    memory.remember("o", small, {"sig": "x"})                                     # the same value again: fine
    assert memory.recall("o", small.as_message_part()) == {"sig": "x"}
    for i in range(5):
        memory.remember("o", ToolCall(f"n{i}", "q", "{}"), {"i": i})
    assert len(memory) == 3


@pytest.mark.parametrize("api, param", [("chat", "max_completion_tokens"), ("responses", "max_output_tokens")])
@pytest.mark.parametrize("override", [False, True])
def test_empty_reply_at_limit_and_request_title(provider, api, param, override):
    llm = LLMSettings("https://model.example/v1", "model-id", "test-key-only")
    kwargs = {"title": "example-client"} if override else {}
    if api == "chat":
        provider.chat.script("planner", {"content": "", "finish": "length"})
        kwargs["max_tokens_param"] = param
    else:
        provider.replies.append({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}})

    async def run():
        return [item async for item in stream_completion(
            llm, [{"role": "user", "content": "hello"}], api=api, max_tokens=1024, **kwargs)]

    with pytest.raises(llm_module.OutputLimitError) as error:
        asyncio.run(run())
    assert (error.value.param, error.value.limit) == (param, 1024)
    request, = provider.sent
    assert request["body"][param] == 1024
    assert request["title"] == ("example-client" if override else "revit-harness")


REASONING = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "made-up-encrypted-reasoning"}


USAGE_NO_CACHE = {"input_tokens": 1200, "output_tokens": 30, "total_tokens": 1230}


def call_item(name: str, args: dict, call_id: str) -> dict:
    return {"type": "function_call", "id": f"fc_{call_id}", "call_id": call_id, "name": name,
            "arguments": json.dumps(args), "status": "completed"}


def message_item(text: str) -> dict:
    return {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def reply(*output, usage=None, status="completed", incomplete=None) -> dict:
    return {"id": "resp_1", "object": "response", "status": status, "output": list(output), "usage": usage,
            "incomplete_details": incomplete}


def test_responses_round_trip_with_reasoning_and_tools(provider):
    levels = call_item("query", {"kind": "levels"}, "call_abc")
    provider.replies += [reply(REASONING, levels, usage=USAGE),
                         reply(message_item("Two levels: L1 and L2."), usage=USAGE_NO_CACHE)]
    llm = LLMSettings("https://main.example/v1", "main-model", "test-responses-key")
    messages = [{"role": "system", "content": "Use tools."}, {"role": "user", "content": "levels?"}]
    memory = ProviderMemory()
    stats = CallStats()

    async def complete():
        return [item async for item in stream_completion(llm, messages, api="responses", tools=functions(False),
                                                         reasoning_effort="low", max_tokens=2048,
                                                         memory=memory, stats=stats)]

    calls, = asyncio.run(complete())
    assert stats.usage == parse_responses_usage(USAGE)
    messages.extend([llm_module.assistant_message("", calls), llm_module.tool_message(calls[0], ["L1", "L2"])])
    assert asyncio.run(complete()) == ["Two levels: L1 and L2."]
    assert stats.usage == parse_responses_usage(USAGE_NO_CACHE)
    first, second = provider.responses_bodies()
    assert first["store"] is False and first["max_output_tokens"] == 2048 and "temperature" not in first
    assert first["reasoning"] == {"effort": "low"} and first["include"] == ["reasoning.encrypted_content"]
    assert first["tools"] == [{"type": "function", **t["function"], "strict": False} for t in functions(False)]
    assert second["input"][:2] == first["input"]
    assert second["input"][2:4] == [REASONING, levels]
    assert second["input"][4] == {"type": "function_call_output", "call_id": "call_abc",
                                  "output": json.dumps(["L1", "L2"])}
    assert all(request["authorization"] == "Bearer test-responses-key" for request in provider.sent)
    assert all(request["url"] == "https://main.example/v1/responses" for request in provider.sent)
