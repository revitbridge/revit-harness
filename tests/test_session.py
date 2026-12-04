import time

from revit_harness import llm as llm_module
from revit_harness import session as session_module
from revit_harness.llm import ToolCall
from revit_harness.session import MAX_HISTORY, MAX_SESSION_PICKS, Session, trim_at_user_turn


# from tests/test_host_loop.py::test_history_window_starts_at_a_user_turn
def test_history_window_starts_at_a_user_turn():
    session = Session(session_id="s")
    session.add({"role": "user", "content": "one"})
    session.add({"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]})
    session.add({"role": "tool", "tool_call_id": "c1", "content": "{}"})
    session.add({"role": "assistant", "content": "answer"})
    session.add({"role": "user", "content": "two"})
    session.add({"role": "assistant", "content": "reply"})
    assert [m["role"] for m in session.window(3)] == ["user", "assistant"]        # not "tool, assistant, user, ..."
    assert [m["content"] for m in session.window(2)] == ["two", "reply"]
    assert session.window(100) == session.history
    assert trim_at_user_turn([{"role": "tool"}, {"role": "assistant"}]) == []


# from tests/test_limits.py::test_the_session_store_has_a_cap_and_drops_the_idlest_first
def test_the_session_store_has_a_cap_and_drops_the_idlest_first(monkeypatch):
    monkeypatch.setattr(session_module, "MAX_SESSIONS", 3)
    store = session_module.SessionStore()

    ids = [store.get_or_create().session_id for _ in range(3)]
    now = time.time()
    for age, session_id in zip((30, 20, 10), ids):                # created in this order
        store._sessions[session_id].last_active = now - age
    assert store.get_or_create(ids[0]).session_id == ids[0]     # the first one is used again
    newest = store.get_or_create().session_id

    assert store.get(ids[1]) is None                            # the idlest one went
    assert all(store.get(i) is not None for i in (ids[0], ids[2], newest))
    assert len(store._sessions) == 3


# from tests/test_mentions.py::test_a_session_keeps_a_bounded_number_of_picks
def test_a_session_keeps_a_bounded_number_of_picks():
    session = Session(session_id="s")
    session.remember_picks("local", [{"kind": "level", "id": i, "name": f"L{i}"} for i in range(1, MAX_SESSION_PICKS + 6)])
    picks = session.picks_for("local")
    assert len(picks) == MAX_SESSION_PICKS and "mention:level#1" not in picks
    assert list(picks)[-1] == f"mention:level#{MAX_SESSION_PICKS + 5}"


# from tests/test_provider_compat.py::test_the_memory_forgets_a_call_the_trimmed_history_no_longer_has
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


# from tests/test_provider_compat.py::test_a_turn_longer_than_the_history_keeps_the_data_it_still_sends
def test_a_turn_longer_than_the_history_keeps_the_data_it_still_sends():
    """One turn of more than MAX_HISTORY messages (8 rounds of 7 parallel calls): the trim keeps no
    user message and the history is empty, but the request in flight still sends the turn's calls -
    their data is not forgotten then."""
    session = Session(session_id="s")
    session.add({"role": "user", "content": "go"})
    first = None
    for r in range(8):
        calls = [ToolCall(f"c{r}_{i}", "query", "{}") for i in range(7)]
        first = first or calls[0]
        session.add(llm_module.assistant_message("", calls))
        for call in calls:
            session.provider_memory.remember("o", call, {"sig": call.id})
            session.add({"role": "tool", "tool_call_id": call.id, "content": "{}"})
    assert 1 + 8 * 8 > MAX_HISTORY                                   # the history was trimmed on the way
    assert len(session.provider_memory) == 56
    assert session.provider_memory.recall("o", first.as_message_part()) == {"sig": "c0_0"}
    # The next turn's trim (a user message left) forgets what the history no longer has.
    for i in range(MAX_HISTORY):
        session.add({"role": "user", "content": f"u{i}"})
    assert len(session.provider_memory) == 0
