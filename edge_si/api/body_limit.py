"""
Request body size limits (P0 audit fix: "a 200 MB body peaked at 1.2 GB of RAM before the 422").

A pure ASGI middleware, mounted outermost, so it runs before anything reads the body:

  * Content-Length present  -> checked BEFORE a single body byte is read. Over the limit: 413.
                               Not a valid non-negative integer: 400.
  * no Content-Length        -> (chunked upload) the body is read in its chunks while counting; the
                               moment it passes the limit the request is answered 413 and the app is
                               never called. Memory used is at most the limit itself.

Limits are by path, from config (env vars in brackets):
  /v1/chat         64 KB   (EDGE_SI_MAX_BODY_CHAT)
  /v1/csv...        5 MB   (EDGE_SI_MAX_BODY_UPLOAD; prefix rule, for CSV upload endpoints)
  everything else   1 MB   (EDGE_SI_MAX_BODY_DEFAULT)
"""
from __future__ import annotations

import json
from typing import Callable, List, Optional, Tuple

_SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"), (b"cache-control", b"no-store"),
]
_BODY_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class BodyLimits:
    """Exact paths, then path prefixes (longest first), then the default."""

    def __init__(self, exact: dict, prefixes: dict, default: int):
        self.exact = dict(exact)
        self.prefixes: List[Tuple[str, int]] = sorted(prefixes.items(), key=lambda kv: -len(kv[0]))
        self.default = int(default)

    @classmethod
    def from_config(cls, cfg) -> "BodyLimits":
        return cls(exact={"/v1/chat": cfg.max_body_chat},
                   prefixes={"/v1/csv": cfg.max_body_upload},
                   default=cfg.max_body_default)

    def for_path(self, path: str) -> int:
        path = path.rstrip("/") or "/"
        if path in self.exact:
            return int(self.exact[path])
        for prefix, limit in self.prefixes:
            if path == prefix or path.startswith(prefix + "/"):
                return int(limit)
        return self.default


class BodySizeLimitMiddleware:
    def __init__(self, app, limits: Callable[[], BodyLimits]):
        self.app = app
        self._limits = limits      # callable, so the engine config is read lazily (and tests can swap it)
        self.rejected = {"too_large_declared": 0, "too_large_streamed": 0, "bad_length": 0}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = self._limits().for_path(scope.get("path", "/"))
        declared: Optional[bytes] = None
        chunked = False
        for k, v in scope.get("headers") or []:
            if k == b"content-length":
                declared = v
            elif k == b"transfer-encoding" and b"chunked" in v.lower():
                chunked = True

        if declared is not None:   # 1) the header, before the body is touched
            try:
                n = int(declared)
                if n < 0:
                    raise ValueError
            except ValueError:
                self.rejected["bad_length"] += 1
                return await _reply(send, 400, {"detail": "invalid Content-Length header"})
            if n > limit:
                self.rejected["too_large_declared"] += 1
                return await _reply(send, 413, _too_large(scope, limit, n))
            return await self.app(scope, receive, send)

        if not chunked and scope.get("method", "GET").upper() not in _BODY_METHODS:
            return await self.app(scope, receive, send)

        # 2) no Content-Length: count the chunks as they arrive, stop at the limit
        chunks, size = [], 0
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            body = msg.get("body", b"")
            size += len(body)
            if size > limit:
                self.rejected["too_large_streamed"] += 1
                return await _reply(send, 413, _too_large(scope, limit, None))
            if body:
                chunks.append(body)
            if not msg.get("more_body", False):
                break
        buffered = b"".join(chunks)
        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": buffered, "more_body": False}
            return await receive()   # later calls: wait for http.disconnect as usual

        return await self.app(scope, replay, send)


def _too_large(scope, limit: int, declared: Optional[int]) -> dict:
    d = {"error": "payload too large", "path": scope.get("path"), "limit_bytes": limit}
    if declared is not None:
        d["content_length"] = declared
    return {"detail": d}


async def _reply(send, status: int, payload: dict) -> None:
    body = json.dumps(payload).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
               (b"connection", b"close"), *_SECURITY_HEADERS]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})
