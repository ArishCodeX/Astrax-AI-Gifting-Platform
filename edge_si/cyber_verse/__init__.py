"""
Cyber Triangle Verse: a 10-agent security mesh (ZTA + SASE + CSMA) in front of the whole pipeline.

    ZTA  (Zero Trust)              AuthAgent, PIIRedactor, DataLossPrevention
    SASE (Secure Access Edge)      TokenIssuerAgent, RateLimitArbiter, FirewallAgent
    CSMA (Cybersecurity Mesh)      AnomalyDetector, ThreatIntelAgent, SandboxGuardian, AuditAgent

CyberVerseOrchestrator runs them before the traffic gate (ingress) and on the answer (egress);
InternalMesh enforces signed internal tokens on every organizer -> agent and agent -> tool call.
"""
from .orchestrator import CyberVerseOrchestrator, CyberVerdict

__all__ = ["CyberVerseOrchestrator", "CyberVerdict"]
