"""
Per-agent (and per-conversation) mutex locks.

P1 Phase 2: the locks live in Redis (redis-py `redis.lock`), so MiniZenith agent lanes and conversation
locks are safe across every worker thread AND every worker process / container:

  * acquire = SET key token NX PX lease (redis-py Lock); the lease (EDGE_SI_LOCK_LEASE, default 60 s) is
    renewed every lease/3 by one background thread while the lock is held, so a crashed worker's lock
    frees itself after one lease instead of blocking the agent forever;
  * waiters are a sorted set per key (score = when they started waiting), which gives MiniZenith its
    distributed "how many are queued / how long has the oldest waited" signal;
  * release = the redis-py Lua compare-and-delete: a worker can never release someone else's lock.

Backends: EDGE_SI_REDIS_URL set -> real Redis; unset -> fakeredis in process (tests, single-process dev);
fakeredis not installed / redis=None -> the in-process FIFO FairLock below (the pre-P1 behaviour).
Redis locks are not FIFO (waiters poll every 2 ms); FairLock is.

    registry = AgentLockRegistry()
    with registry.hold("gifting_agent", request_id="r1", holder="sub-organizer-2") as wait_ms:
        agent.run(...)

* One lock per agent id, created on first use: {"gifting_agent": FairLock, "esg_agent": FairLock, ...}
* Requests for the SAME agent queue up; requests for DIFFERENT agents never
  block each other (Gifting and ESG run fully in parallel).
* FairLock is FIFO (first come, first served) - a plain threading.Lock lets
  late arrivals jump the queue, which makes tail latency unpredictable.
* A waiter gives up after `timeout_s` with AgentBusy (the API turns that into 503).
* Metrics per agent: acquisitions, how many had to wait, avg / max / last wait,
  who holds it now, how many are waiting.

Sub-organizers run in worker threads, so a waiting request blocks only its own
worker thread; the async event loop keeps serving everyone else.
"""
from __future__ import annotations

import itertools
import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import Any, Deque, Dict, Iterator, List, Optional, Tuple
import uuid
import weakref

from ..infra.redis_client import DEFAULT, describe, resolve


class AgentBusy(RuntimeError):
    def __init__(self, agent_id: str, waited_s: float):
        super().__init__(f"agent '{agent_id}' is busy; waited {waited_s:.1f}s")
        self.agent_id = agent_id


class FairLock:
    """FIFO mutex: waiters acquire strictly in arrival order."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._queue: Deque[int] = deque()
        self._tickets = itertools.count()
        self._held = False
        self.holder: Optional[str] = None
        self._since: Dict[int, float] = {}       # ticket -> when it started waiting

    @property
    def oldest_wait_ms(self) -> float:
        with self._cond:
            if not self._since:
                return 0.0
            return round((time.monotonic() - min(self._since.values())) * 1000, 1)

    def acquire(self, timeout: Optional[float] = None, holder: str = "") -> bool:
        with self._cond:
            ticket = next(self._tickets)
            self._queue.append(ticket)
            self._since[ticket] = time.monotonic()
            deadline = None if timeout is None else time.monotonic() + timeout
            while self._held or self._queue[0] != ticket:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    self._queue.remove(ticket)
                    self._since.pop(ticket, None)
                    self._cond.notify_all()
                    return False
                self._cond.wait(remaining)
            self._queue.popleft()
            self._since.pop(ticket, None)
            self._held = True
            self.holder = holder
            return True

    def release(self) -> None:
        with self._cond:
            self._held = False
            self.holder = None
            self._cond.notify_all()

    @property
    def waiting(self) -> int:
        return len(self._queue)

    @property
    def locked(self) -> bool:
        return self._held


class _LocalBackend:
    """In-process FairLocks (no Redis)."""
    kind = "in-process"

    def __init__(self) -> None:
        self._locks: Dict[str, FairLock] = {}
        self._guard = threading.Lock()

    def _lock_for(self, key: str) -> FairLock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = self._locks[key] = FairLock()
            return lock

    def acquire(self, key: str, timeout: float, holder: str):
        """Acquire the CURRENT lock for key. If the key was discarded (an evicted session) while we waited,
        the lock we hold is stale: release it and take the registry's current one, so two holders never coexist."""
        deadline = time.perf_counter() + timeout
        while True:
            lock = self._lock_for(key)
            contended = lock.locked or lock.waiting > 0
            if not lock.acquire(max(0.0, deadline - time.perf_counter()), holder=holder):
                return None, contended
            with self._guard:
                current = self._locks.get(key)
            if current is lock:
                return lock, contended
            lock.release()

    def try_acquire(self, key: str, holder: str):
        if self.in_use(key):
            return None
        lock, _ = self.acquire(key, 0.0, holder)
        return lock

    @staticmethod
    def release(handle) -> bool:
        handle.release()
        return True

    def in_use(self, key: str) -> bool:
        with self._guard:
            lock = self._locks.get(key)
        return lock is not None and (lock.locked or lock.waiting > 0)

    def forget(self, key: str) -> bool:
        with self._guard:
            lock = self._locks.get(key)
            if lock is not None and (lock.locked or lock.waiting):
                return False
            self._locks.pop(key, None)
            return True

    def state(self, key: str) -> Dict[str, Any]:
        with self._guard:
            lock = self._locks.get(key)
        if lock is None:
            return {"busy": False, "waiting": 0, "oldest_wait_ms": 0.0, "holder": None}
        return {"busy": lock.locked, "waiting": lock.waiting, "oldest_wait_ms": lock.oldest_wait_ms,
                "holder": lock.holder}


