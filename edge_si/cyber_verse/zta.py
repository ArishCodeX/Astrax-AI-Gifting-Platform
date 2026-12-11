"""
ZTA - Zero Trust Architecture: never trust, always verify, give away nothing.

  AuthAgent           re-verifies every caller at the edge (deny by default) and verifies every
                      internal token: signature, key id, expiry, audience, scope, single use
  PIIRedactor         strips emails, phone numbers, Aadhaar, PAN, cards, UPI ids and names
                      from prompts before they reach any LLM, cache or ledger
  DataLossPrevention  stops answers from carrying ledger hashes, tokens, secrets or system prompts
"""
from __future__ import annotations

import hmac
import json
import os
import re
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .base import CyberRequest, Decision, SecurityAgent
from .sase import TOKEN_PREFIX, InternalTokenError, TokenIssuerAgent, _unb64


# ================================================================ 1. AuthAgent
class AuthAgent(SecurityAgent):
    name, triangle = "auth", "ZTA"
    # deny by default: a path not listed here is refused at the edge
    POLICY = {"/v1/chat": ("buyer", "admin")}
    LEEWAY_S = 2.0

    def __init__(self, issuer: TokenIssuerAgent):
        self.issuer = issuer
        self._used: Dict[str, float] = {}       # jti -> exp, for single-use tokens
        self._lock = threading.Lock()
        self.stats = {"verified": 0, "denied": 0}
        self.denials: Dict[str, int] = {}

    def inspect(self, req: CyberRequest) -> Decision:
        if not req.authenticated:
            return self.decide("BLOCK", "no verified identity", 401)
        allowed = self.POLICY.get(req.path)
        if allowed is None:
            return self.decide("BLOCK", f"{req.path} is not exposed through the security mesh", 403)
        if req.role not in allowed:
            return self.decide("BLOCK", f"role '{req.role}' may not use {req.path}", 403)
        return self.decide("ALLOW", f"{req.role} verified for {req.path}", role=req.role)

    def verify(self, token: Optional[str], aud: str, scope: str, consume: bool = False) -> Dict[str, Any]:
        try:
            claims = self._verify(token, aud, scope, consume)
            self.stats["verified"] += 1
            return claims
        except InternalTokenError as exc:
            self.stats["denied"] += 1
            self.denials[exc.reason.split(":")[0]] = self.denials.get(exc.reason.split(":")[0], 0) + 1
            raise

    def _verify(self, token, aud, scope, consume):
        if not token or not isinstance(token, str):
            raise InternalTokenError("missing token")
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
            raise InternalTokenError("malformed token")
        try:
            claims = json.loads(_unb64(parts[1]))
        except Exception:
            raise InternalTokenError("malformed token") from None
        key = self.issuer.key_for(str(claims.get("kid", "")))
        if key is None:
            raise InternalTokenError("unknown signing key")
        if not hmac.compare_digest(TokenIssuerAgent.sign(key, parts[1]), parts[2]):
            raise InternalTokenError("bad signature")
        now = time.time()
        if claims.get("iss") != TokenIssuerAgent.ISSUER:
            raise InternalTokenError("wrong issuer")
        if float(claims.get("exp", 0)) + self.LEEWAY_S < now:
            raise InternalTokenError("expired token")
        if float(claims.get("iat", 0)) - self.LEEWAY_S > now:
            raise InternalTokenError("token from the future")
        if claims.get("aud") != aud:
            raise InternalTokenError(f"wrong audience: token is for {claims.get('aud')}, not {aud}")
        if claims.get("scope") != scope:
            raise InternalTokenError(f"wrong scope: {claims.get('scope')}")
        if consume:
            with self._lock:
                for j, exp in list(self._used.items()):
                    if exp + self.LEEWAY_S < now:
                        self._used.pop(j, None)
                if claims["jti"] in self._used:
                    raise InternalTokenError("replayed token")
                self._used[claims["jti"]] = float(claims["exp"])
        return claims

    def status(self) -> Dict[str, Any]:
        return {**self.stats, "denials_by_reason": dict(self.denials), "policy": {k: list(v) for k, v in self.POLICY.items()}}


