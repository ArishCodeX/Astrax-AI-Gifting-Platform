"""
Parallelized Sub-Organizer Pool.

    Traffic Gate (lanes) ──► OrganizerPool: [sub-organizer-1 … sub-organizer-5]
                                   │  any free sub-organizer takes the request
                                   ▼
                     sub-organizer runs the pipeline in a worker thread
                     (Antibot → router → decide → AGENT LOCK → agent + CRAG → global CRAG → ledger)

* `size` sub-organizers can work at the same time. They are clones of the
  primary Organizer: they share the router, caches, agents, memory, ledger
  and lock registries, and keep no per-request state of their own, so they
  are safe to run in parallel.
* The Traffic Gate admits at most `size` requests (standard lane); extra
  requests wait in the gate's slow lane, so a free sub-organizer is normally
  available the moment a request is admitted. lease() still waits safely if
  one is not.
* Inside, the per-agent locks make requests for the SAME agent queue, while
  requests for DIFFERENT agents run fully in parallel.
"""
from __future__ import annotations

import asyncio
import threading
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional

from .organizer import Organizer


class OrganizerPool:
    def __init__(self, primary: Organizer, size: int = 5, poll_s: float = 0.002):
        if size < 1:
            raise ValueError("pool size must be >= 1")
        self.primary = primary
        self.members: List[Organizer] = [primary.clone(f"sub-organizer-{i + 1}") for i in range(size)]
        self._retiring: set = set()   # busy members Zenith removed; they leave when their request ends
        self._next_id = size + 1
        self._free: List[Organizer] = list(self.members)
        self._busy: Dict[str, float] = {}
        self._handled: Dict[str, int] = {m.name: 0 for m in self.members}
        self._waiting = 0
        self._lock = threading.Lock()
        self.poll_s = poll_s
        self.stats = {"leases": 0, "waited_for_member": 0, "total_wait_ms": 0.0}

    @property
    def size(self) -> int:
        return len(self.members)

    @property
    def active(self) -> int:
        return len(self._busy)

    @property
    def waiting(self) -> int:
        return self._waiting

    def _try_take(self):
        with self._lock:
            if self._free:
                m = self._free.pop(0)
                self._busy[m.name] = time.time()
                self.stats["leases"] += 1
                return m
        return None

    def _give_back(self, m: Organizer) -> None:
        with self._lock:
            self._busy.pop(m.name, None)
            self._handled[m.name] = self._handled.get(m.name, 0) + 1
            if m.name in self._retiring:
                self._retiring.discard(m.name)
            else:
                self._free.append(m)

    # ------------------------------------------------------- Zenith auto-scaling
    def grow(self, n: int) -> List[str]:
        """Add n new sub-organizers (clones of the primary, sharing every layer). Returns their names."""
        added = []
        with self._lock:
            for _ in range(max(0, n)):
                m = self.primary.clone(f"sub-organizer-{self._next_id}")
                self._next_id += 1
                self.members.append(m)
                self._free.append(m)
                self._handled.setdefault(m.name, 0)
                added.append(m.name)
        return added

    def shrink(self, n: int, floor: int = 1) -> List[str]:
        """Remove up to n sub-organizers, newest first, never below `floor`. A busy one finishes its request first."""
        removed = []
        with self._lock:
            for m in sorted(self.members, key=lambda x: -int(x.name.rsplit("-", 1)[-1])):
                if len(removed) >= n or len(self.members) <= floor:
                    break
                self.members.remove(m)
                if m in self._free:
                    self._free.remove(m)
                else:
                    self._retiring.add(m.name)
                removed.append(m.name)
        return removed

    def replace(self, name: str) -> Optional[str]:
        """AD Verse Flourish: swap a hung sub-organizer for a fresh clone. The hung one is dropped when
        (if ever) its request returns; the pool keeps its size."""
        with self._lock:
            m = next((x for x in self.members if x.name == name), None)
            if m is None:
                return None
            self.members.remove(m)
            if m in self._free:
                self._free.remove(m)
            else:
                self._retiring.add(m.name)
            fresh = self.primary.clone(f"sub-organizer-{self._next_id}")
            self._next_id += 1
            self.members.append(fresh)
            self._free.append(fresh)
            self._handled.setdefault(fresh.name, 0)
            return fresh.name

    def busy_for(self) -> Dict[str, float]:
        """Seconds each busy sub-organizer has been on its current request."""
        now = time.time()
        with self._lock:
            return {n: now - t for n, t in self._busy.items() if n not in self._retiring}

    @asynccontextmanager
    async def lease(self) -> AsyncIterator[Organizer]:
        m = self._try_take()
        if m is None:
            t0 = time.perf_counter()
            with self._lock:
                self._waiting += 1
                self.stats["waited_for_member"] += 1
            try:
                while m is None:
                    await asyncio.sleep(self.poll_s)
                    m = self._try_take()
            finally:
                with self._lock:
                    self._waiting -= 1
                    self.stats["total_wait_ms"] += (time.perf_counter() - t0) * 1000
        try:
            yield m
        finally:
            self._give_back(m)

    def summary(self) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            return {
                "size": self.size,
                "active": len(self._busy),
                "free": len(self._free),
                "waiting_for_member": self._waiting,
                "busy": {name: round((now - t) * 1000, 1) for name, t in self._busy.items()},  # ms running
                "handled": dict(self._handled),
                **self.stats,
            }
