"""Shared shapes for the 10 security agents: a request context and a decision."""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

# how bad each verdict is; the worst one decides the request
SEVERITY = {"SKIP": 0, "ALLOW": 1, "REDACT": 2, "FLAG": 3, "BLOCK": 4}


@dataclass
class Decision:
    agent: str
    triangle: str                 # ZTA | SASE | CSMA
    verdict: str                  # ALLOW | REDACT | FLAG | BLOCK | SKIP
    reason: str = ""
    details: Dict[str, Any] = field(default_factory=dict)
    status: int = 0               # HTTP status to answer with when the verdict is BLOCK
    ms: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CyberRequest:
    user_id: str
    role: str
    ip: str
    prompt: str
    path: str = "/v1/chat"
    session_id: Optional[str] = None
    authenticated: bool = True
    request_id: str = ""
    ts: float = field(default_factory=time.time)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


class SecurityAgent:
    name = "security_agent"
    triangle = "CSMA"

    def decide(self, verdict: str, reason: str = "", status: int = 0, **details: Any) -> Decision:
        return Decision(self.name, self.triangle, verdict, reason, details, status)

    def status(self) -> Dict[str, Any]:
        return {}


def worst(decisions: List[Decision]) -> str:
    return max((d.verdict for d in decisions), key=lambda v: SEVERITY.get(v, 0), default="ALLOW")
