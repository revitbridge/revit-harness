import asyncio
import time

import httpx
import pytest

from revit_harness import llm as llm_module
from revit_harness.llm import LLMError, LLMSettings


def test_stream_completion_parses_openai_sse(monkeypatch):
    """Mutation: drop an SSE delta, send the wrong bearer token, or expose the refused credential."""
    body = (
        'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"A"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"B"}}]}\n\n'
        "data: [DONE]\n\n"
    )
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        if request.headers.get("authorization") == "Bearer fake-bad-key":
            return httpx.Response(401, text='{"error":"bad key"}')
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    real_client = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(llm_module.httpx, "AsyncClient", patched)

    async def collect(key):
        settings = LLMSettings(base_url="https://api.example/v1", model="m", api_key=key)
        return [t async for t in llm_module.stream_completion(settings, [{"role": "user", "content": "x"}])]

    assert asyncio.run(collect("fake-good-key")) == ["A", "B"]
    assert captured["url"] == "https://api.example/v1/chat/completions"
    assert captured["auth"] == "Bearer fake-good-key"

    with pytest.raises(LLMError) as exc:
        asyncio.run(collect("fake-bad-key"))
    assert exc.value.status == 502 and "HTTP 401" in str(exc.value) and "Bearer" not in str(exc.value)


def test_a_trickling_endpoint_cannot_hold_a_call_forever(monkeypatch):
    """Mutation: enforce only a per-read timeout and allow a trickling stream to run past the deadline."""
    monkeypatch.setattr(llm_module, "MODEL_CALL_DEADLINE", 0.5)

    async def trickle():
        yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
        for _ in range(40):                                   # 4 s in all if nothing stops it
            await asyncio.sleep(0.1)
            yield b'data: {"choices":[{"delta":{"content":"."}}]}\n\n'
        yield b"data: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=trickle())

    real_client = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(llm_module.httpx, "AsyncClient", patched)

    async def collect():
        settings = LLMSettings(base_url="https://api.example/v1", model="m", api_key="fake-key")
        got = []
        async for item in llm_module.stream_completion(settings, [{"role": "user", "content": "x"}]):
            got.append(item)
        return got

    t0 = time.monotonic()
    with pytest.raises(LLMError) as exc:
        asyncio.run(collect())
    assert time.monotonic() - t0 < 2.0
    assert exc.value.status == 502 and "0.5" in str(exc.value)


def test_a_redirect_from_the_model_endpoint_is_not_followed(monkeypatch):
    """Mutation: follow a model endpoint's redirect to another address."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

    real_client = httpx.AsyncClient

    def patched(*args, **kwargs):
        assert kwargs.get("follow_redirects") is False          # pinned, not left to a default
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(llm_module.httpx, "AsyncClient", patched)

    async def collect():
        settings = LLMSettings(base_url="https://8.8.8.8/v1", model="m", api_key="fake-key")
        return [t async for t in llm_module.stream_completion(settings, [{"role": "user", "content": "x"}])]

    with pytest.raises(LLMError) as exc:
        asyncio.run(collect())
    assert seen == ["https://8.8.8.8/v1/chat/completions"]
    assert exc.value.status == 502 and "302" in str(exc.value) and "169.254" not in str(exc.value)


def test_an_unrequestable_server_url_is_a_model_error_not_a_crash(monkeypatch):
    """Mutation: let a malformed URL reach the transport or escape as a raw exception."""
    from tests.test_llm_usage import _scripted
    seen = _scripted(monkeypatch, [])

    async def collect():
        settings = LLMSettings(base_url="https://8.8.8.8/a\tb", model="m", api_key="fake-key")
        return [t async for t in llm_module.stream_completion(settings, [{"role": "user", "content": "x"}])]

    with pytest.raises(LLMError) as exc:
        asyncio.run(collect())
    assert "not a valid URL" in str(exc.value) and seen == []
