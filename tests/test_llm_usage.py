"""Token usage of one model call: the provider shapes ``parse_usage`` reads, the usage
option on the request, and the retry without it for an endpoint that refuses it."""
from __future__ import annotations

import httpx

from revit_harness import llm as llm_module
from revit_harness.llm import Usage, parse_usage
from tests.fake_model import USAGE_SHAPES, FakeModel


def use_model(monkeypatch, fake: FakeModel) -> FakeModel:
    real_client = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = fake.transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(llm_module.httpx, "AsyncClient", patched)
    return fake


# -- usage parsing ----------------------------------------------------------------------

def test_parse_usage_reads_partial_anthropic_counts():
    shape = "anthropic_native_partial"
    raw, (input_, output, cache_read, cache_write) = USAGE_SHAPES[shape]
    assert parse_usage(raw) == Usage(input=input_, output=output, cache_read=cache_read, cache_write=cache_write)
