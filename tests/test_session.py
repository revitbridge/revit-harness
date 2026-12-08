import time

import pytest

from revit_harness import llm as llm_module
from revit_harness import session as session_module
from revit_harness.llm import ToolCall
from revit_harness.session import MAX_HISTORY, Session, trim_at_user_turn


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


@pytest.mark.parametrize("pending", ["ready_card", "pending_form"])
def test_evict_idle_before_pending_then_fall_back_to_lru(monkeypatch, pending):
    monkeypatch.setattr(session_module, "MAX_SESSIONS", 2)
    store = session_module.SessionStore()
    older, idle = store.get_or_create(), store.get_or_create()
    setattr(older, pending, ("local", {}) if pending == "ready_card" else {"ask_id": "q"})
    older.last_active -= 10
    newer = store.get_or_create()
    assert store.get(idle.session_id) is None and older.session_id in store._sessions
    newer.pending_form = {"ask_id": "q2"}
    store.get_or_create()
    assert store.get(older.session_id) is None and store.get(newer.session_id) is newer


def test_active_engine_session_survives_ttl_and_pressure(monkeypatch):
    monkeypatch.setattr(session_module, "MAX_SESSIONS", 2)
    store = session_module.SessionStore()
    active, idle = store.get_or_create(), store.get_or_create()
    with active.bridge_turn:
        active.last_active = 0
        assert store.get(active.session_id) is active
        active.last_active = 0
        store.get_or_create()
        assert store.get(active.session_id) is active and store.get(idle.session_id) is None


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
