"""
CyberVerseOrchestrator - runs the 10-agent security mesh in front of the traffic gate.

INGRESS (before the FAST lane, the traffic gate and the sub-organizers), in this order,
stopping at the first BLOCK (the rest are recorded as SKIP):

    1 FirewallAgent      blocked user / IP?                                   -> 403
    2 AuthAgent (ZTA)    verified identity, role allowed on this path?        -> 401 / 403
    3 RateLimitArbiter   within this user's trust-based limit?                -> 429
    4 ThreatIntelAgent   known jailbreak family?                              -> 403
    5 AnomalyDetector    probing (many unrelated requests in a minute)?       -> 429
    6 PIIRedactor        strip personal data; the pipeline only sees the redacted prompt
    7 SandboxGuardian    any recent sandbox incident? (flag only)
    8 TokenIssuerAgent   issue a single-use ingress pass; the chat handler must present it
    9 AuditAgent         write all of the above as one security_verse ledger block

EGRESS (on the finished answer):

    DataLossPrevention scrubs the answer (and, for buyers, all metadata); the FirewallAgent
    adds a strike for user-caused failures; the RateLimitArbiter updates the trust score;
    the AuditAgent writes a second security_verse block.

Inside the pipeline the InternalMesh (mesh.py) makes every sub-organizer -> agent and
agent -> tool call carry a token from the TokenIssuerAgent, verified by the AuthAgent.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from ..devops.agent import is_user_fault
from .audit import AuditAgent
from .base import CyberRequest, Decision, worst
from .csma import AnomalyDetector, SandboxGuardian, ThreatIntelAgent
from .mesh import InternalMesh
from ..infra.redis_client import DEFAULT
from .sase import FirewallAgent, InternalTokenError, RateLimitArbiter, TokenIssuerAgent
from .zta import AuthAgent, DataLossPrevention, PIIRedactor

INGRESS_ORDER = ["firewall", "auth", "rate_limit_arbiter", "threat_intel", "anomaly_detector",
                 "pii_redactor", "sandbox_guardian", "token_issuer", "audit"]


@dataclass
class CyberVerdict:
    allowed: bool
    request_id: str
    prompt: str                                   # what the pipeline may see (PII redacted)
    decisions: List[Decision]
    status: int = 200
    reason: str = ""
    blocked_by: Optional[str] = None
    retry_after: Optional[int] = None
    trust: Optional[float] = None
    pass_token: Optional[str] = None
    ledger: Dict[str, Any] = field(default_factory=dict)
    request: Optional[CyberRequest] = None

    def summary(self) -> Dict[str, Any]:
        return {"verdict": worst(self.decisions), "request_id": self.request_id, "blocked_by": self.blocked_by,
                "trust": self.trust, "decisions": {d.agent: d.verdict for d in self.decisions}}


class CyberVerseOrchestrator:
    def __init__(self, *, embedder, treewinder, sandbox, rate_per_minute: int = 30,
                 system_prompts: Optional[Callable[[], Iterable[str]]] = None, data_dir: Optional[Path] = None,
                 security_event: Optional[Callable[..., Any]] = None, enforce_internal_tokens: bool = True,
                 grant_ttl_s: float = 300.0, tool_ttl_s: float = 10.0, firewall_strikes: int = 5,
                 firewall_window_s: float = 600.0, firewall_block_s: float = 900.0,
                 anomaly_window_s: float = 60.0, anomaly_flag_requests: int = 5, anomaly_block_requests: int = 8,
                 guardian_cpu_pct: float = 90.0, trust_baseline: float = 70.0, redis: Any = DEFAULT,
                 redis_prefix: str = "edge_si"):
        self.security_event = security_event
        # ---- SASE
        self.token_issuer = TokenIssuerAgent(grant_ttl_s, tool_ttl_s)
        self.rate_limit_arbiter = RateLimitArbiter(rate_per_minute, trust_baseline, redis=redis, prefix=redis_prefix)
        self.firewall = FirewallAgent(firewall_strikes, firewall_window_s, firewall_block_s)
        # ---- ZTA
        self.auth = AuthAgent(self.token_issuer)
        self.pii_redactor = PIIRedactor()
        self.dlp = DataLossPrevention(system_prompts)
        # ---- CSMA
        self.anomaly_detector = AnomalyDetector(embedder, anomaly_window_s, anomaly_flag_requests, anomaly_block_requests)
        self.threat_intel = ThreatIntelAgent(Path(data_dir) / "threat_intel.json" if data_dir else None)
        self.audit = AuditAgent(treewinder)
        self.sandbox_guardian = SandboxGuardian(
            sandbox, guardian_cpu_pct,
            on_event=lambda inc: self.audit.record_event("sandbox_incident", "BLOCK" if inc["action"] != "flagged" else "FLAG", **inc))
        self.mesh = InternalMesh(self.token_issuer, self.auth, self.audit, enforce_internal_tokens)
        self.stats = {"requests": 0, "blocked": 0, "redacted": 0, "flagged": 0}
        # Pyramid Apex: fn(request, response, dlp_decision) -> ticket info; set by the engine (Human SI)
        self.escalate: Optional[Callable[..., Optional[Dict[str, Any]]]] = None

    @property
    def agents(self) -> Dict[str, Any]:
        return {"auth": self.auth, "token_issuer": self.token_issuer, "anomaly_detector": self.anomaly_detector,
                "threat_intel": self.threat_intel, "pii_redactor": self.pii_redactor, "dlp": self.dlp,
                "sandbox_guardian": self.sandbox_guardian, "rate_limit_arbiter": self.rate_limit_arbiter,
                "firewall": self.firewall, "audit": self.audit}

    # ================================================================ ingress
    def inspect(self, req: CyberRequest) -> CyberVerdict:
        req.request_id = req.request_id or f"cv-{uuid.uuid4().hex[:12]}"
        decisions: List[Decision] = []
        prompt = req.prompt
        blocked: Optional[Decision] = None

        def run(fn) -> Optional[Decision]:
            t0 = time.perf_counter()
            d = fn()
            d.ms = round((time.perf_counter() - t0) * 1000, 2)
            decisions.append(d)
            return d if d.verdict == "BLOCK" else None

        steps = [
            lambda: self.firewall.inspect(req),
            lambda: self.auth.inspect(req),
            lambda: self.rate_limit_arbiter.inspect(req),
            lambda: self.threat_intel.inspect(req),
            lambda: self.anomaly_detector.inspect(req),
        ]
        for step in steps:
            blocked = run(step)
            if blocked:
                break
        pass_token = None
        if blocked is None:
            t0 = time.perf_counter()
            d, prompt = self.pii_redactor.inspect(req)
            d.ms = round((time.perf_counter() - t0) * 1000, 2)
            decisions.append(d)
            run(lambda: self.sandbox_guardian.inspect(req))
            pass_token = self.token_issuer.issue(f"user:{req.user_id}", "edge:pipeline", "chat", req.request_id, 60)
            decisions.append(self.token_issuer.decide("ALLOW", "single-use ingress pass issued (60 s)"))
        done = {d.agent for d in decisions}
        for name in INGRESS_ORDER[:-1]:
            if name not in done:
                decisions.append(Decision(name, self.agents[name].triangle, "SKIP", "not reached: request already blocked"))

        verdicts = [d.verdict for d in decisions]
        # trust: attacks and probing cost trust; hitting your own rate limit or a manual block does not
        if blocked is None or blocked.agent in ("threat_intel", "anomaly_detector"):
            trust = self.rate_limit_arbiter.feedback(req, verdicts if blocked else
                                                     [v for v in verdicts if v != "REDACT"])
        else:
            trust = self.rate_limit_arbiter.trust(req.user_id, req.role)
        strike = None
        if blocked is not None and blocked.agent in ("threat_intel", "anomaly_detector"):
            strike = self.firewall.strike(req, blocked.agent)
        decisions.append(self.audit.decide("ALLOW", "decisions recorded in the Treewinder ledger"))
        ledger = self.audit.record(req, "ingress", decisions, trust=trust,
                                   auto_block=strike, prompt_redacted=prompt != req.prompt)
        self.stats["requests"] += 1
        if blocked is not None:
            self.stats["blocked"] += 1
            self._security_event(req, blocked, strike)
        elif "REDACT" in verdicts:
            self.stats["redacted"] += 1
        if "FLAG" in verdicts:
            self.stats["flagged"] += 1
        return CyberVerdict(
            allowed=blocked is None, request_id=req.request_id, prompt=prompt, decisions=decisions,
            status=blocked.status if blocked else 200, reason=blocked.reason if blocked else "",
            blocked_by=blocked.agent if blocked else None,
            retry_after=(blocked.details.get("retry_after") if blocked else None), trust=trust,
            pass_token=pass_token, ledger=ledger, request=req)

    def redeem_pass(self, verdict: CyberVerdict) -> None:
        """The chat handler presents the ingress pass before the traffic gate (single use)."""
        self.auth.verify(verdict.pass_token, "edge:pipeline", "chat", consume=True)

    def _security_event(self, req: CyberRequest, d: Decision, strike) -> None:
        if not self.security_event:
            return
        event = {"threat_intel": "prompt_injection", "anomaly_detector": "probing", "firewall": "firewall_block",
                 "rate_limit_arbiter": "rate_limit", "auth": "forbidden"}.get(d.agent, d.agent)
        payload = {"source": "cyber_verse", "agent": d.agent, "reason": d.reason, "ip": req.ip,
                   "prompt_preview": req.prompt[:160] if d.agent == "threat_intel" else None}
        if d.agent == "threat_intel":
            payload["categories"] = ["known_jailbreak"] + [h["family"] for h in d.details.get("hits", [])]
        if strike:
            payload["auto_block"] = strike
        self.security_event(event, payload, user_id=req.user_id, verdict="BLOCKED")

    # ================================================================= egress
    def egress(self, verdict: CyberVerdict, response: Dict[str, Any]) -> Dict[str, Any]:
        req = verdict.request
        decisions: List[Decision] = []
        dlp, out = self.dlp.inspect_response(response, req.is_admin)
        decisions.append(dlp)
        if dlp.verdict == "BLOCK" and self.escalate is not None and not response.get("blocked"):
            # the buyer got no answer: the apex (Human SI) answers instead, and the ticket says DLP caught it
            try:
                info = self.escalate(req, response, dlp)
            except Exception:   # a full queue must never break the reply
                info = None
            if info:
                out["human_si"], out["needs_human"] = info, True
                out["answer"] = (f"{out.get('answer', '')} Your request is with our team (Human SI ticket "
                                 f"{info['ticket_id']}); you'll see their answer in this conversation.").strip()
        why = None
        if response.get("blocked"):
            why = "antibot_block"
        else:
            crag = response.get("crag") or {}
            reasons = [r for t in response.get("trace", []) if t.get("step") == "crag" and t.get("verdict") == "FAIL"
                       for r in t.get("reasons", [])]
            if crag.get("final_verdict") == "FAIL" and reasons and all(is_user_fault(r) for r in reasons):
                why = "user_caused_crag_failure"
        strike = self.firewall.strike(req, why) if why else None
        decisions.append(self.firewall.decide("FLAG" if why else "ALLOW",
                                              f"strike: {why}" if why else "no strike",
                                              auto_block=strike))
        trust = self.rate_limit_arbiter.adjust(req.user_id, -25 if why == "antibot_block" else (-3 if why else 0), req.role)
        decisions.append(self.rate_limit_arbiter.decide("ALLOW", f"trust now {trust:.0f}", trust=trust))
        ledger = self.audit.record(req, "egress", decisions, pipeline_request_id=response.get("request_id"))
        out["cyber_verse"] = {**verdict.summary(), "egress": {d.agent: d.verdict for d in decisions}, "trust": trust}
        if not req.is_admin:
            out["cyber_verse"].pop("decisions", None)
        else:
            out["cyber_verse"]["ledger"] = {"ingress": verdict.ledger, "egress": ledger}
        return out

    # ================================================================ control
    def start(self) -> None:
        self.sandbox_guardian.start()

    def stop(self) -> None:
        self.sandbox_guardian.stop()

    def status(self) -> Dict[str, Any]:
        return {"stats": dict(self.stats), "ingress_order": INGRESS_ORDER, "mesh": self.mesh.status(),
                "agents": {n: {"triangle": a.triangle, **a.status()} for n, a in self.agents.items()}}
