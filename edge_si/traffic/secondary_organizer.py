"""
Secondary Cached Organizer (notebook page 3: "a single organizer can't handle
tri traffic management, so there is a secondary organizer which acts as a
cached organizer LLM to avoid latency").

It sits in front of the primary Organizer and does two things:

1. RESPONSE CACHE (fast lane)
   Final, fully verified answers are cached by prompt embedding. A new request
   is answered from cache - no router, no LLM, no tools - when ALL hold:
     * its embedding is >= `threshold` similar to a cached prompt, and
     * it contains exactly the same numbers (so "$50 each" never gets the
       "$60 each" answer), and
     * the session has no history yet (follow-ups depend on context), and
     * the cached answer was marked cacheable by the Organizer (global CRAG
       PASS, agent CRAG PASS, no human review, no personal data, context-free).
   The new session also receives the cached session state (e.g. last_hamper),
   so a follow-up like "how much CO2 will that save?" still works.

2. REQUEST COALESCING (single-flight lock)
   If N users send a similar prompt at the same moment, only the first one
   (the leader) goes to the Organizer/LLM. The others wait on the leader's
   lock and are then served from the cache the leader just filled. The LLM
   sees one request instead of N.
"""
from __future__ import annotations

import copy
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

import numpy as np

from ..core.embedder import Embedder
from ..crag.global_crag import numbers_in


def number_signature(text: str) -> FrozenSet[float]:
    return frozenset(round(n, 2) for n in numbers_in(text))


@dataclass
class CachedAnswer:
    id: str
    prompt: str
    numbers: FrozenSet[float]
    result: Dict[str, Any]              # asdict(OrganizerResult) of the original request
    state: Dict[str, Any]               # session state to hand to the new session
    created_at: float = field(default_factory=time.time)
    hits: int = 0


@dataclass(eq=False)  # identity comparison (holds a numpy vector)
class Flight:
    key_vec: np.ndarray
    numbers: FrozenSet[float]
    prompt: str
    done: threading.Event = field(default_factory=threading.Event)
    followers: int = 0