class _Renewer:
    """ONE daemon thread for the whole process: extends the lease of every Redis lock that is still held."""

    def __init__(self) -> None:
        self._held: "weakref.WeakValueDictionary[str, Any]" = weakref.WeakValueDictionary()
        self._guard = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self.period_s = 1.0

    def add(self, token: str, lock: Any) -> None:
        with self._guard:
            self._held[token] = lock
            self.period_s = min(self.period_s, max(0.05, (lock.timeout or 3.0) / 3))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="redis-lock-renewer", daemon=True)
                self._thread.start()

    def remove(self, token: str) -> None:
        with self._guard:
            self._held.pop(token, None)

    def _loop(self) -> None:
        while True:
            time.sleep(self.period_s)
            with self._guard:
                held = list(self._held.values())
            for lk in held:
                try:
                    lk.reacquire()           # TTL back to the full lease (only if we still own it)
                except Exception:            # lost (expired) or Redis hiccup: release() will report it
                    pass


_RENEWER = _Renewer()


class _RedisBackend:
    """redis-py distributed locks + a waiters sorted set per key."""
    kind = "redis"

    def __init__(self, r: Any, namespace: str, prefix: str, lease_s: float, timeout_s: float):
        self.r, self.ns, self.prefix = r, namespace, prefix
        self.lease_s, self.timeout_s = float(lease_s), float(timeout_s)
        self._holders: Dict[str, str] = {}       # key -> holder, for locks held by THIS process
        self._guard = threading.Lock()
        self.lease_lost = 0
        # try_hold in ONE round trip: free AND nobody waiting -> take it (same SET NX PX as redis-py's Lock)
        self._try_script = r.register_script(
            "if redis.call('zcard', KEYS[2]) > 0 then return 0 end "
            "if redis.call('set', KEYS[1], ARGV[1], 'NX', 'PX', ARGV[2]) then return 1 end return 0")

    def _k(self, key: str) -> str:
        return f"{self.prefix}:lock:{self.ns}:{key}"

    def _w(self, key: str) -> str:
        return f"{self.prefix}:wait:{self.ns}:{key}"

    def _lock(self, key: str):
        return self.r.lock(self._k(key), timeout=self.lease_s, sleep=0.002, thread_local=False)

    def _held(self, key: str, lk: Any, token: str, holder: str):
        lk._edge_token, lk._edge_key = token, key
        with self._guard:
            self._holders[key] = holder
        _RENEWER.add(token, lk)
        return lk

    def acquire(self, key: str, timeout: float, holder: str):
        token = f"{holder}|{uuid.uuid4().hex}"
        lk = self._lock(key)
        if lk.acquire(blocking=False, token=token):            # fast path: free right now
            return self._held(key, lk, token, holder), False
        w = self._w(key)
        pipe = self.r.pipeline()
        pipe.zadd(w, {token: time.time()})
        pipe.expire(w, int(timeout + self.lease_s) + 60)
        pipe.execute()
        try:
            ok = lk.acquire(blocking=True, blocking_timeout=max(0.0, timeout), token=token)
        finally:
            self.r.zrem(w, token)
        return (self._held(key, lk, token, holder) if ok else None), True

    def try_acquire(self, key: str, holder: str):
        token = f"{holder}|{uuid.uuid4().hex}"
        if not self._try_script(keys=[self._k(key), self._w(key)], args=[token, int(self.lease_s * 1000)]):
            return None
        lk = self._lock(key)
        lk.local.token = token.encode()     # now a normal redis-py Lock we own (release / reacquire work)
        return self._held(key, lk, token, holder)

    def release(self, lk: Any) -> bool:
        _RENEWER.remove(lk._edge_token)
        with self._guard:
            self._holders.pop(lk._edge_key, None)
        try:
            lk.release()
            return True
        except Exception:      # LockNotOwnedError: the lease ran out while we held it
            self.lease_lost += 1
            return False

    def in_use(self, key: str) -> bool:
        pipe = self.r.pipeline()
        pipe.exists(self._k(key))
        pipe.zcard(self._w(key))
        busy, waiting = pipe.execute()
        return bool(busy) or waiting > 0

    def forget(self, key: str) -> bool:
        if self.in_use(key):
            return False
        with self._guard:
            self._holders.pop(key, None)
        return True

    def state(self, key: str) -> Dict[str, Any]:
        now = time.time()
        w = self._w(key)
        pipe = self.r.pipeline()
        pipe.zremrangebyscore(w, "-inf", now - (self.timeout_s + self.lease_s))   # waiters of crashed workers
        pipe.exists(self._k(key))
        pipe.zcard(w)
        pipe.zrange(w, 0, 0, withscores=True)
        _, busy, waiting, oldest = pipe.execute()
        with self._guard:
            holder = self._holders.get(key)
        return {"busy": bool(busy), "waiting": int(waiting),
                "oldest_wait_ms": round((now - oldest[0][1]) * 1000, 1) if oldest else 0.0,
                "holder": holder or ("another worker" if busy else None)}


