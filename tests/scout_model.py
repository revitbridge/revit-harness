"""Enable script detection for the optional scout alongside the reviewer."""
import pytest

from tests.fake_model import ROLE_OPENINGS
from tests.reviewer_model import model, reviewer_model


@pytest.fixture
def scout_model(reviewer_model, monkeypatch):
    monkeypatch.setitem(ROLE_OPENINGS, "You are the scout", "scout")
    return reviewer_model