# ============================================================== 5. PIIRedactor
_VERHOEFF_D = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
               [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
               [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
               [9, 8, 7, 6, 5, 4, 3, 2, 1, 0]]
_VERHOEFF_P = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
               [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
               [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8]]


def verhoeff_ok(digits: str) -> bool:
    c = 0
    for i, ch in enumerate(reversed(digits)):
        c = _VERHOEFF_D[c][_VERHOEFF_P[i % 8][int(ch)]]
    return c == 0


def luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


_NAME = r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2})"
PII_RULES: List[Tuple[str, "re.Pattern[str]", Optional[Callable[[str], bool]]]] = [
    ("EMAIL", re.compile(r"\b[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+\b"), None),
    ("UPI", re.compile(r"\b[\w.\-]{2,}@(?:ok(?:axis|sbi|icici|hdfcbank)|ybl|paytm|upi|ibl|axl|apl)\b", re.I), None),
    ("AADHAAR", re.compile(r"(?<!\d)[2-9]\d{3}[\s\-]?\d{4}[\s\-]?\d{4}(?!\d)"),
     lambda m: verhoeff_ok(re.sub(r"\D", "", m))),
    ("CARD", re.compile(r"(?<!\d)(?:\d[\s\-]?){12,18}\d(?!\d)"), lambda m: luhn_ok(re.sub(r"\D", "", m))),
    ("PHONE", re.compile(r"(?<![\w+])(?:\+?91[\s\-]?|0)?[6-9]\d{4}[\s\-]?\d{5}(?!\d)"), None),
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"), None),
    ("PINCODE", re.compile(r"(?i)\b(?:pin\s*code|pincode|pin)\s*[:\-]?\s*([1-9]\d{5})\b"), None),
    # rule-based NER: a capitalised name right after a cue word (no ML model needed, so it runs on any laptop)
    ("NAME", re.compile(r"(?:\b(?i:my name is|this is|i am|i'm|contact|call|ask for|employee|manager|mr\.?|mrs\.?|"
                        r"ms\.?|dr\.?|shri|smt\.?)\s+)" + _NAME), None),
]
NOT_NAMES = {"Build", "Send", "Please", "Make", "The", "Our", "We", "Acme", "Diwali", "Looking", "Planning", "Interested"}


class PIIRedactor(SecurityAgent):
    name, triangle = "pii_redactor", "ZTA"

    def __init__(self):
        self.stats: Dict[str, int] = {}

    def redact(self, text: str) -> Tuple[str, Dict[str, int]]:
        found: Dict[str, int] = {}
        out = text
        for kind, rx, check in PII_RULES:
            def repl(m: "re.Match[str]") -> str:
                span = m.group(1) if (kind in ("NAME", "PINCODE")) else m.group(0)
                if kind == "NAME" and span.split()[0] in NOT_NAMES:
                    return m.group(0)
                if check and not check(span):
                    return m.group(0)
                found[kind] = found.get(kind, 0) + 1
                return m.group(0).replace(span, f"[{kind}]")
            out = rx.sub(repl, out)
        for k, n in found.items():
            self.stats[k] = self.stats.get(k, 0) + n
        return out, found

    def inspect(self, req: CyberRequest) -> Tuple[Decision, str]:
        clean, found = self.redact(req.prompt)
        if found:
            return self.decide("REDACT", f"removed {sum(found.values())} personal data item(s) before the LLM",
                               found=found), clean
        return self.decide("ALLOW", "no personal data found"), clean

    def status(self) -> Dict[str, Any]:
        return {"redacted_total": dict(self.stats)}


