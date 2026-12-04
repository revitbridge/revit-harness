import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from revit_harness import llm, models, ports
from revit_harness.catalogue import TOOL_DEFINITIONS
from revit_harness.local import LocalRevit
from tests.test_models_file import MIXED
from tests.test_provider_compat import USAGE, message_item, provider, reply  # noqa: F401 - provider fixture


def test_port_context_is_task_local_and_restored(local):
    class OtherDevice(LocalRevit):
        scope = "other"

    async def check():
        barrier = asyncio.Barrier(2)

        async def worker(device):
            with ports.use(ports.Ports(revit=device)) as bound:
                await barrier.wait()
                assert ports.current() is bound and ports.current().revit.scope == device.scope
                assert await asyncio.to_thread(ports.current) is bound
            assert ports.current() is parent

        with ports.use(ports.Ports(revit=local)) as parent:
            await asyncio.gather(worker(local), worker(OtherDevice()))
            with pytest.raises(ValueError), ports.use(ports.Ports(revit=OtherDevice())):
                raise ValueError("stop")
            assert ports.current() is parent
        with pytest.raises(RuntimeError, match="no ports bound"):
            ports.current()
    asyncio.run(check())


# from tests/test_models_file.py::test_resolve_inherits_and_reads_each_key_on_every_call
def test_file_models_resolves_roles_and_entries(monkeypatch):
    data = yaml.safe_load(MIXED)
    config = models.parse_models(data, Path("models.yml"))
    monkeypatch.setenv("W5A_FAKE_MAIN_KEY", "fake-main-key")
    monkeypatch.setenv("W5A_FAKE_SMALL_KEY", "fake-analyst-key")
    port = ports.FileModels(config)
    for role in models.ALL_ROLES:
        assert asyncio.run(port.resolve(role)) == models.resolve(role, config)
    monkeypatch.setenv("W5A_FAKE_SMALL_KEY", "fake-rotated-key")
    assert asyncio.run(port.resolve_entry("small")) == models.resolve("scout", config)
    with pytest.raises(llm.LLMError) as exc:
        asyncio.run(port.resolve_entry("absent"))
    assert exc.value.status == 400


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
        assert target == replace(await ports.FileModels(config).resolve("scout"), title="test-run")
        assert target == await model_port.resolve("scout")
        assert "fake-responses-key" not in repr(target)
        return [item async for item in model_port.stream(target, context, tools=TOOL_DEFINITIONS,
                                                        stats=stats, memory=llm.ProviderMemory())]

    assert asyncio.run(stream()) == ["OK"]
    sent, = provider.sent
    assert sent["title"] == "test-run" and provider.timeouts == [33]
    assert sent["body"]["max_output_tokens"] == 512 and sent["body"]["tools"]
    assert stats.usage.input == USAGE["input_tokens"]


# from tests/test_trace_usage.py::test_plan_and_step_ids_follow_model_calls_without_splitting_run_totals
def test_memory_call_log_records_counts_and_marks_only_the_matching_turn():
    log = ports.MemoryCallLog()
    usage = {"input": 5, "output": 0, "cache_read": -1, "extra": "fake-ignored-key"}
    args = dict(session_id="s", turn=1, role="planner", model="m", usage=usage, ms=10, mode="roles")
    log.record_call(**args, round=1, run_label="job")
    log.record_call(**args, round=2, plan_id="p", step_id="wall")
    log.record_call(**{**args, "turn": 2}, round=1)
    log.record_call(**{**args, "session_id": "other"}, round=1)
    usage["input"] = 7
    log.mark_auto("s", 1, "batch")
    assert [row["run"] for row in log.rows] == ["auto", "auto", None, None]
    assert [row["run_label"] for row in log.rows] == ["job", "batch", None, None]
    assert log.rows[1] == {"session_id": "s", "turn": 1, "round": 2, "role": "planner", "model": "m",
                           "input": 5, "output": 0, "cache_read": None, "cache_write": None, "ms": 10,
                           "mode": "roles", "plan_id": "p", "step_id": "wall", "run_label": "batch", "run": "auto"}
    assert "fake-ignored-key" not in repr(log.rows)
