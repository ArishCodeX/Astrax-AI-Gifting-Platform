"""
Redis connection for distributed locks and rate limits (P1 Phase 2).

    make_redis("redis://redis:6379/0")   -> a real redis-py client (production, docker-compose)
    make_redis("")                       -> fakeredis in this process (tests / single-process dev; same API,
                                            Lua included, so the exact redis-py lock code paths run in CI)
    make_redis("", allow_fake=False)     -> None: callers fall back to their in-process implementation

Each make_redis("") call gets its OWN fake server, so two engines in one test run never share locks.
"""
from __future__ import annotations

from typing import Any, Optional

DEFAULT = object()     # sentinel: "make your own" (a private fakeredis), as opposed to None = "no Redis"


def make_redis(url: str = "", *, allow_fake: bool = True) -> Optional[Any]:
    if url:
        import redis
        return redis.Redis.from_url(url, socket_timeout=5, socket_connect_timeout=5, health_check_interval=30)
    if allow_fake:
        try:
            import fakeredis
        except ImportError:   # pragma: no cover - fakeredis is in requirements; plain in-process fallback
            return None
        return fakeredis.FakeRedis(server=fakeredis.FakeServer())
    return None


def resolve(redis: Any) -> Optional[Any]:
    """DEFAULT -> a private fakeredis (or None if it is not installed); anything else unchanged."""
    return make_redis("") if redis is DEFAULT else redis


def describe(r: Any) -> str:
    if r is None:
        return "in-process"
    if type(r).__module__.startswith("fakeredis"):
        return "fakeredis (in process)"
    kw = getattr(getattr(r, "connection_pool", None), "connection_kwargs", {}) or {}
    return f"redis://{kw.get('host', '?')}:{kw.get('port', 6379)}/{kw.get('db', 0)}"
