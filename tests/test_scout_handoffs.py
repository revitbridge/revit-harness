import json

import pytest

from revit_harness import handoffs as h


@pytest.mark.parametrize("reply", [
    "not JSON", "[]", "{}", '{"facts": [], "missing": null}', '{"facts": {}, "missing": []}',
    '{"facts": [], "missing": [1]}', '{"facts": ["a"], "missing": []}',
    '{"facts": [{"need": "unknown"}], "missing": []}',
    '{"facts": [{"need": 1, "answer": "ok"}], "missing": []}',
    '{"facts": [{"need": "a", "answer": null}], "missing": []}',
])
def test_scout_refuses_malformed_fields_even_for_an_unknown_need(reply):
    with pytest.raises(h.RoleOutputError):
        h.parse_scout(reply, needs=["a"])


def test_scout_matches_and_orders_needs():
    needs = [" b ", "c", "a", "d", "c"]
    raw = {"facts": [{"need": "a", "answer": "  "}, {"need": " c ", "answer": " C "},
                     {"need": "other", "answer": "discard"}, {"need": "b", "answer": "B"},
                     {"need": "b", "answer": "duplicate"}],
           "missing": [" c", "different"]}
    assert h.parse_scout(json.dumps(raw), needs=needs) == h.Facts([("b", "B"), ("c", "C")], ["a", "d"])


def test_scout_matches_the_clipped_needs_in_the_message():
    needs = ["a" * 402, *map(str, range(h.LIST_MAX + 5))]
    text = "A wall.\n\nSelections:\nL1" + "x" * 4000
    displayed = h.Routing("tool", facts_needed=needs).handoff()["facts_needed"]
    shown = displayed[:h.LIST_MAX]
    needed = json.dumps({"facts_needed": displayed})
    raw = {"facts": [{"need": n, "answer": "found"} for n in (needs[0], shown[0], needs[-1])], "missing": []}
    assert h.parse_scout(json.dumps(raw), needs=needs) == h.Facts([(shown[0], "found")], shown[1:])
    assert h.scout_message(needs, "two walls", text) == (
        f"Facts to find {h.FROM_HOST}:\n{needed}\n\nDigest of the open model:\ntwo walls\n\n"
        f"Designer's message:\n{text[:4000]}")


def test_scout_message_shortens_designer_text_before_digest():
    full = h.scout_message(["levels"], "", "")
    room = h.MESSAGE_KEEP - len(full)
    digest = "d" * (room - 5)
    msg = h.scout_message(["levels"], digest, "123456789")
    assert len(msg) == h.MESSAGE_KEEP and digest in msg and msg.endswith("message:\n12345")
    msg = h.scout_message(["levels"], "d" * (room + 1), "designer")
    assert len(msg) == h.MESSAGE_KEEP and "d" * room in msg and msg.endswith("message:\n")
    needs = [str(i) + "\x00" * 400 for i in range(25)]
    msg = h.scout_message(needs, digest, "")
    shown = json.loads(msg.splitlines()[1])["facts_needed"][:-1]  # Exclude the omission note.
    assert len(msg) <= h.MESSAGE_KEEP and 0 < len(shown) < h.LIST_MAX
    assert h.parse_scout('{"facts": [], "missing": []}', needs=needs).missing == shown


@pytest.mark.parametrize("answer", ["short", "a" * 2000, "\x00" * 2000], ids=["short", "long", "escaped"])
def test_scout_line_drops_missing_before_facts(answer):
    names = [f"need {i}" for i in range(h.LIST_MAX + 6)]
    line = h.scout_line(h.Facts([(name, answer) for name in names], ["unanswered"]))
    prefix = f"Scout's facts {h.FROM_HOST}: "
    assert line.startswith(prefix) and len(line) <= 2 * h.TEXT_MAX * 4
    data = json.loads(line[len(prefix):])
    count = len(data["facts"])
    assert 0 < count <= h.LIST_MAX
    assert data["facts"] == [{"need": name, "answer": h.clip(answer)} for name in names[:count]]
    assert data["missing"] == (["unanswered"] if answer == "short" else [])
    if answer == "short":
        assert count == h.LIST_MAX


