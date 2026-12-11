"""
SASE - Secure Access Service Edge: who may come in, how fast, and how internal calls are authorised.

  TokenIssuerAgent   short-lived HMAC-SHA256 tokens for every internal call
                     (sub-organizer -> agent, agent -> tool). No token, no call.
  RateLimitArbiter   a trust score per user (0-100) drives that user's rate limit
  FirewallAgent      blocks user ids / IPs: by hand, or automatically after repeated strikes
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from ..infra.redis_client import DEFAULT
from ..security.sliding_window import SlidingWindow
from .base import CyberRequest, Decision, SecurityAgent

TOKEN_PREFIX = "esi1"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class InternalTokenError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# ======================================================== 1. TokenIssuerAgent
class TokenIssuerAgent(SecurityAgent):
    """
    Issues internal tokens:   esi1.<base64url(claims)>.<base64url(HMAC-SHA256(key, "esi1." + claims))>

    claims = {iss, kid, sub (caller), aud (callee), scope, req (request id), iat, exp, jti}

    * short-lived: agent grants live `grant_ttl_s` (default 300 s, one agent run), tool tokens
      `tool_ttl_s` (default 10 s, minted at the moment of the call and single-use)
    * audience-bound: a token for "tool:optimize_hamper" can't be used on "tool:check_stock"
    * key from EDGE_SI_INTERNAL_TOKEN_KEY (>= 32 chars), else a random 256-bit key per process;
      rotate() switches keys and keeps the previous one valid for in-flight tokens
    * the key is stripped from sandbox workers' environment
    """
    name, triangle = "token_issuer", "SASE"
    ISSUER = "edge-si-sase"

    def __init__(self, grant_ttl_s: float = 300.0, tool_ttl_s: float = 10.0, key: Optional[bytes] = None):
        env = os.getenv("EDGE_SI_INTERNAL_TOKEN_KEY", "")
        if key is None and len(env) >= 32:
            key = env.encode()
        self._keys: Dict[str, bytes] = {}
        self._kid = ""
        self._install(key or secrets.token_bytes(32))
        self.grant_ttl_s, self.tool_ttl_s = grant_ttl_s, tool_ttl_s
        self.stats = {"issued": 0, "rotations": 0}
        self._lock = threading.Lock()

    def _install(self, key: bytes) -> None:
        kid = hashlib.sha256(key).hexdigest()[:8]
        self._keys = {k: v for k, v in self._keys.items() if k == self._kid}  # keep only the previous key
        self._keys[kid] = key
        self._kid = kid

    def rotate(self, key: Optional[bytes] = None) -> str:
        with self._lock:
            self._install(key or secrets.token_bytes(32))
            self.stats["rotations"] += 1
            return self._kid

    def key_for(self, kid: str) -> Optional[bytes]:
        return self._keys.get(kid)

    @staticmethod
    def sign(key: bytes, body: str) -> str:
        return _b64(hmac.new(key, f"{TOKEN_PREFIX}.{body}".encode(), hashlib.sha256).digest())

    def issue(self, sub: str, aud: str, scope: str, request_id: str = "-", ttl_s: Optional[float] = None) -> str:
        now = time.time()
        claims = {"iss": self.ISSUER, "kid": self._kid, "sub": sub, "aud": aud, "scope": scope,
                  "req": request_id, "iat": round(now, 3), "exp": round(now + (ttl_s or self.grant_ttl_s), 3),
                  "jti": uuid.uuid4().hex}
        body = _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())
        with self._lock:
            self.stats["issued"] += 1
        return f"{TOKEN_PREFIX}.{body}.{self.sign(self._keys[self._kid], body)}"

    def status(self) -> Dict[str, Any]:
        return {"kid": self._kid, "keys_valid": len(self._keys), "grant_ttl_s": self.grant_ttl_s,
                "tool_ttl_s": self.tool_ttl_s, **self.stats}


# ========================================================= 8. RateLimitArbiter
class RateLimitArbiter(SecurityAgent):
    """
    Trust score 0-100 per user (new users start at `baseline`, admins are always 100).
    Other agents' verdicts move it: BLOCK -25, FLAG -8, a clean request +1; it drifts back
    to the baseline by `recover_per_min` points a minute. The score picks the limit:

        trust >= 80: 1.5x the base limit    50-79: base    25-49: a third    < 25: 2 per minute

    P1 Phase 2: both the per-user request window (Redis sorted set, ZADD + ZREMRANGEBYSCORE) and the trust
    scores (Redis hash) live in Redis, so a user's limit and trust are the same on every worker.
    Without Redis (redis=None) they stay in process.
    """
    name, triangle = "rate_limit_arbiter", "SASE"

    def __init__(self, base_per_minute: int = 30, baseline: float = 70.0, recover_per_min: float = 1.0,
                 redis: Any = DEFAULT, prefix: str = "edge_si"):
        self.base, self.baseline, self.recover_per_min = base_per_minute, baseline, recover_per_min
        self.window = SlidingWindow(redis, f"{prefix}:rl:arbiter")
        self.redis = self.window.redis
        self._trust_key = f"{prefix}:trust"
        self._trust: Dict[str, Tuple[float, float]] = {}            # fallback: user -> (score, last update)
        self._lock = threading.Lock()

    def _get_trust(self, user: str) -> Tuple[float, float]:
        if self.redis is not None:
            raw = self.redis.hget(self._trust_key, user)
            if raw is None:
                return self.baseline, time.time()
            score, t = raw.decode().split("|")
            return float(score), float(t)
        with self._lock:
            return self._trust.get(user, (self.baseline, time.time()))

    def _set_trust(self, user: str, score: float) -> None:
        if self.redis is not None:
            self.redis.hset(self._trust_key, user, f"{score}|{time.time()}")
            return
        with self._lock:
            self._trust[user] = (score, time.time())

    def trust(self, user: str, role: str = "buyer") -> float:
        if role == "admin":
            return 100.0
        score, t = self._get_trust(user)
        mins = (time.time() - t) / 60
        if score < self.baseline:
            score = min(self.baseline, score + mins * self.recover_per_min)
        return round(score, 1)

    def adjust(self, user: str, delta: float, role: str = "buyer") -> float:
        if role == "admin":
            return 100.0
        score = max(0.0, min(100.0, self.trust(user) + delta))
        self._set_trust(user, score)
        return round(score, 1)

    def limit_for(self, trust: float) -> int:
        if trust >= 80:
            return int(self.base * 1.5)
        if trust >= 50:
            return self.base
        if trust >= 25:
            return max(2, self.base // 3)
        return 2

    def inspect(self, req: CyberRequest) -> Decision:
        trust = self.trust(req.user_id, req.role)
        if req.is_admin:
            return self.decide("ALLOW", "admin: trusted operator", trust=trust)
        limit = self.limit_for(trust)
        now = time.time()
        h = self.window.hit(req.user_id, limit, 60.0, now)     # Redis sliding window (all workers)
        if not h.allowed:
            retry = int(60 - (now - (h.oldest or now))) + 1
            return self.decide("BLOCK", f"trust {trust:.0f} allows {limit} requests a minute", 429,
                               trust=trust, limit=limit, retry_after=retry)
        return self.decide("ALLOW", f"{h.used}/{limit} this minute", trust=trust, limit=limit)

    def feedback(self, req: CyberRequest, verdicts: List[str]) -> float:
        delta = -25 if "BLOCK" in verdicts else (-8 if "FLAG" in verdicts else 1)
        return self.adjust(req.user_id, delta, req.role)

    def status(self) -> Dict[str, Any]:
        if self.redis is not None:
            users = [u.decode() for u in self.redis.hkeys(self._trust_key)]
        else:
            with self._lock:
                users = list(self._trust)
        return {"base_per_minute": self.base, "baseline": self.baseline,
                "backend": "redis" if self.redis is not None else "in-process",
                "trust": {u: self.trust(u) for u in users}}


# ============================================================ 9. FirewallAgent
class FirewallAgent(SecurityAgent):
    """
    Blocks user ids and IPs. Manual blocks come from admins. Automatic blocks: a user who
    collects `max_strikes` strikes within `window_s` is blocked for `block_s`. A strike is a
    request the security layer blocked, or a request whose CRAG checks failed because of the
    request itself (impossible budgets, invented product ids) - repeated, that is probing.
    Agent-caused CRAG failures are the DevOpsAgent's job, never the user's fault.
    Admins are never auto-blocked.
    """
    name, triangle = "firewall", "SASE"

    def __init__(self, max_strikes: int = 5, window_s: float = 600.0, block_s: float = 900.0):
        self.max_strikes, self.window_s, self.block_s = max_strikes, window_s, block_s
        self._blocks: Dict[str, Dict[str, Any]] = {}          # "user:x" / "ip:1.2.3.4" -> {until, reason, by}
        self._strikes: Dict[str, Deque[Tuple[float, str]]] = defaultdict(deque)
        self._lock = threading.Lock()

    def block(self, kind: str, value: str, seconds: Optional[float], reason: str, by: str) -> Dict[str, Any]:
        entry = {"until": time.time() + seconds if seconds else None, "reason": reason[:200], "by": by,
                 "since": time.time()}
        with self._lock:
            self._blocks[f"{kind}:{value}"] = entry
        return {"target": f"{kind}:{value}", **entry}

    def unblock(self, kind: str, value: str) -> bool:
        with self._lock:
            self._strikes.pop(value, None)
            return self._blocks.pop(f"{kind}:{value}", None) is not None

    def _active(self, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            b = self._blocks.get(key)
            if b and b["until"] is not None and b["until"] < time.time():
                self._blocks.pop(key, None)
                return None
            return b

    def inspect(self, req: CyberRequest) -> Decision:
        for key in (f"user:{req.user_id}", f"ip:{req.ip}"):
            b = self._active(key)
            if b:
                left = int(b["until"] - time.time()) if b["until"] else None
                return self.decide("BLOCK", f"{key} is blocked: {b['reason']}", 403, target=key,
                                   seconds_left=left, by=b["by"])
        return self.decide("ALLOW", "not on the blocklist")

    def strike(self, req: CyberRequest, why: str) -> Optional[Dict[str, Any]]:
        if req.is_admin:
            return None
        now = time.time()
        with self._lock:
            q = self._strikes[req.user_id]
            q.append((now, why))
            while q and now - q[0][0] > self.window_s:
                q.popleft()
            n = len(q)
            reasons = [w for _, w in q]
        if n >= self.max_strikes:
            with self._lock:
                self._strikes.pop(req.user_id, None)
            return self.block("user", req.user_id, self.block_s,
                              f"{n} strikes in {int(self.window_s / 60)} min: {sorted(set(reasons))}", "firewall")
        return None

    def status(self) -> Dict[str, Any]:
        with self._lock:
            keys = list(self._blocks)
            strikes = {u: len(q) for u, q in self._strikes.items() if q}
        return {"blocked": {k: self._active(k) for k in keys if self._active(k)}, "strikes": strikes,
                "max_strikes": self.max_strikes, "window_s": self.window_s, "block_s": self.block_s}
