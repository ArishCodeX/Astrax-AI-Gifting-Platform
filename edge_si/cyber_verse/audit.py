"""
AuditAgent (CSMA) - nothing the security mesh decides goes unrecorded.

Every request produces a `security_verse` block in the Treewinder ledger for its ingress
decisions (all agents, in order, with reasons and timings) and one for its egress decisions
(DLP, firewall strikes, trust changes). Internal-token denials get their own block. The
block's verdict is the worst decision in it, so the ledger can be filtered for BLOCKs.
"""
from __future__ import annotations

import threading
from typing import Any, Dict, List

from .base import CyberRequest, Decision, SecurityAgent, worst


class AuditAgent(SecurityAgent):
    name, triangle = "audit", "CSMA"
    KIND = "security_verse"

    def __init__(self, treewinder):
        self.treewinder = treewinder
        self.stats = {"blocks_written": 0, "decisions_logged": 0}
        self._lock = threading.Lock()

    def record(self, req: CyberRequest, phase: str, decisions: List[Decision], **extra: Any) -> Dict[str, Any]:
        verdict = worst(decisions)
        payload = {"phase": phase, "user_id": req.user_id, "role": req.role, "ip": req.ip, "path": req.path,
                   "decisions": [d.to_dict() for d in decisions], **extra}
        blk = self.treewinder.record_event(self.KIND, payload, request_id=req.request_id,
                                           session_id=req.session_id or "-", agent_id="cyber_verse", verdict=verdict)
        with self._lock:
            self.stats["blocks_written"] += 1
            self.stats["decisions_logged"] += len(decisions)
        return {"index": blk.index, "hash": blk.hash, "verdict": verdict}

    def record_event(self, event: str, verdict: str, **payload: Any) -> None:
        self.treewinder.record_event(self.KIND, {"phase": "internal", "event": event, **payload},
                                     agent_id="cyber_verse", verdict=verdict)
        with self._lock:
            self.stats["blocks_written"] += 1
            self.stats["decisions_logged"] += 1

    def status(self) -> Dict[str, Any]:
        return dict(self.stats)
