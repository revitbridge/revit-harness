import json

import pytest

from revit_harness import handoffs as h


@pytest.mark.parametrize("reply", [
    "not JSON", "[]", '{"verdict":"ask","note":"?"}', '{"verdict":"pass"}',
    '{"verdict":"pass","note":null}', '{"verdict":"revise","note":1,"fix":"x"}',
    '{"verdict":"revise","note":"reason"}', '{"verdict":"revise","note":"reason","fix":" "}',
    '{"verdict":"revise","note":"reason","fix":{}}',
])
def test_invalid_review(reply):
    with pytest.raises(h.RoleOutputError):
        h.parse_review(reply)


def test_verdict_fields_and_planner_note():
    assert h.parse_review('{"verdict":"pass","note":"","fix":"unused"}') == h.Review("pass", "")
    note, fix = "n" * 3000, "f" * 4000
    review = h.parse_review(json.dumps({"verdict": "revise", "note": note, "fix": fix}))
    assert review == h.Review("revise", note, fix)
    assert h.review_note(review) == {"verdict": "revise", "note": h.clip(note), "fix": h.clip(fix)}


def payload(message):
    prefix, body = message.split("\n", 1)
    assert prefix == f"Spec to review {h.FROM_HOST}:"
    assert len(message) <= h.MESSAGE_KEEP
    return json.loads(body)


def test_message_preserves_reconcile_structure_and_caps_text():
    spec = {"action": {"tool": "example"}}
    report = {"ready": True, "interpretations_required": [{"text": "x" * 3000, "confirmed": True}]}
    assert payload(h.reviewer_message("a" * 4200, spec, report)) == {
        "designer_message": "a" * 4000, "proposed_spec": spec,
        "reconcile": {"ready": True, "interpretations_required": [{"text": h.clip("x" * 3000), "confirmed": True}]},
    }


@pytest.mark.parametrize("text", ["Build a wall.", "\x00" * 4000])
def test_oversize_message_stays_one_json_object(text):
    spec = {"long": '"\\' * h.MESSAGE_KEEP}
    report = {"ready": True, "questions": [{"text": "q" * 3500}] * 100}
    data = payload(h.reviewer_message(text, spec, report))
    assert isinstance(data["proposed_spec"], str)
    assert data["reconcile"]["ready"] is True


def test_original_brief_and_current_message_share_the_text_budget():
    spec = {"action": {"tool": "example"}}
    report = {"ready": True}
    data = payload(h.reviewer_message("answer", spec, report, designer_request="r" * 4100))
    assert data["designer_request"] == "r" * 4000
    assert "designer_request" not in payload(h.reviewer_message("same", spec, report, designer_request="same"))
    data = payload(h.reviewer_message("\x00" * 4000, spec, report, designer_request="\x01" * 4000))
    length = len(data["designer_request"])
    assert 0 < length < 4000 and data["designer_request"] == "\x01" * length
    assert data["designer_message"] == "\x00" * length and data["proposed_spec"] == spec
