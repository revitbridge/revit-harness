from types import SimpleNamespace

import pytest
from revit_bridge.spec.models import TaskSpec

from revit_harness.mention_check import UNKNOWN_MENTION, mention_errors


L2 = {"kind": "level", "id": 2, "name": "L2", "label": "L2", "detail": "3500 mm", "elevation_mm": 3500.0}
GENERIC = {"kind": "type", "id": 401, "name": "Generic - 200mm", "label": "Basic Wall: Generic - 200mm",
           "detail": "Walls", "category": "OST_Walls", "family": "Basic Wall"}


PACK = SimpleNamespace(parameters=[
    {"name": "level_name", "type": "string", "source": "tool:levels", "choices_from": "levels"},
    {"name": "wall_type", "type": "string", "source": "tool:family_types"},
    {"name": "walls", "type": "string", "source": "tool:family_types", "choices_from": "family_types:OST_Walls"},
    {"name": "floor_type", "type": "string", "source": "tool:floor_types", "choices_from": "floor_types"},
    {"name": "host", "type": "int", "source": "tool:elements", "choices_from": "elements:OST_Walls"},
    {"name": "limit", "type": "integer", "source": "designer"},
    {"name": "reference_id", "type": "integer", "source": "designer"},
    {"name": "element_ids", "type": "string", "source": "designer"},
    {"name": "label", "type": "string", "source": "designer"},
    {"name": "height", "type": "double", "source": "default", "default": 3000},
])
LINK = {"kind": "link", "id": 501, "name": "Structure.rvt : 1", "label": "Structure.rvt"}
UNLABELLED = {"kind": "link", "id": 503, "name": "Arch.rvt : 1", "label": ""}
COLUMN = {"kind": "type", "id": 451, "name": "300 x 450mm", "label": "Concrete: 300 x 450mm",
          "detail": "Structural Columns", "category": "OST_StructuralColumns", "family": "Concrete"}
NO_CATEGORY = {"kind": "type", "id": 460, "name": "Thin", "label": "Thin", "detail": "Walls"}
PICKS = {"mention:element#901": {"kind": "element", "id": 901, "category": "OST_Walls", "name": "Wall"},
         "mention:element#902": {"kind": "element", "id": 902, "category": "OST_Doors"},
         "mention:level#2": L2, "mention:type#401": GENERIC, "mention:link#501": LINK,
         "mention:link#503": UNLABELLED, "mention:type#451": COLUMN, "mention:type#460": NO_CATEGORY}


def test_user_pack_without_choices_keeps_element_id_picks():
    user_pack = SimpleNamespace(name="inspect_reference", read_only=False, parameters=[
        {"name": "reference_id", "type": "integer", "source": "designer"},
        {"name": "element_ids", "type": "string", "source": "designer"},
    ])
    for name, ids in [("reference_id", "901"), ("element_ids", "901,902")]:
        spec = bound(name, ids, "designer", "mention:element#" + ids)
        assert not mention_errors(spec, user_pack, PICKS)


def bound(name: str, value, source: str, evidence: str) -> TaskSpec:
    return TaskSpec.model_validate({"task": "t", "action": {"kind": "run_tool", "tool": "x"}, "parameters": [
        {"name": name, "value": value, "source": source, "evidence": evidence}]})


