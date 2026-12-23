"""Task book 30 L5: fixed checks by kind after a user function's verifier, from instance parameters only."""
from dataclasses import replace
from pathlib import Path

from revit_harness import element_source as source, typed_sources
from revit_harness.read_client import callback
from tests.test_element_source import PRELUDE
from tests.test_helpers import compile_standins

BODY = "return document.Place(x);"
X = dict(name="x", type="double")


def column(*params, category="OST_StructuralColumns", body=BODY):
    return source.Method("place_column", [X, *params], body, category=category)


def test_column_row_leaving_a_top_offset_fails_and_names_the_parameter(tmp_path):
    rows = [dict(x=i, topLevel="L2") for i in (1, 2, 3)]
    checked = callback(source.program(column(dict(name="topLevel", type="string")), rows), elements=True)
    # Without a recognisable field there is nothing to compare with, so every row stands.
    skipped = callback(source.program(column(dict(name="label", type="string")), [dict(x=i, label="C") for i in (1, 2, 3)]),
                       elements=True)
    assert "KindCheck(" not in skipped
    standins = Path(__file__).with_name("kind_standins.cs").read_text(encoding="utf-8")
    compile_standins(tmp_path, PRELUDE + standins.replace("// CHECKED", checked).replace("// SKIPPED", skipped))


def test_which_fields_and_kinds_are_checked():
    top = dict(name="top_offset_mm", type="double", default=0)
    base = dict(name="baseOffset", type="double", default="", unit="m")
    assert source.kind_checks(column(top, base)) == ""  # no top level in the row
    code = source.kind_checks(column(dict(name="top_level_name", type="string"), top, base))
    assert "FAMILY_TOP_LEVEL_OFFSET_PARAM, row.TopOffsetMm)" in code
    assert "FAMILY_BASE_LEVEL_OFFSET_PARAM, (row.BaseOffset ?? 0) * 1000.0)" in code
    wall = source.kind_checks(column(dict(name="topLevelName", type="string"), category="OST_Walls"))
    assert "HasTop(element, BuiltInParameter.WALL_HEIGHT_TYPE)" in wall and "WALL_TOP_OFFSET, 0)" in wall
    door = source.kind_checks(column(dict(name="sillHeight", type="double"), category="OST_Doors"))
    assert door == "KindCheck(element, row.Set, BuiltInParameter.INSTANCE_SILL_HEIGHT_PARAM, row.SillHeight);"
    assert source.kind_checks(column(category="OST_Doors")) == ""  # no sill given
    assert source.kind_checks(column(dict(name="topLevel", type="string"), category="OST_StructuralFraming")) == ""
    assert source.kind_checks(source.Method("create_wall", [X], BODY, builtin=True, category="OST_Walls")) == ""
    found = column(dict(name="topLevel", type="string"), category="",
                   body="return document.Create.NewFamilyInstance(p, symbol, level, StructuralType.Column);")
    assert "FAMILY_TOP_LEVEL_PARAM" in source.kind_checks(found)  # the category is read from the body
    assert "set.ContainsKey(key.ToString())" in source.KIND_CHECK  # a value given in the row's set is its own check
    assert source.TOP_LEVEL == typed_sources.TOP


def test_fixed_checks_are_named_from_the_generated_program():
    level, sill = dict(name="topLevel", type="string"), dict(name="sillHeight", type="double")
    verify = "return true;"
    group = source.Method("place", [X], "return ids;", returns="List<Element>", category="OST_StructuralFraming")
    cases = [(column(category="OST_StructuralFraming"), "", ["created"]), (group, "", ["created"]),
             (column(category="OST_StructuralFraming"), verify, ["created", "verify"]),
             (column(level), "", ["created", "offsets"]), (column(level), verify, ["created", "verify", "offsets"]),
             (column(level, category="OST_Walls"), "", ["created", "offsets"]),
             (column(sill, category="OST_Windows"), "", ["created", "sill"])]
    for method, body, expected in cases:
        assert source.fixed_checks(source.program(replace(method, verify=body), [dict(x=1)])) == expected, expected
