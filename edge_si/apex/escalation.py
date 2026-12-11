"""
Escalation attribution: every Human SI ticket says WHICH verse sent it up to the apex, which verse agent
raised it (detected_by) and which agent actually failed (failed_agent).

    trigger                verse     layer          detected_by             failed_agent
    hallucination_flag     dynamic   CerX           hallucination_checker   the agent whose claims weren't entailed
    agent_crag_failed      dynamic   CerX           agent_crag              the agent that failed its own CRAG
    global_crag_flag       dynamic   CerX           global_crag             the agent whose answer was flagged
    fallback_exhausted     dynamic   AurX           fallback_router         the tripped agent (no healthy backup)
    tool_lockout           ad        Claritus 2.0   devops_agent            the agent whose tools were locked out
    state_rollback         ad        Claritus 2.0   state_reconciler        the agent that crashed mid-write
    zenith_scaling         ad        Mini Zenith    zenith                  organizer_pool (out of capacity)
    compliance_review      cyber     CSMA           compliance_agent        the hamper's builder (gifting_agent)
    dlp_withheld           cyber     ZTA            dlp                     the agent whose answer leaked internals

CRAG checks sit in the CerX verification chain (HallucinationChecker runs right before global CRAG), so CRAG
failures are Dynamic Verse escalations. Zenith (pool scaling) belongs with Mini Zenith (agent scaling) in the
AD Verse. Gift-policy / greenwashing compliance is governance, so it reports through the Cyber Verse.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .registry import VERSES

TRIGGERS: Dict[str, Dict[str, str]] = {
    "hallucination_flag": {"verse": "dynamic", "layer": "CerX", "detected_by": "hallucination_checker"},
    "agent_crag_failed": {"verse": "dynamic", "layer": "CerX", "detected_by": "agent_crag"},
    "global_crag_flag": {"verse": "dynamic", "layer": "CerX", "detected_by": "global_crag"},
    "fallback_exhausted": {"verse": "dynamic", "layer": "AurX", "detected_by": "fallback_router"},
    "tool_lockout": {"verse": "ad", "layer": "Claritus 2.0", "detected_by": "devops_agent"},
    "state_rollback": {"verse": "ad", "layer": "Claritus 2.0", "detected_by": "state_reconciler"},
    "zenith_scaling": {"verse": "ad", "layer": "Mini Zenith", "detected_by": "zenith"},
    "compliance_review": {"verse": "cyber", "layer": "CSMA", "detected_by": "compliance_agent"},
    "dlp_withheld": {"verse": "cyber", "layer": "ZTA", "detected_by": "dlp"},
}
# a Human SI ticket reason -> the trigger it implies (for tickets queued before the apex existed)
REASON_TRIGGER = {"tool_lockout": "tool_lockout", "compliance_review": "compliance_review",
                  "agent_crag_failed": "agent_crag_failed", "flagged_for_review": "global_crag_flag",
                  "hallucination_flag": "hallucination_flag", "fallback_exhausted": "fallback_exhausted",
                  "dlp_withheld": "dlp_withheld", "approval_required": "zenith_scaling"}


def make(trigger: str, failed_agent: str, evidence: Optional[List[str]] = None, **extra: Any) -> Dict[str, Any]:
    t = TRIGGERS[trigger]
    return {"verse": t["verse"], "verse_name": VERSES[t["verse"]]["name"], "layer": t["layer"], "trigger": trigger,
            "detected_by": extra.pop("detected_by", t["detected_by"]), "failed_agent": failed_agent or "-",
            "evidence": [str(e)[:200] for e in (evidence or [])][:5], **extra}


def from_reason(reason: str, agent_id: str, detail: Optional[List[str]] = None) -> Dict[str, Any]:
    return make(REASON_TRIGGER.get(reason, "global_crag_flag"), agent_id, detail)


def from_pipeline(agent_id: str, trace: List[Dict[str, Any]], agent_data: Optional[Dict[str, Any]] = None,
                  global_crag: Optional[Dict[str, Any]] = None, crag: Optional[Dict[str, Any]] = None,
                  fallback_to_human: bool = False) -> Dict[str, Any]:
    """Work out from one request's trace which verse escalated it. The most specific cause wins."""
    data = agent_data or {}
    if data.get("tools_disabled"):
        return make("tool_lockout", agent_id, ["DevOpsAgent locked this agent's tools after repeated failures"])
    if data.get("compliance_blocking"):
        found = (data.get("compliance") or {}).get("findings") or []
        return make("compliance_review", agent_id,
                    [f.get("detail", "") for f in found if f.get("severity") == "block"] or ["hamper blocked"],
                    detected_by="compliance_agent")
    hc = [s for s in trace if s.get("step") == "hallucination_checker" and s.get("verdict") == "UNSUPPORTED"]
    if hc:
        bad = hc[-1].get("unsupported_claims") or []
        return make("hallucination_flag", hc[-1].get("agent_id") or agent_id,
                    [f"claim not entailed: {c.get('claim', '')}" + (f" (ungrounded {c['ungrounded']})"
                     if c.get("ungrounded") else "") for c in bad] or ["answer not entailed by the tool output"],
                    backend=hc[-1].get("backend"))
    if fallback_to_human:
        return make("fallback_exhausted", agent_id, ["agent tripped by repeated failures and no healthy backup"])
    rb = [s for s in trace if s.get("step") == "state_reconciler" and s.get("action") == "rollback"]
    if rb:
        return make("state_rollback", agent_id, [rb[-1].get("reason", "agent crashed; Journe rolled back")])
    if (crag or {}).get("final_verdict") == "FAIL":
        fails = [r for s in trace if s.get("step") == "crag" and s.get("verdict") == "FAIL" for r in s.get("reasons", [])]
        return make("agent_crag_failed", agent_id, fails or ["agent could not pass its own CRAG checks"])
    reasons = [r for r in ((global_crag or {}).get("reasons") or []) if r != "all checks passed"]
    return make("global_crag_flag", (global_crag or {}).get("agent_id") or agent_id,
                reasons or ["global CRAG flagged this answer"])


def path(esc: Dict[str, Any]) -> List[str]:
    """failed agent -> the verse agent that caught it -> its verse -> Human SI."""
    return [esc["failed_agent"], esc["detected_by"], f"{esc['verse']}_verse", "human_si"]
