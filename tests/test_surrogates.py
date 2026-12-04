import json

import pytest

from revit_harness import handoffs as h
from revit_harness.llm import MEMORY_VALUE_MAX, ProviderMemory, ToolCall, clean_surrogates


BAD = "Level \ud800"


FIXED = "Level \ufffd"


def test_clean_surrogates_preserves_unicode_and_identity():
    for text in ["", "A literal \\ud800", "A plan \U0001f4d0", json.loads(r'"\ud83d\udcd0"')]:
        assert clean_surrogates(text) is text
    assert clean_surrogates("\ud800x\udfff\U00010000") == "\ufffdx\ufffd\U00010000"


def test_unencodable_memory_is_unusable_even_with_a_larger_size_limit():
    memory = ProviderMemory(value_max=MEMORY_VALUE_MAX * 2)
    call = ToolCall("id", "query", "{}")
    memory.remember("provider", call, [{"nested": {BAD: "value"}}])
    assert memory.recall("provider", call.as_message_part()) is None
    memory.remember("provider", call, {"signature": "later"})
    assert memory.recall("provider", call.as_message_part()) is None


@pytest.mark.parametrize("inner_escape", [True, False])
def test_role_handoffs_replace_surrogates(inner_escape):
    def reply(value):
        # The transport cleans decoded deltas. Inner JSON escapes are decoded by the role parser.
        return clean_surrogates(json.dumps(value, ensure_ascii=inner_escape))

    routing = h.parse_routing(reply({"route": "query", "note": BAD}), [])
    assert FIXED in h.planner_message("Hello", routing)
    assert h.parse_verdict(reply({"verdict": "done", "report": BAD})).reply() == FIXED
    review = h.parse_review(reply({"verdict": "revise", "note": BAD, "fix": BAD}))
    assert h.review_note(review) == {"verdict": "revise", "note": FIXED, "fix": FIXED}
    facts = h.parse_scout(reply({"facts": [{"need": "level", "answer": BAD}], "missing": []}), needs=["level"])
    assert FIXED in h.scout_line(facts)
    assert FIXED in h.looker_line(clean_surrogates(BAD))
