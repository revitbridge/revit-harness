import json

import pytest

from revit_harness import handoffs as h
from revit_harness.profiles import load_harness
from revit_harness.config_file import ConfigError
from tests.test_harness_profiles import write_harness


def test_looker_messages_and_caps():
    designer = "Draw here.\n\nDesigner's selections:\nL1" + "x" * 4000
    assert h.looker_text(designer) == f"Pictures to describe {h.FROM_HOST}.\n\n" + designer[:4000]
    assert h.looker_line(" \t\n") is None and h.looker_line("") is None
    description = 'Line "A"\n' + "\u5899" * 3000
    line = h.looker_line(description)
    assert line == f"Looker's description of the pictures {h.FROM_HOST}: " + json.dumps(
        description[:2 * h.TEXT_MAX], ensure_ascii=False)
    route = h.Routing("query")
    before = f"Where?\n\n{h.ROUTING_PREFIX} " + json.dumps(route.handoff()) + "\n\nscout facts"
    assert h.planner_message("Where?", route, scout="scout facts", looker=None) == before
    assert h.planner_message("Where?", route, scout="scout facts", looker=line) == before + "\n\n" + line


def test_looker_has_no_escalation_entry(tmp_path):
    path = write_harness(tmp_path, {"visual": {"base": "roles", "escalate": {"looker": "private-entry"}}})
    with pytest.raises(ConfigError, match="profiles.visual.escalate: 'looker' is not a field") as exc:
        load_harness(path)
    assert "private-entry" not in str(exc.value)


def test_looker_checks_the_raw_description(marked_host_text):
    line = h.looker_line(marked_host_text)
    assert line.split(": ", 1)[1] == h.quote_marked_json(marked_host_text)
