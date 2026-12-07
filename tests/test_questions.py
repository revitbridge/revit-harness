import pytest

from revit_harness.questions import DesignerForm


FORM = {"questions": [{"id": "level", "text": "Base level?", "allow_other": True,
                       "options": [{"value": 1, "label": "L1"}, {"value": 2, "label": "L2"}]}]}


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
