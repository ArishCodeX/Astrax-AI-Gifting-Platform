"""
Load monitor + traffic middleware.

TrafficMonitor keeps live numbers for /v1/system/load: active requests,
requests per minute, latency (avg, p50, p95, p99) over a rolling window,
status codes and lane counts.

TrafficMiddleware (ASGI) wraps every HTTP request:
  * counts it as active while it runs and records its latency
  * puts heavy endpoints other than /v1/chat (tools, route) through the
    TrafficGate, adding an X-Edge-Lane header (standard / slow) or returning
    503 + Retry-After when the gate sheds load
  * /v1/chat manages its own lanes (fast lane must skip the gate), see server.py
"""
from __future__ import annotations

import json
import threading
import time
from collections import Counter, deque
from typing import Any, Deque, Dict, Tuple

from .gate import Overloaded, TrafficGate

GATED_PREFIXES = ("/v1/tools/", "/v1/route")


class TrafficMonitor:
    def __init__(self, window: int = 1000):
        self._lat: Deque[Tuple[float, float, str]] = deque(maxlen=window)  # (ts, ms, path)
        self._lock = threading.Lock()
        self.active = 0
        self.peak_active = 0
        self.total = 0
        self.status = Counter()
        self.lanes = Counter()
        self.started = time.time()

    def begin(self) -> None:
        with self._lock:
            self.active += 1
            self.total += 1
            self.peak_active = max(self.peak_active, self.active)

    def end(self, path: str, ms: float, status: int) -> None:
        with self._lock:
            self.active -= 1
            self._lat.append((time.time(), ms, path))
            self.status[str(status)[0] + "xx"] += 1

    def lane(self, name: str) -> None:
        with self._lock:
            self.lanes[name] += 1

    @staticmethod
    def _pct(sorted_vals, p: float) -> float:
        if not sorted_vals:
            return 0.0
        k = min(len(sorted_vals) - 1, max(0, int(round(p / 100 * (len(sorted_vals) - 1)))))
        return round(sorted_vals[k], 2)

    def summary(self, path_prefix: str = "") -> Dict[str, Any]:
        with self._lock:
            rows = [r for r in self._lat if r[2].startswith(path_prefix)]
            now = time.time()
            last_min = [r for r in rows if now - r[0] <= 60]
            vals = sorted(r[1] for r in rows)
            return {
                "active_requests": self.active,
                "peak_active_requests": self.peak_active,
                "total_requests": self.total,
                "requests_last_minute": len(last_min),
                "latency_ms": {
                    "avg": round(sum(vals) / len(vals), 2) if vals else 0.0,
                    "p50": self._pct(vals, 50), "p95": self._pct(vals, 95), "p99": self._pct(vals, 99),
                    "window": len(vals),
                },
                "status_codes": dict(self.status),
                "lanes": dict(self.lanes),
                "uptime_s": round(now - self.started, 1),
            }


class TrafficMiddleware:
    def __init__(self, app, engine_provider):
        self.app = app
        self.engine_provider = engine_provider  # callable -> EdgeSIEngine (created lazily)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        t0 = time.perf_counter()
        status_holder = {"code": 500}
        engine = self.engine_provider()
        monitor: TrafficMonitor = engine.monitor
        monitor.begin()

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status_holder["code"] = message["status"]
            await send(message)

        try:
            if path.startswith(GATED_PREFIXES) and scope.get("method") == "POST":
                gate: TrafficGate = engine.gate
                try:
                    async with gate.slot() as lane:
                        monitor.lane(lane)

                        async def send_with_lane(message):
                            if message["type"] == "http.response.start":
                                message.setdefault("headers", []).append((b"x-edge-lane", lane.encode()))
                            await send_wrapper(message)

                        await self.app(scope, receive, send_with_lane)
                except Overloaded as exc:
                    monitor.lane("shed")
                    await _send_json(send_wrapper, 503, {"detail": str(exc)},
                                     [(b"retry-after", str(exc.retry_after).encode()), (b"x-edge-lane", b"shed")])
            else:
                await self.app(scope, receive, send_wrapper)
        finally:
            monitor.end(path, (time.perf_counter() - t0) * 1000, status_holder["code"])


async def _send_json(send, status: int, body: Dict[str, Any], headers) -> None:
    raw = json.dumps(body).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode())] + headers})
    await send({"type": "http.response.body", "body": raw})
