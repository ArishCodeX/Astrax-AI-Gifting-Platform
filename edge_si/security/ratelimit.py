"""Sliding-window rate limiter (Antibot's defense against bot floods / scripted abuse).

P1 Phase 2: the window lives in Redis (ZADD / ZREMRANGEBYSCORE, see sliding_window.py), so the limit is
per user across ALL workers, not per process. Without Redis it falls back to in-process deques."""
from __future__ import annotations

from typing import Any, Tuple

from ..infra.redis_client import DEFAULT
from .sliding_window import SlidingWindow


class RateLimiter:
    def __init__(self, max_requests: int = 30, window_s: float = 60.0, redis: Any = DEFAULT,
                 prefix: str = "edge_si"):
        self.max_requests = max_requests
        self.window = window_s
        self.window_store = SlidingWindow(redis, f"{prefix}:rl:api")

    def check(self, key: str) -> Tuple[bool, float]:
        """Returns (allowed, retry_after_seconds) and records the hit if allowed."""
        import time
        now = time.time()
        h = self.window_store.hit(key, self.max_requests, self.window, now)
        if not h.allowed:
            return False, round((h.oldest or now) + self.window - now, 1)
        return True, 0.0
