import asyncio
from dataclasses import replace
from pathlib import Path

import yaml

from revit_harness import llm, models, ports
from revit_harness.lean import functions
from tests.test_models_file import MIXED
from tests.test_provider_compat import USAGE, message_item, provider, reply  # noqa: F401 - provider fixture


def test_stream_passes_target_title_and_options(provider, monkeypatch):
    data = yaml.safe_load(MIXED)
    data["models"]["small"].update(api="responses", timeout_s=33)
    config = models.parse_models(data, Path("models.yml"))
    monkeypatch.setenv("W5A_FAKE_SMALL_KEY", "fake-responses-key")
    monkeypatch.setenv("W5A_FAKE_MAIN_KEY", "fake-main-key")
    model_port = ports.FileModels(config, title="test-run")
    context = [{"role": "user", "content": "Inspect"}]
    stats = llm.CallStats()
    provider.replies.append(reply(message_item("OK"), usage=USAGE))

    async def stream():
        target = await model_port.resolve_entry("small")
        assert target == replace(await ports.FileModels(config).resolve_entry("small"), title="test-run")
        assert target == await model_port.resolve_entry("small")
        assert "fake-responses-key" not in repr(target)
        return [item async for item in model_port.stream(target, context, tools=functions(False),
                                                        stats=stats, memory=llm.ProviderMemory())]

    assert asyncio.run(stream()) == ["OK"]
    sent, = provider.sent
    assert sent["title"] == "test-run" and provider.timeouts == [33]
    assert sent["body"]["max_output_tokens"] == 512 and sent["body"]["tools"]
    assert stats.usage.input == USAGE["input_tokens"]
