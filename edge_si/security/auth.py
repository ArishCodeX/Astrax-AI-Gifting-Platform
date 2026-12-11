"""
Authentication + authorization.

  * Users live in edge_si_data/users.json. Passwords are hashed with
    PBKDF2-HMAC-SHA256 (stdlib, 260k iterations, per-user salt).
  * Two roles: "admin" (founder / operators: ledger, security logs, cache,
    agents) and "buyer" (B2B customers: chat, products, tools).
  * Login returns a short-lived HS256 JWT (PyJWT) with sub, role, iat, exp,
    jti, iss. The signing secret comes from EDGE_SI_JWT_SECRET, or is
    generated once and stored in edge_si_data/.jwt_secret.
  * First start: an "admin" account is created with EDGE_SI_ADMIN_PASSWORD,
    or a random password printed once to the server console.
  * LoginThrottle locks a username for 15 min after 5 failed logins
    (brute-force defense); every failure is a security event in the ledger.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

import jwt

ROLES = ("admin", "buyer")
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.@-]{3,64}$")
PBKDF2_ITERATIONS = 260_000
ISSUER = "edge-si"


class AuthError(Exception):
    def __init__(self, message: str, status: int = 401):
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ passwords
def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, dk_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(dk.hex(), dk_hex)
    except (ValueError, TypeError):
        return False


def check_password_strength(password: str) -> None:
    if len(password) < 8 or not re.search(r"[A-Za-z]", password) or not re.search(r"\d", password):
        raise AuthError("password must be at least 8 characters and contain letters and digits", 400)


# ---------------------------------------------------------------------- users
@dataclass
class User:
    username: str
    role: str
    password_hash: str
    company: str = ""
    created_at: float = 0.0
    disabled: bool = False

    def public(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("password_hash")
        return d


class UserStore:
    def __init__(self, path: Optional[Path]):
        self.path = Path(path) if path else None
        self._users: Dict[str, User] = {}
        self._lock = threading.Lock()
        if self.path and self.path.exists():
            for row in json.loads(self.path.read_text(encoding="utf-8")):
                self._users[row["username"].lower()] = User(**row)

    def _save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(u) for u in self._users.values()], indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def get(self, username: str) -> Optional[User]:
        return self._users.get(username.lower())

    def create(self, username: str, password: str, role: str = "buyer", company: str = "") -> User:
        if role not in ROLES:
            raise AuthError(f"role must be one of {ROLES}", 400)
        if not USERNAME_RE.match(username):
            raise AuthError("username must be 3-64 chars: letters, digits, _ . @ -", 400)
        check_password_strength(password)
        with self._lock:
            if username.lower() in self._users:
                raise AuthError("username already exists", 409)
            u = User(username, role, hash_password(password), company[:120], time.time())
            self._users[username.lower()] = u
            self._save()
            return u

    def set_disabled(self, username: str, disabled: bool) -> bool:
        with self._lock:
            u = self.get(username)
            if not u:
                return False
            u.disabled = disabled
            self._save()
            return True

    def all(self) -> List[User]:
        return list(self._users.values())

    def ensure_admin(self, password: Optional[str]) -> Optional[str]:
        """Create the first admin. Returns the generated password if one was generated."""
        if any(u.role == "admin" for u in self._users.values()):
            return None
        generated = None
        if not password:
            password = generated = secrets.token_urlsafe(12) + "9a"
        self.create("admin", password, "admin", "Edge SI")
        return generated


# --------------------------------------------------------------------- tokens
class TokenService:
    def __init__(self, secret: str, ttl_minutes: int = 120):
        if len(secret) < 32:
            raise ValueError("JWT secret must be at least 32 characters")
        self.secret = secret
        self.ttl = ttl_minutes * 60
        self._revoked: set = set()

    @staticmethod
    def load_or_create_secret(data_dir: Optional[Path]) -> str:
        env = os.getenv("EDGE_SI_JWT_SECRET")
        if env:
            return env
        if data_dir is None:
            return secrets.token_urlsafe(48)
        p = Path(data_dir) / ".jwt_secret"
        if p.exists():
            return p.read_text(encoding="utf-8").strip()
        p.parent.mkdir(parents=True, exist_ok=True)
        s = secrets.token_urlsafe(48)
        p.write_text(s, encoding="utf-8")
        return s

    def issue(self, user: User) -> Dict[str, Any]:
        now = int(time.time())
        claims = {"sub": user.username, "role": user.role, "iat": now, "nbf": now, "exp": now + self.ttl,
                  "jti": uuid.uuid4().hex, "iss": ISSUER}
        return {"access_token": jwt.encode(claims, self.secret, algorithm="HS256"), "token_type": "bearer",
                "expires_in": self.ttl, "role": user.role}

    def decode(self, token: str) -> Dict[str, Any]:
        try:
            claims = jwt.decode(token, self.secret, algorithms=["HS256"], issuer=ISSUER,
                                options={"require": ["sub", "role", "exp", "iat", "jti"]})
        except jwt.ExpiredSignatureError:
            raise AuthError("token expired")
        except jwt.InvalidTokenError as exc:
            raise AuthError(f"invalid token: {exc}")
        if claims["jti"] in self._revoked:
            raise AuthError("token revoked")
        if claims.get("role") not in ROLES:
            raise AuthError("invalid role in token")
        return claims

    def revoke(self, jti: str) -> None:
        self._revoked.add(jti)


# ------------------------------------------------------------- login throttle
class LoginThrottle:
    def __init__(self, max_failures: int = 5, window_s: int = 900):
        self.max_failures = max_failures
        self.window = window_s
        self._fails: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key: str) -> Deque[float]:
        q = self._fails[key]
        cutoff = time.time() - self.window
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def locked(self, username: str) -> bool:
        with self._lock:
            return len(self._prune(username.lower())) >= self.max_failures

    def fail(self, username: str) -> int:
        with self._lock:
            q = self._prune(username.lower())
            q.append(time.time())
            return len(q)

    def success(self, username: str) -> None:
        with self._lock:
            self._fails.pop(username.lower(), None)


class AuthService:
    def __init__(self, users: UserStore, tokens: TokenService, throttle: Optional[LoginThrottle] = None):
        self.users = users
        self.tokens = tokens
        self.throttle = throttle or LoginThrottle()

    def login(self, username: str, password: str) -> Dict[str, Any]:
        if self.throttle.locked(username):
            raise AuthError("too many failed logins; try again in 15 minutes", 429)
        u = self.users.get(username)
        # always run the hash check, even for unknown users, so timing does not reveal valid usernames
        ok = verify_password(password, u.password_hash if u else hash_password("dummy-password-1"))
        if not (u and ok) or u.disabled:
            self.throttle.fail(username)
            raise AuthError("invalid username or password")
        self.throttle.success(username)
        return self.tokens.issue(u)
