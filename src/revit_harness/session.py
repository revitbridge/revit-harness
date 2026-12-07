"""In-memory session history, proposal and selection state, and bounded session storage."""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field

from revit_bridge.spec.gate import GateError

from revit_harness.captures import CaptureContext
from revit_harness.entry import Entry
from revit_harness.handoffs import RoleTask, Routing
from revit_harness.llm import ProviderMemory, call_keys
from revit_harness.mention_check import mention_evidence
from revit_harness.plans import Plan, WorkflowRun
from revit_harness.profiles import HarnessProfile
from revit_harness.selection import SelectionReference

TTL_SECONDS = 2 * 60 * 60
MAX_MESSAGE_CHARS = 8000
MAX_HISTORY = 60
# Live sessions held at once. A session keeps at most MAX_HISTORY messages (tool results
# capped at 8-16 KB, execution reports at 16 KB), so this bounds the memory sessions
# take even when a page is reloaded in a loop; a demo host has a handful at a time.
MAX_SESSIONS = 300
# Verified picks a session keeps (at most 20 come with one message).
MAX_SESSION_PICKS = 200


@dataclass
class Session:
    session_id: str
    created_at: float = field(default_factory=time.time)
    last_active: float = field(default_factory=time.time)
    # OpenAI-shaped messages: {"role": "user"|"assistant"|"tool", "content": ..., ...}
    captures: CaptureContext = field(default_factory=CaptureContext, repr=False)
    history: list[dict] = field(default_factory=list)
    snapshot_fingerprint: str | None = None
    spec: dict | None = None
    ready_card: tuple[str, dict] | None = None  # Released, confirmable card and its device.
    lean_card_profile: HarnessProfile | None = None  # Keep the coded report with the proposing loop.
    lean_last_execution: str | None = None
    evidence_id: str | None = None
    # bridge (True / False) -> the system prompt of this session's first turn in that mode
    system_prompts: dict[bool, str] = field(default_factory=dict)
    turns: int = 0
    # The designer's picks the package verified in this session (resolve_mentions items), by
    # (device scope, the evidence a spec gives for them, "mention:<kind>#<id>"); the latest
    # reading of each. An id means something only in the model it was read from.
    picks: dict[tuple[str, str], dict] = field(default_factory=dict)
    mention_turns: dict[str, int] = field(default_factory=dict)  # Latest message carrying explicit picks per device.
    # The roles (revit_harness.handoffs): each role's system prompt of the session's first turn that
    # used it; the task the next message may continue (tool, how often it was sent back,
    # the last message the designer got); the analyst's digest of the open model per device
    # scope (dropped when the page reports an execution) and, per scope, when the last read
    # failed and what the analyst was told; the supervisor's last verdict until the planner
    # has seen it; the spec the page confirmed (/spec/confirm with this session) until its
    # execution is reported - the supervisor reads it instead of the last proposed one.
    role_prompts: dict[str, str] = field(default_factory=dict)
    role_task: RoleTask | None = None
    digests: dict[str, str] = field(default_factory=dict)
    digest_failures: dict[str, tuple[float, str]] = field(default_factory=dict)
    pending_verdict: dict | None = None
    pending_form: dict | None = None
    form_routing: Routing | None = None
    # Only a supervisor-issued form can close a task. The acknowledgement uses its display language.
    form_stop_reply: str | None = None
    confirmed_spec: dict | None = None
    plan: Plan | None = None
    pending_workflow: WorkflowRun | None = None
    request_text: str = ""
    designer_message: str = ""  # This turn's typed message, before host annotations.
    clarification: str | None = None
    bridge_turn: threading.Lock = field(default_factory=threading.Lock, repr=False)
    proposed_in_request: bool = False
    direct_reads: int = 0
    entry: Entry = Entry.neutral()
    direct_run_limit: int | None = None  # Bound from TurnOptions while the turn holds the lock.
    language: str | None = None  # Explicit page preference; older clients retain their spec language.
    chinese: bool = False
    read_results: dict[tuple[str, str], object] = field(default_factory=dict)
    # Last direct selection change in this request, by device. Only the host sets this.
    assistant_selections: dict[str, dict] = field(default_factory=dict)
    # Last automatic attachment per device, tagged with the chat message that supplied it.
    selection_messages: dict[str, tuple[int, SelectionReference | None]] = field(default_factory=dict)
    # The guard belongs to the displayed card even if a later message brings a new selection.
    card_selection: tuple[str, SelectionReference] | None = None
    auto_pause_reason: str | None = None  # Lasts through plan closure until a new designer request.
    auto_count: int = 0
    auto_assumptions: tuple | None = None
    pending_interpretations: dict = field(default_factory=dict)
    auto_worker: object | None = None
    pending_auto_receipt: tuple[str, dict] | None = None
    request_answers: list[dict] = field(default_factory=list)
    reported_evidence: set[str] = field(default_factory=set)
    # What a provider returned with a tool call that goes back with it in the next requests
    # (Gemini's thought signature, the responses api's reasoning items): by call, for the
    # endpoint and model that returned it, in memory only (revit_harness.llm.ProviderMemory). Bounded
    # like the history: at most MEMORY_CALLS calls, no value over MEMORY_VALUE_MAX bytes, and
    # a call the trimmed history no longer has is forgotten with it (add).
    provider_memory: ProviderMemory = field(default_factory=ProviderMemory, repr=False)

    def role_prompt(self, role: str, build) -> str:
        """The session's system prompt of ``role``: built by ``build(role)`` on first use, then
        the same text for the rest of the session."""
        if role not in self.role_prompts:
            self.role_prompts[role] = build(role)
        return self.role_prompts[role]

    def remember_picks(self, scope: str, items: list[dict], *, automatic_ids=(), turn=None) -> None:
        """Keep verified picks of the device ``scope`` for this turn and every later one; a pick
        verified again takes its new reading (a renamed level), and past ``MAX_SESSION_PICKS``
        the oldest goes."""
        for item in items:
            key = (scope, mention_evidence(item.get("kind"), item.get("id")))
            previous = self.picks.pop(key, None)
            if item.get("kind") == "element" and item.get("id") in automatic_ids:
                # An unchanged explicit @ pick also has an independent, session-long origin.
                if previous != item:
                    item = {**item, "selection_turn": turn}
            else:
                self.mention_turns[scope] = self.turns + 1 if turn is None else turn
            self.picks[key] = item
        while len(self.picks) > MAX_SESSION_PICKS:
            del self.picks[next(iter(self.picks))]

    def forget_picks(self, scope: str, entries: list[dict]) -> None:
        """Drop the picks of ``scope`` a later check found gone (``{kind, id}`` entries)."""
        for entry in entries:
            self.picks.pop((scope, mention_evidence(entry.get("kind"), entry.get("id"))), None)

    def picks_for(self, scope: str) -> dict[str, dict]:
        """The verified picks of the device ``scope``, by evidence string."""
        return {evidence: item for (owner, evidence), item in self.picks.items() if owner == scope}

    def system_prompt(self, bridge: bool, build) -> str:
        """The session's system prompt for ``bridge``: built by ``build(bridge)`` on first
        use, then the same text for the rest of the session (a skill edited meanwhile
        reaches the next session)."""
        if bridge not in self.system_prompts:
            self.system_prompts[bridge] = build(bridge)
        return self.system_prompts[bridge]

    def next_turn(self) -> int:
        self.turns += 1
        return self.turns

    def touch(self) -> None:
        self.last_active = time.time()

    def is_expired(self) -> bool:
        return (time.time() - self.last_active) > TTL_SECONDS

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
    def __init__(self, *, token_time=time.time) -> None:
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()
        self._plan_tokens: dict[str, tuple[Plan, str, float]] = {}
        self._token_time = token_time

    def get_or_create(self, session_id: str | None = None) -> Session:
        with self._lock:
            self._cleanup()
            if session_id and session_id in self._sessions:
                session = self._sessions[session_id]
                session.touch()
                return session
            # Unknown or missing id: always mint a server-side id (no fixation).
            while len(self._sessions) >= MAX_SESSIONS:
                idlest = min(self._sessions.values(), key=lambda s: s.last_active)
                del self._sessions[idlest.session_id]
            session = Session(session_id=uuid.uuid4().hex)
            self._sessions[session.session_id] = session
            return session

    def get(self, session_id: str) -> Session | None:
        with self._lock:
            session = self._sessions.get(session_id)
            if session and not session.is_expired():
                session.touch()
                return session
            return None

    def bind_plan_token(self, digest: str, plan: Plan, projection: str) -> None:
        with self._lock:
            now = self._token_time()
            self._plan_tokens = {k: entry for k, entry in self._plan_tokens.items() if entry[2] > now}
            self._plan_tokens[digest] = (plan, projection, plan.expires_at)

    def claim_plan_token(self, digest: str, projection: str, scope: str) -> Plan | None:
        with self._lock:
            entry = self._plan_tokens.get(digest)
            if entry is None:
                return None
            plan, expected, expiry = entry
            if expiry <= self._token_time():
                del self._plan_tokens[digest]
                raise GateError("expired", "The confirmation expired.")
            if plan.scope != scope or projection != expected:
                raise GateError("mismatch", "The execution does not match the confirmed spec.")
            if not plan.confirmed or plan.token_digest != digest or plan.running or plan.receipt is not None:
                raise GateError("used", "This plan confirmation has already been used.")
            plan.running = True
            return plan

    def _cleanup(self) -> None:
        for key in [k for k, v in self._sessions.items() if v.is_expired()]:
            del self._sessions[key]


_store: SessionStore | None = None


def get_session_store() -> SessionStore:
    global _store
    if _store is None:
        _store = SessionStore()
    return _store
