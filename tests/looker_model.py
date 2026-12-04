"""Script the looker through the same transport that records the other roles' requests."""
import pytest

from tests.fake_model import ROLE_OPENINGS
from tests.scout_model import model, reviewer_model, scout_model


@pytest.fixture
def looker_model(scout_model, monkeypatch):
    monkeypatch.setitem(ROLE_OPENINGS, "You are the looker", "looker")
    return scout_model