# ======================================================= 6. DataLossPrevention
class DataLossPrevention(SecurityAgent):
    """Egress filter on answers. Admins still see ledger hashes in API metadata; buyers never do."""
    name, triangle = "dlp", "ZTA"
    PATTERNS = [
        ("ledger_hash", re.compile(r"\b[0-9a-f]{64}\b")),
        ("internal_token", re.compile(r"\besi1\.[\w\-]{20,}\.[\w\-]{20,}")),
        ("jwt", re.compile(r"\beyJ[\w\-]{10,}\.[\w\-]{10,}\.[\w\-]{10,}")),
        ("api_key", re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{20,}|AIza[0-9A-Za-z_\-]{35})")),
    ]
    SECRET_ENVS = ("EDGE_SI_JWT_SECRET", "EDGE_SI_LEDGER_KEY", "EDGE_SI_INTERNAL_TOKEN_KEY", "EDGE_SI_ADMIN_PASSWORD",
                   "OPENAI_API_KEY", "GEMINI_API_KEY")
    SHINGLE = 8

    def __init__(self, system_prompts: Optional[Callable[[], Iterable[str]]] = None, extra_secrets: Iterable[str] = ()):
        self.system_prompts = system_prompts or (lambda: [])
        self.extra_secrets = [s for s in extra_secrets if s and len(s) >= 12]
        self._shingles: Optional[set] = None
        self.stats: Dict[str, int] = {}

    @classmethod
    def _grams(cls, text: str) -> set:
        w = re.findall(r"[a-z0-9']+", text.lower())
        return {" ".join(w[i:i + cls.SHINGLE]) for i in range(len(w) - cls.SHINGLE + 1)}

    def _prompt_grams(self) -> set:
        if self._shingles is None:
            g: set = set()
            for p in self.system_prompts():
                g |= self._grams(p)
            self._shingles = g
        return self._shingles

    def scrub(self, text: str) -> Tuple[str, Dict[str, int]]:
        found: Dict[str, int] = {}
        if not isinstance(text, str) or not text:
            return text, found
        if len(self._grams(text) & self._prompt_grams()) >= 2:
            found["system_prompt"] = 1
            return "[withheld: this answer repeated internal system instructions]", found
        out = text
        secrets_ = [os.getenv(e, "") for e in self.SECRET_ENVS] + self.extra_secrets
        for s in secrets_:
            if s and len(s) >= 8 and s in out:
                out = out.replace(s, "[REDACTED:secret]")
                found["secret"] = found.get("secret", 0) + 1
        for kind, rx in self.PATTERNS:
            out, n = rx.subn(f"[REDACTED:{kind}]", out)
            if n:
                found[kind] = found.get(kind, 0) + n
        return out, found

    def _deep(self, obj: Any, found: Dict[str, int]) -> Any:
        if isinstance(obj, str):
            clean, f = self.scrub(obj)
            for k, n in f.items():
                found[k] = found.get(k, 0) + n
            return clean
        if isinstance(obj, dict):
            return {k: self._deep(v, found) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self._deep(v, found) for v in obj]
        return obj

    def inspect_response(self, response: Dict[str, Any], is_admin: bool) -> Tuple[Decision, Dict[str, Any]]:
        found: Dict[str, int] = {}
        out = dict(response)
        out["answer"] = self._deep(response.get("answer", ""), found)
        if isinstance(out.get("result"), dict):
            out["result"] = {**out["result"], "output": self._deep(out["result"].get("output", ""), found)}
        if not is_admin:  # buyers get no raw hashes, tokens or secrets anywhere in the response
            meta_found: Dict[str, int] = {}
            out = {k: (v if k in ("answer",) else self._deep(v, meta_found)) for k, v in out.items()}
            if meta_found:
                found["metadata"] = sum(meta_found.values())
        for k, n in found.items():
            self.stats[k] = self.stats.get(k, 0) + n
        if found.get("system_prompt"):
            return self.decide("BLOCK", "answer leaked system instructions; withheld", found=found), out
        if found:
            return self.decide("REDACT", f"removed {sum(found.values())} sensitive item(s) from the response",
                               found=found), out
        return self.decide("ALLOW", "nothing sensitive in the answer"), out

    def status(self) -> Dict[str, Any]:
        return {"redacted_total": dict(self.stats)}
