from revit_harness import llm as llm_module
from revit_harness.llm import ToolCall
from revit_harness.session import MAX_HISTORY, Session


def test_the_memory_forgets_a_call_the_trimmed_history_no_longer_has():
    session = Session(session_id="s")
    old, kept = ToolCall("old", "query", "{}"), ToolCall("kept", "query", "{}")
    session.add({"role": "user", "content": "first"})
    session.add(llm_module.assistant_message("", [old]))
    session.provider_memory.remember("o", old, {"sig": "old"})
    for i in range(MAX_HISTORY - 3):
        session.add({"role": "user", "content": f"u{i}"})
    session.add(llm_module.assistant_message("", [kept]))
    session.provider_memory.remember("o", kept, {"sig": "kept"})
    assert len(session.history) == MAX_HISTORY and len(session.provider_memory) == 2     # no trim yet
    session.add({"role": "user", "content": "more"})
    session.add({"role": "user", "content": "more"})            # the first two messages leave the history
    assert ("old", "query", "{}") not in llm_module.call_keys(session.history)
    assert ("kept", "query", "{}") in llm_module.call_keys(session.history)
    assert session.provider_memory.recall("o", old.as_message_part()) is None
    assert session.provider_memory.recall("o", kept.as_message_part()) == {"sig": "kept"}
    assert len(session.provider_memory) == 1
