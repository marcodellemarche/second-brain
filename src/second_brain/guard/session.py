"""Per-session guard state: taint flags, the parent chain, known URLs and call counts.

State is in memory and shared by all hook threads. Every lookup that spans sessions walks the
parent chain, so a flag set on a parent after a child started still applies to the child.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any

# A forwarded message is tainted for the turn that follows it, not for the rest of the evening.
FORWARD_TTL_SECONDS = 600.0
# What the reviewer sees of the owner: their last typed messages of the day, never tool output.
OWNER_MESSAGES_KEPT = 12
OWNER_MESSAGE_TTL_SECONDS = 24 * 3600.0
OWNER_MESSAGE_CHARS = 2000


def call_key(tool: str, args: dict[str, Any]) -> str:
    """Stable key for a tool call: same tool and same args in any key order hash the same."""
    payload = json.dumps([tool, args], sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class SessionState:
    sid: str
    sender: str = ""
    platform: str = ""
    parent: str | None = None
    untrusted_seen: bool = False
    private_seen: bool = False
    known_urls: set[str] = field(default_factory=set)
    # Links a web search returned in this session, exactly as the engine gave them.
    found_urls: set[str] = field(default_factory=set)
    # File names of the attachments the owner sent in this session, as Hermes saved them.
    attachments: set[str] = field(default_factory=set)
    steps: int = 0
    started: float = field(default_factory=time.monotonic)
    call_counts: dict[str, int] = field(default_factory=dict)
    empty_searches: int = 0
    # Searches allowed whose result has not come back: parallel calls are all decided first.
    pending_searches: int = 0
    # Long numbers, emails and IBANs read from private notes: a search carrying one is escalated.
    private_markers: set[str] = field(default_factory=set)


class SessionStore:
    """Thread-safe registry of session state."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, SessionState] = {}
        # Keyed by sender, not by session: the dispatch hook and the turn do not share a session id.
        self._forwards: dict[str, float] = {}
        # Keyed by sender too: a background review run has its own session but the same owner.
        self._owner_messages: dict[str, list[tuple[float, str]]] = {}

    def get(self, sid: str) -> SessionState:
        with self._lock:
            state = self._sessions.get(sid)
            if state is None:
                state = SessionState(sid=sid)
                self._sessions[sid] = state
            return state

    def set_identity(self, sid: str, sender: str = "", platform: str = "") -> None:
        """Remember who is talking. An empty value never clears what is already known."""
        with self._lock:
            state = self.get(sid)
            if sender:
                state.sender = sender
            if platform:
                state.platform = platform

    def link_child(self, child_sid: str, parent_sid: str) -> None:
        with self._lock:
            self.get(child_sid).parent = parent_sid
            self.get(parent_sid)

    def root(self, sid: str) -> SessionState:
        """Last session of the chain. A cycle stops the walk at its last distinct member."""
        with self._lock:
            state = self.get(sid)
            seen = {state.sid}
            while state.parent is not None and state.parent not in seen:
                seen.add(state.parent)
                state = self.get(state.parent)
            return state

    def sender(self, sid: str) -> str:
        """First non-empty sender walking up the chain."""
        with self._lock:
            for state in self._chain(sid):
                if state.sender:
                    return state.sender
            return ""

    def flags(self, sid: str) -> tuple[bool, bool]:
        """(untrusted_seen, private_seen) OR-ed over the whole chain."""
        with self._lock:
            chain = self._chain(sid)
            return (
                any(state.untrusted_seen for state in chain),
                any(state.private_seen for state in chain),
            )

    def mark_untrusted(self, sid: str) -> None:
        with self._lock:
            self.get(sid).untrusted_seen = True

    def mark_private(self, sid: str) -> None:
        with self._lock:
            self.get(sid).private_seen = True

    def add_private_markers(self, sid: str, markers: set[str]) -> None:
        with self._lock:
            self.get(sid).private_markers.update(markers)

    def private_markers(self, sid: str) -> set[str]:
        with self._lock:
            return set().union(*(state.private_markers for state in self._chain(sid)))

    def note_owner_message(self, sender: str, text: str, now: float | None = None) -> None:
        if not sender or not text.strip():
            return
        stamp = now if now is not None else time.monotonic()
        with self._lock:
            kept = self._owner_messages.setdefault(sender, [])
            kept.append((stamp, text[:OWNER_MESSAGE_CHARS]))
            del kept[:-OWNER_MESSAGES_KEPT]

    def owner_messages(self, sender: str, now: float | None = None) -> list[str]:
        """The sender's recent typed messages, oldest first, without the expired ones."""
        stamp = now if now is not None else time.monotonic()
        with self._lock:
            kept = self._owner_messages.get(sender, [])
            return [text for when, text in kept if stamp - when <= OWNER_MESSAGE_TTL_SECONDS]

    def add_known_urls(self, sid: str, urls: set[str] | list[str]) -> None:
        with self._lock:
            self.get(sid).known_urls.update(urls)

    def knows_url(self, sid: str, url: str) -> bool:
        with self._lock:
            return any(url in state.known_urls for state in self._chain(sid))

    def add_found_urls(self, sid: str, urls: set[str]) -> None:
        with self._lock:
            self.get(sid).found_urls.update(urls)

    def found_url(self, sid: str, url: str) -> bool:
        with self._lock:
            return any(url in state.found_urls for state in self._chain(sid))

    def add_attachments(self, sid: str, names: set[str]) -> None:
        with self._lock:
            self.get(sid).attachments.update(names)

    def knows_attachment(self, sid: str, name: str) -> bool:
        with self._lock:
            return any(name in state.attachments for state in self._chain(sid))

    def record_call(self, sid: str, tool: str, args: dict[str, Any]) -> int:
        """Count this exact call in this session, including the one being recorded."""
        key = call_key(tool, args)
        with self._lock:
            counts = self.get(sid).call_counts
            counts[key] = counts.get(key, 0) + 1
            return counts[key]

    def next_step(self, sid: str) -> tuple[int, float]:
        """Count one more step and return (steps, started) atomically."""
        with self._lock:
            state = self.get(sid)
            state.steps += 1
            return state.steps, state.started

    def note_search(self, sid: str, new_items: int) -> int:
        """Reset the empty-search streak on new results, extend it otherwise. Returns the streak."""
        with self._lock:
            state = self.get(sid)
            state.empty_searches = 0 if new_items > 0 else state.empty_searches + 1
            state.pending_searches = max(0, state.pending_searches - 1)
            return state.empty_searches

    def start_search(self, sid: str) -> None:
        with self._lock:
            self.get(sid).pending_searches += 1

    def pending_searches(self, sid: str) -> int:
        with self._lock:
            return self.get(sid).pending_searches

    def start_turn(self, sid: str, now: float | None = None) -> None:
        """Zero the run budget of a new user turn. Taint flags, sender, parent and URLs stay."""
        with self._lock:
            state = self.get(sid)
            state.steps = 0
            state.started = now if now is not None else time.monotonic()
            state.call_counts = {}
            state.empty_searches = 0
            state.pending_searches = 0

    def empty_searches(self, sid: str) -> int:
        with self._lock:
            return self.get(sid).empty_searches

    def note_forward(self, sender: str, now: float | None = None) -> None:
        """Remember that this sender's next message is forwarded text written by someone else."""
        stamp = now if now is not None else time.monotonic()
        with self._lock:
            self._prune_forwards(stamp)
            self._forwards[sender] = stamp

    def consume_forward(self, sender: str, now: float | None = None) -> bool:
        """True once for a forward still pending for this sender, and it is then gone."""
        if not sender:
            return False
        stamp = now if now is not None else time.monotonic()
        with self._lock:
            self._prune_forwards(stamp)
            return self._forwards.pop(sender, None) is not None

    def forget(self, sid: str) -> None:
        with self._lock:
            self._sessions.pop(sid, None)

    def _prune_forwards(self, now: float) -> None:
        """Drop forwards nothing consumed: a stale one must not taint a later typed message."""
        for sender, stamp in list(self._forwards.items()):
            if now - stamp > FORWARD_TTL_SECONDS:
                del self._forwards[sender]

    def _chain(self, sid: str) -> list[SessionState]:
        """Sessions from `sid` up to the root, each at most once. Caller holds the lock."""
        chain: list[SessionState] = []
        seen: set[str] = set()
        state: SessionState | None = self.get(sid)
        while state is not None and state.sid not in seen:
            seen.add(state.sid)
            chain.append(state)
            state = self._sessions.get(state.parent) if state.parent is not None else None
        return chain