class SecondaryOrganizer:
    def __init__(self, organizer, embedder: Embedder, threshold: float = 0.92, ttl_s: float = 600,
                 max_entries: int = 2000, coalesce_threshold: float = 0.92, follower_timeout_s: float = 60):
        self.organizer = organizer
        self.embedder = embedder
        self.threshold = threshold
        self.ttl = ttl_s
        self.max_entries = max_entries
        self.coalesce_threshold = coalesce_threshold
        self.follower_timeout = follower_timeout_s
        self._entries: List[Tuple[np.ndarray, CachedAnswer]] = []
        self._flights: List[Flight] = []
        self._lock = threading.Lock()
        self.stats = {"lookups": 0, "hits": 0, "stores": 0, "coalesced": 0, "leaders": 0, "evictions": 0}

    # ------------------------------------------------------------- lookup
    def _eligible(self, session_id: Optional[str]) -> bool:
        return not session_id or not self.organizer.memory.history(session_id)

    def _find(self, vec: np.ndarray, nums: FrozenSet[float]) -> Optional[CachedAnswer]:
        now = time.time()
        best, best_sim = None, self.threshold
        for v, entry in self._entries:
            if now - entry.created_at > self.ttl or entry.numbers != nums:
                continue
            sim = float(v @ vec)
            if sim >= best_sim:
                best, best_sim = entry, sim
        return best

    def lookup(self, prompt: str, session_id: Optional[str], user_id: str) -> Optional[Dict[str, Any]]:
        """Fast lane. Returns a ready response dict, or None."""
        if not self._eligible(session_id):
            return None
        if self.organizer.antibot is not None and self.organizer.antibot.scan(prompt).verdict != "CLEAN":
            return None  # suspicious prompts always take the full, logged path
        self.stats["lookups"] += 1
        vec, nums = self.embedder.embed(prompt), number_signature(prompt)
        with self._lock:
            entry = self._find(vec, nums)
            if entry is None:
                return None
            entry.hits += 1
            self.stats["hits"] += 1
        return self._serve(entry, prompt, session_id, user_id)

    def _serve(self, entry: CachedAnswer, prompt: str, session_id: Optional[str], user_id: str) -> Dict[str, Any]:
        t0 = time.perf_counter()
        org = self.organizer
        session_id = session_id or uuid.uuid4().hex[:12]
        request_id = uuid.uuid4().hex[:12]
        out = copy.deepcopy(entry.result)
        # hand the new session the same state (e.g. last_hamper) and memory, so follow-ups work.
        # P0: under the session lock, like every other writer of Journe 2.0 state
        with org.session_locks.hold(session_id, request_id, "secondary_cache"):
            org.memory.state(session_id).update(copy.deepcopy(entry.state))
            org.memory.append(session_id, "user", prompt)
            org.memory.append(session_id, "assistant", out["answer"])
            if out.get("result"):
                org.memory.set_last_agent(session_id, out["result"]["agent_id"])
            org.memory.commit(session_id, request_id)
        receipt = None
        if org.treewinder is not None:
            blk = org.treewinder.record_event(
                "cache_hit", {"source_request_id": entry.result["request_id"], "cache_entry": entry.id,
                              "user_id": user_id, "agent_id": (out.get("result") or {}).get("agent_id")},
                request_id=request_id, session_id=session_id,
                agent_id="secondary_organizer", verdict="PASS")
            receipt = {"request_id": request_id, "chain_head": org.treewinder.ledger.head_hash,
                       "blocks": [{"index": blk.index, "kind": blk.kind, "verdict": blk.verdict, "hash": blk.hash}],
                       "served_from_request_id": entry.result["request_id"], "signed": org.treewinder.ledger.signed}
        out.update(
            request_id=request_id, session_id=session_id, ledger=receipt, lane="fast",
            trace=[{"step": "secondary_organizer", "cache_entry": entry.id, "served_from": entry.result["request_id"],
                    "t_ms": round((time.perf_counter() - t0) * 1000, 3)}],
            tokens={k: 0 for k in out.get("tokens", {"total": 0})},
            total_latency_ms=round((time.perf_counter() - t0) * 1000, 3),
        )
        out["decision"] = {**out.get("decision", {}), "path": "secondary_cache", "llm_called": False}
        return out

    # ------------------------------------------------------------ storing
    def store(self, prompt: str, result_dict: Dict[str, Any], state: Dict[str, Any]) -> None:
        if not result_dict.get("cacheable"):
            return
        entry = CachedAnswer(uuid.uuid4().hex[:10], prompt, number_signature(prompt), copy.deepcopy(result_dict),
                             copy.deepcopy(state))
        vec = self.embedder.embed(prompt)
        with self._lock:
            now = time.time()
            self._entries = [(v, e) for v, e in self._entries if now - e.created_at <= self.ttl]
            while len(self._entries) >= self.max_entries:
                self._entries.pop(0)
                self.stats["evictions"] += 1
            self._entries.append((vec, entry))
            self.stats["stores"] += 1

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    # ---------------------------------------------------------- coalescing
    def join_flight(self, prompt: str, session_id: Optional[str]) -> Tuple[bool, Optional[Flight]]:
        """Returns (is_leader, flight). Followers should wait on flight.done, then call lookup() again."""
        if not self._eligible(session_id):
            return True, None
        vec, nums = self.embedder.embed(prompt), number_signature(prompt)
        with self._lock:
            for f in self._flights:
                if f.numbers == nums and float(f.key_vec @ vec) >= self.coalesce_threshold:
                    f.followers += 1
                    self.stats["coalesced"] += 1
                    return False, f
            f = Flight(vec, nums, prompt)
            self._flights.append(f)
            self.stats["leaders"] += 1
            return True, f

    def land(self, flight: Optional[Flight]) -> None:
        if flight is None:
            return
        with self._lock:
            self._flights = [f for f in self._flights if f is not flight]
        flight.done.set()

    # ---------------------------------------------------------------- run
    def compute(self, prompt: str, session_id: Optional[str], user_id: str, organizer=None) -> Dict[str, Any]:
        """Slow path (inside a traffic-gate slot): a sub-organizer from the pool runs the full pipeline,
        then the verified answer fills the cache."""
        out = (organizer or self.organizer).handle(prompt, session_id=session_id, user_id=user_id)
        d = asdict(out)
        if out.cacheable and not out.blocked:
            with self.organizer.session_locks.hold(out.session_id, out.request_id, "secondary_cache"):
                self.store(prompt, d, self.organizer.memory.state(out.session_id))   # store() deep-copies
        return d

    def summary(self) -> Dict[str, Any]:
        s = dict(self.stats)
        s["size"] = len(self._entries)
        s["in_flight"] = len(self._flights)
        s["hit_rate"] = round(s["hits"] / s["lookups"], 3) if s["lookups"] else 0.0
        return s
