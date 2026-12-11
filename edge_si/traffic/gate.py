"""
Traffic Gatekeeper - the "tri traffic management system to avoid being
traffic shattered" (notebook page 3).

Three lanes:
  FAST      answered by the secondary cached organizer; never takes a slot
  STANDARD  up to `standard_slots` requests run at once
  SLOW      when standard is full, requests are *shifted* to a FIFO overflow
            queue (up to `slow_queue_max` waiting, each for up to
            `slow_wait_s`) and take the next free slot in arrival order
  SHED      if even the slow queue is full, the request is refused at once
            with 503 + Retry-After instead of piling up until the server
            runs out of threads/memory and crashes mid-demo

Implemented with plain counters + a ticket queue polled every few ms, so it
is safe across event loops (uvicorn, TestClient) and needs no extra deps.
"""
from __future__ import annotations

import asyncio
import itertools
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import AsyncIterator, Deque, Dict


class Overloaded(Exception):
    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.retry_after = retry_after


class TrafficGate:
    def __init__(self, standard_slots: int = 4, slow_queue_max: int = 32, slow_wait_s: float = 30.0,
                 poll_s: float = 0.005):
        self.standard_slots = standard_slots
        self.slow_queue_max = slow_queue_max
        self.slow_wait_s = slow_wait_s
        self.poll_s = poll_s
        self._active = 0
        self._queue: Deque[int] = deque()
        self._tickets = itertools.count()
        self._lock = threading.Lock()
        self.stats: Dict[str, float] = {"standard": 0, "slow": 0, "shed": 0, "slow_timeouts": 0,
                                        "max_queue_seen": 0, "total_slow_wait_ms": 0.0}

    @property
    def active(self) -> int:
        return self._active

    @property
    def queued(self) -> int:
        return len(self._queue)

    def resize(self, standard_slots: int) -> None:
        """Zenith: change how many requests run at once. Running requests are never interrupted."""
        with self._lock:
            self.standard_slots = max(1, int(standard_slots))

    def utilisation(self) -> float:
        return round((self._active + len(self._queue)) / max(self.standard_slots, 1), 2)

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[str]:
        lane = await self._acquire()
        try:
            yield lane
        finally:
            with self._lock:
                self._active -= 1

    async def _acquire(self) -> str:
        with self._lock:
            if self._active < self.standard_slots and not self._queue:
                self._active += 1
                self.stats["standard"] += 1
                return "standard"
            if len(self._queue) >= self.slow_queue_max:
                self.stats["shed"] += 1
                raise Overloaded("server is at capacity; please retry shortly", retry_after=5)
            ticket = next(self._tickets)
            self._queue.append(ticket)
            self.stats["max_queue_seen"] = max(self.stats["max_queue_seen"], len(self._queue))

        t0 = time.perf_counter()
        deadline = t0 + self.slow_wait_s
        try:
            while True:
                with self._lock:
                    if self._queue and self._queue[0] == ticket and self._active < self.standard_slots:
                        self._queue.popleft()
                        self._active += 1
                        self.stats["slow"] += 1
                        self.stats["total_slow_wait_ms"] += (time.perf_counter() - t0) * 1000
                        return "slow"
                if time.perf_counter() > deadline:
                    self.stats["slow_timeouts"] += 1
                    raise Overloaded("waited too long in the slow lane; please retry", retry_after=10)
                await asyncio.sleep(self.poll_s)
        except BaseException:
            with self._lock:
                if ticket in self._queue:
                    self._queue.remove(ticket)
            raise

    def summary(self) -> Dict[str, float]:
        s = dict(self.stats)
        s.update(active=self._active, queued=len(self._queue), standard_slots=self.standard_slots,
                 slow_queue_max=self.slow_queue_max, utilisation=self.utilisation())
        s["avg_slow_wait_ms"] = round(s["total_slow_wait_ms"] / s["slow"], 1) if s["slow"] else 0.0
        s.pop("total_slow_wait_ms")
        return s