class AgentLockRegistry:
    def __init__(self, timeout_s: float = 120.0, enabled: bool = True, redis: Any = DEFAULT,
                 namespace: str = "agent", prefix: str = "edge_si", lease_s: float = 60.0):
        self.timeout_s = timeout_s
        self.enabled = enabled
        r = resolve(redis)
        self.backend = (_RedisBackend(r, namespace, prefix, lease_s, timeout_s) if r is not None
                        else _LocalBackend())
        self.redis = r
        self._stats: Dict[str, Dict[str, float]] = {}
        self._guard = threading.Lock()

    def describe(self) -> str:
        return describe(self.redis) if self.backend.kind == "redis" else "in-process FairLock"

    def _row(self, key: str) -> Dict[str, float]:
        """Caller holds _guard."""
        s = self._stats.get(key)
        if s is None:
            s = self._stats[key] = {"acquisitions": 0, "contended": 0, "total_wait_ms": 0.0, "max_wait_ms": 0.0,
                                    "last_wait_ms": 0.0, "timeouts": 0, "total_hold_ms": 0.0}
        return s

    @contextmanager
    def hold(self, agent_id: str, request_id: str = "", holder: str = "",
             timeout: Optional[float] = None) -> Iterator[float]:
        """Yields the time (ms) this request waited for the agent."""
        if not self.enabled:
            yield 0.0
            return
        t0 = time.perf_counter()
        handle, contended = self.backend.acquire(agent_id, self.timeout_s if timeout is None else timeout,
                                                 f"{holder}:{request_id}")
        if handle is None:
            with self._guard:
                self._row(agent_id)["timeouts"] += 1
            raise AgentBusy(agent_id, time.perf_counter() - t0)
        waited = (time.perf_counter() - t0) * 1000
        with self._guard:
            s = self._row(agent_id)
            s["acquisitions"] += 1
            s["contended"] += int(contended)
            s["total_wait_ms"] += waited
            s["max_wait_ms"] = max(s["max_wait_ms"], waited)
            s["last_wait_ms"] = waited
        t_hold = time.perf_counter()
        try:
            yield round(waited, 2)
        finally:
            with self._guard:
                if agent_id in self._stats:
                    self._stats[agent_id]["total_hold_ms"] += (time.perf_counter() - t_hold) * 1000
            self.backend.release(handle)

    @contextmanager
    def try_hold(self, key: str, holder: str = "") -> Iterator[bool]:
        """Non-blocking: yields True with the lock held, or False at once if someone holds or waits for it.
        Background agents use this so they never queue behind (or in front of) a live request."""
        if not self.enabled:
            yield True
            return
        handle = self.backend.try_acquire(key, holder)
        if handle is None:
            yield False
            return
        with self._guard:
            self._row(key)
        try:
            yield True
        finally:
            self.backend.release(handle)

    def in_use(self, key: str) -> bool:
        """True while a request (in any worker) holds or waits for this key."""
        return self.backend.in_use(key)

    def discard(self, key: str) -> bool:
        """Forget an idle key (e.g. an evicted session). A key in use is never removed."""
        if not self.backend.forget(key):
            return False
        with self._guard:
            self._stats.pop(key, None)
        return True

    def count(self) -> int:
        """How many keys this registry tracks right now. (Deliberately not __len__: an empty registry must stay
        truthy, because callers write `agent_locks or AgentLockRegistry(enabled=False)`.)"""
        with self._guard:
            return len(self._stats)

    def load(self, key: str) -> Dict[str, Any]:
        """Live load of one lock (AD Verse MiniZenith): busy?, queue length, how long the oldest waiter has waited.
        With Redis this is the view across ALL workers."""
        st = self.backend.state(key)
        return {"busy": st["busy"], "waiting": st["waiting"], "oldest_wait_ms": st["oldest_wait_ms"]}

    def summary(self) -> Dict[str, Dict[str, Any]]:
        with self._guard:
            rows = {k: dict(v) for k, v in self._stats.items()}
        out = {}
        for aid, s in rows.items():
            st = self.backend.state(aid)
            n = s["acquisitions"] or 1
            out[aid] = {
                "acquisitions": int(s["acquisitions"]),
                "had_to_wait": int(s["contended"]),
                "avg_wait_ms": round(s["total_wait_ms"] / n, 2),
                "max_wait_ms": round(s["max_wait_ms"], 2),
                "last_wait_ms": round(s["last_wait_ms"], 2),
                "avg_hold_ms": round(s["total_hold_ms"] / n, 2),
                "timeouts": int(s["timeouts"]),
                "busy_now": st["busy"],
                "held_by": st["holder"],
                "waiting_now": st["waiting"],
            }
        return out