@pytest.mark.parametrize("name, value, source, evidence, ok", [
    ("level_name", "L2", "tool", "mention:level#2", True),         # choices_from: tool
    ("level_name", "L2", "answer", "mention:level#2", False),
    ("level_name", "L2", "designer", "mention:level#2", False),
    ("wall_type", "Generic - 200mm", "tool", "mention:type#401", True),   # a tool:* source: tool
    ("wall_type", "Basic Wall: Generic - 200mm", "tool", "mention:type#401", False),  # the name, not the label
    ("label", "L2", "designer", "mention:level#2", True),          # a designer parameter: designer
    ("label", "L2", "answer", "mention:level#2", False),
    ("label", "L2", "preference", "mention:level#2", False),
    ("height", "L2", "default", "mention:level#2", False),         # any other parameter: designer
    ("height", "L2", "designer", "mention:level#2", True),
    ("not_in_pack", "L2", "designer", "mention:level#2", True),
    ("not_in_pack", "L2", "tool", "mention:level#2", False),
    # a link binds its name as the package's block shows it: the label, else the name
    ("label", "Structure.rvt", "designer", "mention:link#501", True),
    ("label", "Structure.rvt : 1", "designer", "mention:link#501", False),
    ("label", 501, "designer", "mention:link#501", False),
    ("label", "501", "designer", "mention:link#501", False),
    ("label", True, "designer", "mention:link#501", False),
    ("label", "Arch.rvt : 1", "designer", "mention:link#503", True),
    # the kind fits the parameter as the pack declares it
    ("level_name", "Generic - 200mm", "tool", "mention:type#401", False),     # levels: a level
    ("level_name", "Structure.rvt", "tool", "mention:link#501", False),
    ("wall_type", "L2", "tool", "mention:level#2", False),                    # tool:family_types: a type
    ("wall_type", "Structure.rvt", "tool", "mention:link#501", False),
    ("floor_type", "L2", "tool", "mention:level#2", False),                   # floor_types: a type
    ("floor_type", "Generic - 200mm", "tool", "mention:type#401", True),      # (no category to compare)
    ("walls", "Generic - 200mm", "tool", "mention:type#401", True),           # family_types:OST_Walls
    ("walls", "300 x 450mm", "tool", "mention:type#451", False),              # a column type
    ("walls", "Thin", "tool", "mention:type#460", True),                      # no category known: not refused
    ("host", "L2", "tool", "mention:level#2", False),
    ("host", "Structure.rvt", "tool", "mention:link#501", False),
    ("host", "901", "tool", "mention:element#901", True),
    ("host", "902", "tool", "mention:element#902", False),  # wrong category
    ("host", "Wall", "tool", "mention:element#901", False),
    ("host", "901", "designer", "mention:element#901", False),
    ("height", "901", "designer", "mention:element#901", False),
    ("limit", "901", "designer", "mention:element#901", False),
    ("not_in_pack", "901", "designer", "mention:element#901", False),
    ("reference_id", "901", "designer", "mention:element#901", True),
    ("reference_id", "901,902", "designer", "mention:element#901,902", False),
    ("element_ids", "902, 901", "designer", "mention:element#901,902", True),
    ("element_ids", "901,903", "designer", "mention:element#901,903", False),
    ("element_ids", "901,902", "designer", "mention:element#901", False),
    ("element_ids", "901", "designer", "mention:element#901,902", False),
    ("element_ids", "901,902", "designer", "mention:element#901, 902", False),
    # evidence that looks like a pick must be one exactly
    ("label", "L2", "designer", "mention: level#2", False),
    ("label", "L2", "designer", "mention:level#2 ", False),
    ("label", "L2", "designer", " mention:level#2", False),
    ("label", "L2", "designer", "Mention:level#2", False),
    ("label", "L2", "designer", "mention:Level#2", False),
    ("label", "L2", "designer", "mention:level#02", False),
    ("label", "L2", "designer", "mention:level#0", False),
    ("label", "L2", "designer", "mention:view#2", False),
    ("label", "L2", "designer", "mention:level", False),
    ("label", "L2", "designer", "MENTIONED by the designer", False),
    ("label", "L2", "designer", "q_label", True),                  # not a pick: not looked at
    ("label", "L2", "designer", "the designer mentioned L2", True),
])
def test_the_rule(name, value, source, evidence, ok):
    errors = mention_errors(bound(name, value, source, evidence), PACK, PICKS)
    assert (errors == []) is ok, errors
    assert all(e.code == UNKNOWN_MENTION and e.param == name for e in errors)


def test_the_rule_says_what_is_wrong():
    def why(*args):
        return mention_errors(bound(*args), PACK, PICKS)[0].message
    assert "not mention:<kind>#<id> exactly" in why("label", "L2", "designer", "Mention:level#2")
    assert "not a pick the designer made" in why("label", "L2", "designer", "mention:level#7")
    assert "takes a level" in why("level_name", "Generic - 200mm", "tool", "mention:type#401")
    assert "takes a type of OST_Walls" in why("walls", "300 x 450mm", "tool", "mention:type#451")
    assert "'Structure.rvt'" in why("label", 501, "designer", "mention:link#501")
    assert "has source tool" in why("level_name", "L2", "answer", "mention:level#2")


def test_the_rule_without_a_pack_or_picks():
    spec = bound("level_name", "L2", "designer", "mention:level#2")
    assert mention_errors(spec, None, PICKS) == []
    assert [e.code for e in mention_errors(spec, None, {})] == [UNKNOWN_MENTION]


@pytest.mark.parametrize("param", ["element_ids", "reference_id"])
def test_a_numeric_level_name_is_not_evidence_for_ids(param):
    picks = {"mention:level#2": dict(L2, name="901")}
    errors = mention_errors(bound(param, "901", "designer", "mention:level#2"), PACK, picks)
    assert [e.code for e in errors] == [UNKNOWN_MENTION]
