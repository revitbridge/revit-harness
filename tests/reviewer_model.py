"""Opt-in role detection for tests that script the reviewer."""
import httpx
import pytest

from tests.fake_model import ROLE_OPENINGS, RoleScriptedModel


@pytest.fixture
def model(monkeypatch):
    fake = RoleScriptedModel()
    real_client = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = fake.transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched)
    return fake


@pytest.fixture
def reviewer_model(model, monkeypatch):
    monkeypatch.setitem(ROLE_OPENINGS, "You are the reviewer", "reviewer")
    return model