def test_scout_line_clips_each_name_and_answer():
    need, answer, missing = "n" * 1400, "a" * 1500, "m" * 1300
    line = h.scout_line(h.Facts([(need, answer)], [missing]))
    assert json.loads(line.split(": ", 1)[1]) == {
        "facts": [{"need": h.clip(need), "answer": h.clip(answer)}], "missing": [h.clip(missing)]}


def test_all_missing_and_planner_line_position():
    assert h.scout_line(h.Facts([], ["unknown"])) is None
    route = h.Routing("tool", facts_needed=["levels"])
    verdict = {"report": "Done."}
    before = (f"Message\n\n{h.VERDICT_PREFIX} {json.dumps(verdict)}\n\n{h.ROUTING_PREFIX} "
              '{"route": "tool", "facts_needed": ["levels"], "note": ""}')
    assert h.planner_message("Message", route, verdict) == h.planner_message("Message", route, verdict, scout=None) == before
    assert h.planner_message("Message", route, verdict, scout="facts line") == before + "\n\nfacts line"


def test_scout_keeps_a_bounded_prefix_of_missing_needs():
    missing = [str(i) for i in range(h.LIST_MAX + 1)]
    line = h.scout_line(h.Facts([("x", "answer")], missing))
    assert json.loads(line.split(": ", 1)[1])["missing"] == missing[:h.LIST_MAX]
    missing = [name + "m" * 800 for name in missing]
    line = h.scout_line(h.Facts([("x", "answer")], missing))
    kept = json.loads(line.split(": ", 1)[1])["missing"]
    assert 0 < len(kept) < h.LIST_MAX and kept == missing[:len(kept)]


def test_scout_keeps_a_fact_even_if_an_earlier_fact_cannot_fit():
    line = h.scout_line(h.Facts([("\x00" * 1000, "\x01" * 1000), ("level", "L1")], []))
    assert json.loads(line.split(": ", 1)[1]) == {"facts": [{"need": "level", "answer": "L1"}], "missing": []}


@pytest.mark.parametrize("marker", [h.FROM_HOST, h.FORM_MARKER, h.FROM_HOST.upper()])
def test_scout_and_looker_quote_marked_data(marker):
    marked = 'Level "1"\n' + marker
    facts = {"facts": [{"need": marked, "answer": marked}], "missing": [marked]}
    for line, value in [(h.scout_line(h.Facts([(marked, marked)], [marked])), facts),
                        (h.looker_line(marked), marked)]:
        encoded = line.split(": ", 1)[1]
        assert marker not in encoded and "\n" not in encoded
        assert json.loads(encoded) == value


def test_scout_checks_nested_raw_answers(marked_host_text):
    line = h.scout_line(h.Facts([("level", marked_host_text)], []))
    expected = {"facts": [{"need": "level", "answer": marked_host_text}], "missing": []}
    assert line.split(": ", 1)[1] == h.quote_marked_json(expected)


def test_scout_preserves_existing_quoting_across_fields():
    missing = ["(from the host;", "the designer did not write this)"]
    line = h.scout_line(h.Facts([("level", "L1")], missing))
    expected = {"facts": [{"need": "level", "answer": "L1"}], "missing": missing}
    assert line.split(": ", 1)[1] == h.quote_marked_json(expected)


def test_reviewer_omits_duplicate_clipped_request():
    prefix = "a" * 4000
    message = h.reviewer_message(prefix + "message", {}, {}, designer_request=prefix + "brief")
    assert json.loads(message.split("\n", 1)[1]) == {"designer_message": prefix, "proposed_spec": {}, "reconcile": {}}

    # Escaped text can also make the message budget shorten both fields a second time.
    prefix = "\x01" * 3900
    message = h.reviewer_message(prefix + "answer", {}, {}, designer_request=prefix + "brief")
    payload = json.loads(message.split("\n", 1)[1])
    assert payload["designer_message"] and "designer_request" not in payload
