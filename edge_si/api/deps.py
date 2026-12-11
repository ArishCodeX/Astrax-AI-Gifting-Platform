"""FastAPI security dependencies: who is calling, and are they allowed to?"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request
from fastapi.security import OAuth2PasswordBearer

from ..engine import EdgeSIEngine, get_engine
from ..security.auth import AuthError

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/v1/auth/token", auto_error=False)


@dataclass
class Principal:
    username: str
    role: str
    jti: str = ""

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def current_user(request: Request, token: str = Depends(oauth2_scheme),
                 engine: EdgeSIEngine = Depends(get_engine)) -> Principal:
    if not engine.cfg.auth_enabled:
        return Principal("local-dev", "admin")
    if not token:
        raise HTTPException(401, "not authenticated", headers={"WWW-Authenticate": "Bearer"})
    try:
        claims = engine.auth.tokens.decode(token)
    except AuthError as exc:
        engine.security_event("invalid_token", {"reason": str(exc), "ip": client_ip(request),
                                                "path": request.url.path}, verdict="BLOCKED")
        raise HTTPException(exc.status, str(exc), headers={"WWW-Authenticate": "Bearer"})
    user = engine.users.get(claims["sub"])
    if user is None or user.disabled:
        raise HTTPException(401, "account disabled or removed", headers={"WWW-Authenticate": "Bearer"})
    return Principal(user.username, user.role, claims["jti"])


def require_admin(request: Request, user: Principal = Depends(current_user),
                  engine: EdgeSIEngine = Depends(get_engine)) -> Principal:
    if not user.is_admin:
        engine.security_event("forbidden", {"path": request.url.path, "role": user.role, "ip": client_ip(request)},
                              user_id=user.username, verdict="BLOCKED")
        raise HTTPException(403, "admin role required")
    return user


def require_buyer(user: Principal = Depends(current_user)) -> Principal:
    """Buyers and admins (admins can do everything a buyer can)."""
    if user.role not in ("buyer", "admin"):
        raise HTTPException(403, "buyer role required")
    return user


def rate_limited(request: Request, user: Principal = Depends(require_buyer),
                 engine: EdgeSIEngine = Depends(get_engine)) -> Principal:
    allowed, retry = engine.rate_limiter.check(user.username)
    if not allowed:
        engine.security_event("rate_limit", {"path": request.url.path, "ip": client_ip(request),
                                             "limit_per_minute": engine.cfg.rate_limit_per_minute},
                              user_id=user.username, verdict="BLOCKED")
        raise HTTPException(429, f"rate limit exceeded; retry in {retry}s", headers={"Retry-After": str(int(retry) + 1)})
    return user
