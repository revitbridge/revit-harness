import json

import pytest

from revit_harness.questions import DesignerForm
from revit_harness.catalogue import TOOL_DEFINITIONS


FORM = {"questions": [{"id": "level", "text": "Base level?", "allow_other": True,
                       "options": [{"value": 1, "label": "L1"}, {"value": 2, "label": "L2"}]}]}


def test_provider_form_schema_is_inline():
    schema, = [d["function"]["parameters"] for d in TOOL_DEFINITIONS if d["function"]["name"] == "ask_designer"]
    for key in ("$defs", "$ref", "anyOf", "title", "additionalProperties"):
        assert f'"{key}"' not in json.dumps(schema)
    question = schema["properties"]["questions"]["items"]
    assert set(question["required"]) == {"id", "text", "options"}
    def check_types(node):
        assert isinstance(node["type"], str)
        for child in node.get("properties", {}).values():
            check_types(child)
        if "items" in node:
            check_types(node["items"])

    check_types(schema)
    assert question["properties"]["options"]["items"]["properties"]["value"]["type"] == "string"


@pytest.mark.parametrize("count,options", [(0, 2), (5, 2), (1, 1), (1, 7)])
def test_form_size_limits(count, options):
    with pytest.raises(ValueError):
        DesignerForm(questions=[{"id": str(i), "text": "q", "options": [
            {"value": j, "label": str(j)} for j in range(options)]} for i in range(count)])


@pytest.mark.parametrize("sign", [-1, 1])
def test_integer_option_must_round_trip_in_a_browser(sign):
    option = {"value": sign * (2**53 - 1), "label": "Boundary"}
    question = {**FORM["questions"][0], "options": [option, {"value": 0, "label": "Zero"}]}
    assert DesignerForm(questions=[question]).questions[0].options[0].value == option["value"]
    for unsafe in (2**53, 2**53 + 1, float(2**53)):
        option["value"] = sign * unsafe
        with pytest.raises(ValueError, match="safe integer"):
            DesignerForm(questions=[question])
