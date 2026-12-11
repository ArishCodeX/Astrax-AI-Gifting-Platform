"""
Sliding-window rate limiting in Redis (P1 Phase 2), shared by every worker.

One sorted set per key: member = a unique hit id, score = the hit's timestamp.

    ZREMRANGEBYSCORE key -inf now-window     forget hits that left the window
    ZADD key {hit: now}                      count this one (optimistically)
    ZCARD key                                hits in the window, this one included
    ZRANGE key 0 0 WITHSCORES                the oldest (for Retry-After)
    EXPIRE key window+1                      idle keys clean themselves up

all in one MULTI/EXEC. Over the limit -> ZREM our hit and refuse. Two workers racing for the last slot both
see the higher count and both refuse, so the limit is never exceeded (it can only under-admit, by one).

Without Redis (redis=None) the same rule runs on in-process deques.
"""
from __future__ import annotations

import math
import threading
import time
import uuid
from collections import defaultdict, deque
from typing import Any, Deque, Dict, NamedTuple, Optional

from ..infra.redis_client import DEFAULT, resolve


class Hit(NamedTuple):
    allowed: bool
    used: int                 # hits in the window (including this one if allowed)
    oldest: Optional[float]   # timestamp of the oldest hit still in the window


class SlidingWindow:
    def __init__(self, redis: Any = DEFAULT, prefix: str = "edge_si:rl"):
        self.redis = resolve(redis)
        self.prefix = prefix
        self._local: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str, limit: int, window_s: float, now: Optional[float] = None) -> Hit:
        now = time.time() if now is None else now
        if self.redis is None:
            return self._hit_local(key, limit, window_s, now)
        k = f"{self.prefix}:{key}"
        member = f"{now:.6f}:{uuid.uuid4().hex[:10]}"
        pipe = self.redis.pipeline(transaction=True)
        pipe.zremrangebyscore(k, "-inf", now - window_s)
        pipe.zadd(k, {member: now})
        pipe.zcard(k)
        pipe.zrange(k, 0, 0, withscores=True)
        pipe.expire(k, int(math.ceil(window_s)) + 1)
        _, _, count, oldest, _ = pipe.execute()
        first = oldest[0][1] if oldest else now
        if count > limit:
            self.redis.zrem(k, member)
            return Hit(False, int(count) - 1, first)
        return Hit(True, int(count), first)

    def _hit_local(self, key: str, limit: int, window_s: float, now: float) -> Hit:
        with self._lock:
            q = self._local[key]
            while q and q[0] <= now - window_s:
                q.popleft()
            if len(q) >= limit:
                return Hit(False, len(q), q[0])
            q.append(now)
            return Hit(True, len(q), q[0])

    def used(self, key: str, window_s: float, now: Optional[float] = None) -> int:
        now = time.time() if now is None else now
        if self.redis is None:
            with self._lock:
                return sum(1 for t in self._local.get(key, ()) if t > now - window_s)
        return int(self.redis.zcount(f"{self.prefix}:{key}", f"({now - window_s}", "+inf"))
