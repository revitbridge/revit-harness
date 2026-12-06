import re

import pytest
from revit_bridge import host_instructions

from revit_harness import entry as entries
from revit_harness.catalogue import PROPOSE_SPEC, tool_definitions
from revit_harness.entry import Entry
from revit_harness.turn import build_role_prompt, build_system_prompt


@pytest.mark.parametrize("role,number", [(None, 7), ("planner", 6)])
def test_substitution_preserves_every_byte_outside_the_step(role, number):
    original = host_instructions(role=role, code=False, mentions=role is None)
    before, after = original.split(f'{number}. Ask the designer to click "确认并执行"')
    _, after = after.split("You have no confirm_spec or run_tool; you only propose the spec.")
    custom = Entry("studio", "Wait for the designer to approve the proposal by voice.")
    actual = custom.instructions(role, mentions=role is None)
    assert actual.encode() == f"{before}{number}. {custom.confirm_step}{after}".encode()


@pytest.mark.parametrize("broken", ["7. The new step without a label.", "Footer: {label}.",
                                    "7. {label} here.\n8. Also {label} here."])
def test_changed_confirmation_step_fails_loudly(monkeypatch, broken):
    calls = []
    def changed(**options):
        calls.append(options)
        return broken.format(label=options["confirm_button_label"])
    monkeypatch.setattr(entries, "host_instructions", changed)
    with pytest.raises(RuntimeError, match="confirmation instruction"):
        build_system_prompt()
    assert len(calls) == 1


def test_number_and_indentation_come_from_bridge(monkeypatch):
    def renumbered(**options):
        return f"  12. Use {options['confirm_button_label']}.\n      More directions.\n  13. Report.\n"
    monkeypatch.setattr(entries, "host_instructions", renumbered)
    custom = Entry("studio", "Wait for approval.")
    assert custom.instructions() == "  12. Wait for approval.\n  13. Report.\n"


def test_missing_web_step_fails_loudly(monkeypatch):
    monkeypatch.setattr(entries, "host_instructions", lambda **options: "8. Report.\n")
    with pytest.raises(RuntimeError, match="confirmation instruction"):
        build_system_prompt(entry=Entry.web())


@pytest.mark.parametrize("entry", [Entry.terminal(), Entry.mcp(), Entry.neutral()])
def test_confirmation_and_tool_location_are_entry_specific(entry):
    prompts = [build_system_prompt(entry=entry)] + [
        build_role_prompt(role, entry=entry) for role in ("planner", "analyst", "supervisor")]
    for prompt in prompts:
        assert not re.search(r"确认并执行|Only that click|卡片在我上一条|/capabilities/authoring", prompt)
    assert all(entry.confirm_step in text for text in prompts[:3])
    description, = [t["function"]["description"] for t in tool_definitions(entry)
                    if t["function"]["name"] == PROPOSE_SPEC]
    assert entry.confirm_step in description and "click a write card" not in description
    assert build_system_prompt() == build_system_prompt(entry=Entry.neutral())


@pytest.mark.parametrize("role", [None, "analyst", "planner", "supervisor"])
def test_web_uses_the_bridge_button_label(role):
    assert Entry.web("Approve").instructions(role) == host_instructions(
        role=role, code=False, confirm_button_label="Approve")
