"""Per-session chat memory used by the Organizer (Part 8's Human SI layer can write to it too).

P1 Phase 1 - the database is the source of truth (PostgreSQL in production, SQLite in tests):

  * sessions / chat_messages       owner, last agent, last_seen, the conversation's turns - every read and
                                   write is a database query; nothing about a conversation lives only in RAM.
  * journe_versions / journe_facts Journe 2.0 state, versioned. `state(sid)` hands the request a working dict
                                   (loaded from the newest version the first time); `commit(sid)` writes it back
                                   as a new version when it changed. Organizer.handle commits at the end of
                                   every request, while it still holds the conversation's (Redis) session lock,
                                   and `refresh(sid)` at the start reloads it if another worker moved it on.
                                   So at most one worker writes a conversation at a time, and none reads a stale one.

RAM holds only the working dicts of recently used conversations (bounded, LRU).

P0 limits still hold, now across every worker because the index is the `sessions` table:
  * capacity: more than `max_sessions` conversations -> the least recently used idle one is deleted;
  * TTL: a conversation idle for `ttl_s` seconds is deleted (on writes every SWEEP_EVERY touches, and by the
    AD Verse MemoryAllocator).
Deleting removes history, Journe versions/facts, owner and last agent in one transaction; the eviction hooks
then free the session lock and the StateReconciler checkpoint. A conversation a request is using (its session
lock is held or awaited) is never evicted.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional

from ..llm.base import LLMMessage
from ..storage.store import Database, SessionStore, digest as state_digest

_EMPTY = state_digest({})


class SessionMemory:
    SWEEP_EVERY = 256          # also sweep expired sessions every N touches
    TOUCH_EVERY_S = 1.0        # last_seen precision: state() reads refresh it at most once a second

    def __init__(self, max_messages: int = 50, max_sessions: int = 1000, ttl_s: float = 24 * 3600.0,
                 busy: Optional[Callable[[str], bool]] = None, clock: Callable[[], float] = time.time,
                 store: Optional[SessionStore] = None, database_url: str = ""):
        self.max_messages = max_messages
        self.max_sessions = max_sessions
        self.ttl_s = ttl_s
        self.busy = busy or (lambda sid: False)      # engine: "is a request holding this session's lock?"
        self.clock = clock
        self.store = store or SessionStore(Database(database_url), max_messages)
        self.on_evict: List[Callable[[str], None]] = []
        self._state: "OrderedDict[str, Dict]" = OrderedDict()     # working copies (hot conversations only)
        self._ver: Dict[str, tuple] = {}                          # sid -> (version_number, digest) of the copy
        self._lock = threading.RLock()
        self._touches = 0
        self._touched: Dict[str, float] = {}                      # sid -> when state() last wrote last_seen
        self.stats = {"evicted_lru": 0, "evicted_ttl": 0, "evicted_manual": 0, "versions_saved": 0,
                      "reloaded_from_db": 0}

    # ------------------------------------------------------------ lifecycle
    def _after_write(self, session_id: str, created: bool) -> None:
        """After a write: if it created a conversation, enforce the cap; every SWEEP_EVERY writes, the TTL."""
        dropped: List[str] = []
        over = (self.store.count() - self.max_sessions) if created else 0
        if over > 0:
            for sid in self.store.oldest(over + 16):
                if over <= 0:
                    break
                if sid != session_id and not self.busy(sid):
                    dropped.append(sid)
                    over -= 1
            self._delete(dropped, "evicted_lru")
        self._touches += 1
        if self._touches % self.SWEEP_EVERY == 0:
            self._delete(self._expired(keep=session_id), "evicted_ttl")

    def _expired(self, keep: Optional[str] = None) -> List[str]:
        return [sid for sid in self.store.idle_since(self.clock() - self.ttl_s)
                if sid != keep and not self.busy(sid)]

    def _delete(self, ids: List[str], reason: str) -> None:
        """The ONE place a conversation is freed: database rows, RAM copy, then the eviction hooks."""
        if not ids:
            return
        self.store.delete(ids)
        with self._lock:
            for sid in ids:
                self._state.pop(sid, None)
                self._ver.pop(sid, None)
                self._touched.pop(sid, None)
            self.stats[reason] += len(ids)
        for sid in ids:
            for hook in list(self.on_evict):
                try:
                    hook(sid)
                except Exception:   # pragma: no cover - one broken hook must not stop the others
                    pass

    def sweep(self) -> List[str]:
        """Delete every idle conversation past the TTL. Returns the evicted ids."""
        dropped = self._expired()
        self._delete(dropped, "evicted_ttl")
        return dropped

    # ------------------------------------------------------------ history
    def history(self, session_id: str) -> List[LLMMessage]:
        return [LLMMessage(r, c) for r, c in self.store.history(session_id)]

    def append(self, session_id: str, role: str, content: str) -> None:
        created = self.store.append(session_id, role, content, self.clock())
        self._after_write(session_id, created)

    # ------------------------------------------------------------ ownership
    def claim(self, session_id: str, owner: str) -> bool:
        """Bind a session to its first user; other users may not read or continue it (atomic in the DB)."""
        current, created = self.store.claim(session_id, owner, self.clock())
        self._after_write(session_id, created)
        return current == owner

    def owner(self, session_id: str):
        return self.store.owner(session_id)

    # ------------------------------------------------------------ state (Journe 2.0)
    def state(self, session_id: str) -> Dict:
        """The conversation's working state dict (e.g. Journe facts, last_hamper). Loaded from the newest
        saved version the first time; written back by commit()."""
        with self._lock:
            st = self._state.get(session_id)
            if st is not None:
                self._state.move_to_end(session_id)
        if st is None:
            loaded, vnum, dig = self.store.load_latest(session_id)
            with self._lock:
                st = self._state.get(session_id)
                if st is None:
                    st = loaded if loaded is not None else {}
                    self._state[session_id] = st
                    self._ver[session_id] = (vnum or 0, dig or _EMPTY)
                    if loaded is not None:
                        self.stats["reloaded_from_db"] += 1
                    self._trim_cache(session_id)
        now = self.clock()
        if abs(now - self._touched.get(session_id, -1e18)) >= self.TOUCH_EVERY_S:
            with self._lock:
                self._touched[session_id] = now
            self._after_write(session_id, self.store.touch(session_id, now))
        return st

    def _trim_cache(self, keep: str) -> None:
        """RAM bound for working copies (caller holds the lock). Dirty copies are saved before they go."""
        while len(self._state) > self.max_sessions:
            sid = next((s for s in self._state if s != keep and not self.busy(s)), None)
            if sid is None:
                return
            self._commit_unlocked(sid, "-")
            self._state.pop(sid, None)
            self._ver.pop(sid, None)
            self._touched.pop(sid, None)

    def peek_state(self, session_id: str) -> Optional[Dict]:
        """The working copy if this worker has one, without loading or counting as activity."""
        return self._state.get(session_id)

    def commit(self, session_id: str, request_id: str = "-") -> Optional[int]:
        """Save the working copy as a new Journe version if it changed. Returns the new version number."""
        with self._lock:
            return self._commit_unlocked(session_id, request_id)

    def _commit_unlocked(self, session_id: str, request_id: str) -> Optional[int]:
        st = self._state.get(session_id)
        if st is None:
            return None
        d = state_digest(st)
        if d == self._ver.get(session_id, (0, _EMPTY))[1]:
            return None
        v = self.store.save_version(session_id, st, request_id=request_id, digest=d, now=self.clock())
        self._ver[session_id] = (v["version_number"], d)
        self.stats["versions_saved"] += 1
        return v["version_number"]

    def save_version(self, session_id: str, state: Dict, request_id: str = "-", **meta: Any) -> Dict[str, Any]:
        """A version with extra metadata (TimeTraveler: travel=True, fingerprint, hamper_sig, keys)."""
        with self._lock:
            d = state_digest(state)
            v = self.store.save_version(session_id, state, request_id=request_id, digest=d, now=self.clock(), **meta)
            if self._state.get(session_id) is state:
                self._ver[session_id] = (v["version_number"], d)
            self.stats["versions_saved"] += 1
            return v

    def refresh(self, session_id: str) -> bool:
        """Start of a request (session lock held): if another worker saved a newer version, reload it into
        the working copy in place. Returns True if it reloaded."""
        with self._lock:
            st = self._state.get(session_id)
            if st is None:
                return False
            mine = self._ver.get(session_id, (0, _EMPTY))[0]
        latest = self.store.latest(session_id)
        if latest is None or latest[0] == mine:
            return False
        loaded, vnum, dig = self.store.load_latest(session_id)
        with self._lock:
            st.clear()
            st.update(loaded or {})
            self._ver[session_id] = (vnum or 0, dig or _EMPTY)
            self.stats["reloaded_from_db"] += 1
        return True

    # ------------------------------------------------------------ last agent
    def set_last_agent(self, session_id: str, agent_id: str) -> None:
        self._after_write(session_id, self.store.set_last_agent(session_id, agent_id, self.clock()))

    def last_agent(self, session_id: str):
        """The agent that handled this session's previous turn (for follow-ups like 'make it cheaper')."""
        return self.store.last_agent(session_id)

    # ------------------------------------------------------------ admin
    def clear(self, session_id: str) -> bool:
        existed = self.store.has_history(session_id)
        known = self.store.exists(session_id) or session_id in self._state
        if known:
            self._delete([session_id], "evicted_manual")
        return existed

    def sessions(self) -> List[str]:
        """Conversations with chat history."""
        return self.store.sessions_with_history()

    def cached_ids(self) -> List[str]:
        """Conversations this worker holds a working copy of (the only ones that can need trimming here)."""
        with self._lock:
            return list(self._state)

    def session_ids(self) -> List[str]:
        """Every live conversation (history, Journe state or owner), least recently used first."""
        return self.store.session_ids()

    def footprint(self) -> Dict[str, int]:
        """How many rows / working copies each per-session store holds (they must all stay <= max_sessions)."""
        fp = self.store.footprint()
        with self._lock:
            fp["states"] = len(self._state)
        return fp

    def backend(self) -> str:
        return self.store.db.describe()
