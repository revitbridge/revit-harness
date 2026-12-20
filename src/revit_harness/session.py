"""In-memory session history, proposal state, and bounded session storage."""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from revit_harness.entry import Entry
from revit_harness.errors import ApiError
from revit_harness.llm import ProviderMemory, call_keys

if TYPE_CHECKING:
    from revit_harness.views import ViewRow

TTL_SECONDS = 2 * 60 * 60
MAX_MESSAGE_CHARS = 8000
MAX_HISTORY = 60
MAX_SESSIONS = 300


@dataclass(frozen=True, slots=True)
class RememberedSelection:
    tool: str
    count: int
    digest: bytes


@dataclass
class Session:
    session_id: str
    created_at: float = field(default_factory=time.time)
    last_active: float = field(default_factory=time.time)
    history: list[dict] = field(default_factory=list)
    spec: dict | None = None
    ready_card: tuple[str, dict] | None = None  # Released, confirmable card and its device.
    model_card: bool = False
    assistant_selection: RememberedSelection | None = None
    queried_views: dict[int, ViewRow] = field(default_factory=dict, repr=False)
    views_scope: str | None = None
    views_document_id: str | None = None
    no_view_id_scope: str | None = None
    lean_last_execution: str | None = None
    # The last few executions of this session with their results, for the planner's next turns.
    executions: list = field(default_factory=list)
    turns: int = 0
    document_change_cursor: int = 0
    pending_form: dict | None = None
    confirmed_spec: dict | None = None
    request_text: str = ""
    bridge_turn: threading.Lock = field(default_factory=threading.Lock, repr=False)
    service_turn: bool = False  # Includes the prompt and the gaps between engine calls.
    direct_reads: int = 0
    entry: Entry = Entry.neutral()
    direct_run_limit: int | None = None  # Bound from TurnOptions while the turn holds the lock.
    language: str | None = None
    chinese: bool = False
    request_answers: list[dict] = field(default_factory=list)
    # What a provider returned with a tool call that goes back with it in the next requests
    # (Gemini's thought signature, the responses api's reasoning items): by call, for the
    # endpoint and model that returned it, in memory only (revit_harness.llm.ProviderMemory). Bounded
    # like the history: at most MEMORY_CALLS calls, no value over MEMORY_VALUE_MAX bytes, and
    # a call the trimmed history no longer has is forgotten with it (add).
    provider_memory: ProviderMemory = field(default_factory=ProviderMemory, repr=False)
    # Original spelling for review only, before escaping pack braces. Keep it out of the wire card.
    author_template: str | None = field(default=None, repr=False)

    def next_turn(self) -> int:
        self.turns += 1
        return self.turns

    def touch(self) -> None:
        self.last_active = time.time()

    def active(self) -> bool:
        return self.service_turn or self.bridge_turn.locked()

    def needs_card_review(self) -> bool:
        if self.ready_card and self.ready_card[1].get("kind") == "batch":
            return any(entry["derived"] for entry in self.ready_card[1]["entries"])
        if self.ready_card:
            spec = self.ready_card[1]
            if "selection" in spec or any(p.get("source") == "agent" for p in spec.get("parameters", [])):
                return True
        return self.model_card

    def is_expired(self) -> bool:
        return not self.active() and (time.time() - self.last_active) > TTL_SECONDS

    def add(self, message: dict) -> None:
        self.history.append(message)
        if len(self.history) > MAX_HISTORY:
            self.history = trim_at_user_turn(self.history[-MAX_HISTORY:])
            # The provider's data of a call the history no longer has is never sent again - unless
            # the trim left no user message at all (one turn longer than the history): the history
            # is empty then, while the request in flight still sends that turn's calls.
            if self.history:
                self.provider_memory.retain(call_keys(self.history))
        self.touch()

    def add_message(self, role: str, content: str) -> None:
        self.add({"role": role, "content": content})

    def window(self, limit: int) -> list[dict]:
        """The last ``limit`` messages, cut at a user turn so no tool result is
        sent without the assistant call it answers."""
        return trim_at_user_turn(self.history[-limit:]) if limit > 0 else []


def trim_at_user_turn(messages: list[dict]) -> list[dict]:
    """Drop leading messages until the first ``user`` turn (an empty list if none)."""
    for i, message in enumerate(messages):
        if message.get("role") == "user":
            return messages[i:]
    return []


class SessionStore:
    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def get_or_create(self, session_id: str | None = None) -> Session:
        with self._lock:
            self._cleanup()
            if session_id and session_id in self._sessions:
                session = self._sessions[session_id]
                session.touch()
                return session
            # Unknown or missing id: always mint a server-side id (no fixation).
            while len(self._sessions) >= MAX_SESSIONS:
                idle = (s for s in self._sessions.values() if not s.active())
                idlest = min(idle, key=lambda s: (bool(s.ready_card or s.pending_form), s.last_active), default=None)
                if idlest is None:
                    raise ApiError(503, "sessions_full", "All session slots have active turns.")
                del self._sessions[idlest.session_id]
            session = Session(session_id=uuid.uuid4().hex)
            self._sessions[session.session_id] = session
            return session

    def get(self, session_id: str, *, touch=True) -> Session | None:
        with self._lock:
            session = self._sessions.get(session_id)
            if session and not session.is_expired():
                if touch:
                    session.touch()
                return session
            return None

    def _cleanup(self) -> None:
        for key in [k for k, v in self._sessions.items() if v.is_expired()]:
            del self._sessions[key]
