"""
Human SI edge layer - the CEO agent (notebook: "Human SI edge layer", the final override).

Any request that comes back with needs_human=true (a DevOps tool lockout, a global
CRAG flag, an agent that couldn't pass its own checks) becomes a ticket in this queue.
A human (the CEO / an admin) then steps in and either answers the query or builds
the hamper by hand. The override is:

  * validated against the real catalog (unknown ids rejected; budget, eco and stock
    problems shown as warnings the human must explicitly acknowledge),
  * enriched with real numbers (unit price, order total, ESG impact),
  * delivered to the buyer (session memory + GET /v1/human_si/tickets/{id}),
  * written to the Treewinder ledger as a "human_si" block (verdict HUMAN_OVERRIDE).

Four-eyes rule (P0): a hand-built hamper whose order total is above HumanSI.four_eyes_inr (default
₹50,000) is not delivered on the first admin's word. resolve() parks the ticket in PENDING_APPROVAL
(ledger verdict PENDING_APPROVAL); a *different* admin must call confirm() to approve it (then it is
delivered, verdict HUMAN_OVERRIDE with proposed_by + approved_by) or reject it (back to OPEN, verdict
REJECTED). The proposer and the buyer can never confirm it.

Queued tickets are also "human_si" blocks (verdict QUEUED), so the queue is rebuilt
from the tamper-evident ledger after a restart: nothing a buyer is waiting for is lost.

Pyramid Apex: every ticket also says which of the 3 verses escalated it (cyber / ad / dynamic), which
verse agent caught the problem (detected_by) and which agent failed (failed_agent); see edge_si/apex/escalation.py.
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from ..apex import escalation as apex_escalation
from ..tools.esg_calculator import calculate_esg
from ..tools.parsing import parse_budget_inr, parse_quantity, wants_eco


class HumanSIError(Exception):
    def __init__(self, message: str, status: int = 400, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status = status
        self.details = details or {}


@dataclass
class Ticket:
    id: str
    request_id: str
    session_id: str
    user_id: str
    agent_id: str
    prompt: str
    reason: str
    reason_detail: List[str]
    ai_answer: str
    priority: str               # high (agent locked out) | normal
    created_at: float
    status: str = "OPEN"        # OPEN | PENDING_APPROVAL (four-eyes) | RESOLVED
    resolved_at: Optional[float] = None
    resolution: Optional[Dict[str, Any]] = None
    kind: str = "request"       # request (a buyer is waiting) | approval (the system asks the CEO's permission)
    action: str = ""            # approvals: which handler acts on the decision, e.g. "zenith_scale"
    details: Dict[str, Any] = field(default_factory=dict)
    # ---- Pyramid Apex: who escalated it
    verse: str = ""             # cyber | ad | dynamic
    trigger: str = ""           # hallucination_flag, agent_crag_failed, zenith_scaling, ... (apex/escalation.py)
    detected_by: str = ""       # the verse agent that caught it, e.g. hallucination_checker
    failed_agent: str = ""      # the agent that failed, e.g. gifting_agent
    escalation: Dict[str, Any] = field(default_factory=dict)
    # ---- four-eyes: a high-value override waiting for a second admin
    pending: Optional[Dict[str, Any]] = None

    def __post_init__(self):
        if not self.verse:      # tickets queued before the apex existed: attribute them from their reason
            self.attribute(apex_escalation.from_reason(self.reason, self.agent_id, self.reason_detail))

    def attribute(self, esc: Dict[str, Any]) -> None:
        self.verse, self.trigger = esc["verse"], esc["trigger"]
        self.detected_by, self.failed_agent = esc["detected_by"], esc["failed_agent"]
        self.escalation = {**esc, "path": apex_escalation.path(esc)}

    def public(self) -> Dict[str, Any]:
        d = asdict(self)
        d["waiting_s"] = round((self.resolved_at or time.time()) - self.created_at, 1)
        return d


def _reason(agent_data: Dict[str, Any], global_crag: Optional[Dict[str, Any]], crag: Dict[str, Any]):
    if agent_data.get("tools_disabled"):
        return "tool_lockout", ["DevOpsAgent locked this agent's tools after repeated failures"], "high"
    if agent_data.get("compliance_blocking"):
        found = (agent_data.get("compliance") or {}).get("findings") or []
        return "compliance_review", [f["detail"] for f in found if f.get("severity") == "block"][:5] or \
            ["the Compliance agent blocked this hamper"], "high"
    detail: List[str] = []
    if global_crag:
        detail += [r for r in (global_crag.get("reasons") or []) if r != "all checks passed"]
    if crag.get("final_verdict") == "FAIL":
        return "agent_crag_failed", detail or ["agent could not pass its own CRAG checks"], "normal"
    return "flagged_for_review", detail or ["global CRAG flagged this answer"], "normal"


class HumanSI:
    def __init__(self, treewinder, products, memory=None, max_open: int = 1000, four_eyes_inr: float = 50000.0):
        self.treewinder = treewinder
        self.products = products
        self.memory = memory
        self.max_open = max_open
        self.four_eyes_inr = four_eyes_inr   # <= 0 turns the rule off
        self._tickets: Dict[str, Ticket] = {}
        self._by_request: Dict[str, str] = {}
        self._lock = threading.Lock()
        self._handlers: Dict[str, Any] = {}
        self._rebuild()

    # ------------------------------------------------------------ approvals
    def register_handler(self, action: str, fn) -> None:
        """fn(ticket, approved: bool, by: str) -> dict outcome. Called when the CEO decides an approval ticket."""
        self._handlers[action] = fn

    def request_approval(self, *, action: str, title: str, details: Dict[str, Any], requested_by: str,
                         reason: str = "approval_required", priority: str = "high",
                         escalation: Optional[Dict[str, Any]] = None) -> Ticket:
        """The Apex: an autonomous component asks the CEO before doing something big (e.g. Zenith scaling)."""
        rid = f"{action}-{uuid.uuid4().hex[:8]}"
        with self._lock:
            t = Ticket(id=f"HSI-{uuid.uuid4().hex[:8]}", request_id=rid, session_id="-", user_id=requested_by,
                       agent_id=requested_by, prompt=title[:2000], reason=reason, reason_detail=[title[:200]],
                       ai_answer="", priority=priority, created_at=time.time(), kind="approval", action=action,
                       details=details)
            if escalation:
                t.attribute(escalation)
            self._tickets[t.id] = t
            self._by_request[rid] = t.id
        self.treewinder.record_event("human_si", {"event": "queued", "ticket": asdict(t)}, request_id=rid,
                                     agent_id=requested_by, verdict="QUEUED")
        return t

    def pending_approvals(self, action: str) -> List[Ticket]:
        with self._lock:
            return [t for t in self._tickets.values() if t.kind == "approval" and t.action == action and t.status == "OPEN"]

    # ------------------------------------------------------------ enqueue
    def enqueue(self, *, request_id: str, session_id: str, user_id: str, agent_id: str, prompt: str,
                ai_answer: str, agent_data: Optional[Dict[str, Any]] = None,
                global_crag: Optional[Dict[str, Any]] = None, crag: Optional[Dict[str, Any]] = None,
                escalation: Optional[Dict[str, Any]] = None) -> Ticket:
        """`escalation` (apex/escalation.py) names the verse, the verse agent and the failed agent; without it the
        ticket is attributed from the agent data and CRAG results."""
        esc = escalation or apex_escalation.from_pipeline(agent_id, [], agent_data, global_crag, crag)
        with self._lock:
            if request_id in self._by_request:
                return self._tickets[self._by_request[request_id]]
            if sum(t.status != "RESOLVED" for t in self._tickets.values()) >= self.max_open:
                raise HumanSIError("Human SI queue is full", 503)
            reason, detail, priority = _reason(agent_data or {}, global_crag, crag or {})
            if esc["trigger"] in ("hallucination_flag", "fallback_exhausted", "dlp_withheld") and \
                    reason == "flagged_for_review":
                reason, detail = esc["trigger"], esc["evidence"] or detail
            t = Ticket(id=f"HSI-{uuid.uuid4().hex[:8]}", request_id=request_id, session_id=session_id,
                       user_id=user_id, agent_id=agent_id or "-", prompt=prompt[:2000], reason=reason,
                       reason_detail=detail[:5], ai_answer=ai_answer[:2000], priority=priority,
                       created_at=time.time())
            t.attribute(esc)
            self._tickets[t.id] = t
            self._by_request[request_id] = t.id
        self.treewinder.record_event(
            "human_si", {"event": "queued", "ticket": asdict(t)}, request_id=request_id,
            session_id=session_id, agent_id=t.agent_id, verdict="QUEUED")
        return t

    # ------------------------------------------------------------ queries
    def queue(self, status: Optional[str] = "OPEN", limit: int = 100, verse: Optional[str] = None,
              agent: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            ts = [t for t in self._tickets.values() if (status in (None, "ALL") or t.status == status)
                  and (verse is None or t.verse == verse)
                  and (agent is None or agent in (t.failed_agent, t.detected_by))]
        order = {"OPEN": 0, "PENDING_APPROVAL": 1}
        ts.sort(key=lambda t: (order.get(t.status, 2), t.priority != "high", t.created_at))
        return [t.public() for t in ts[:limit]]

    def get(self, ticket_id: str) -> Optional[Ticket]:
        return self._tickets.get(ticket_id)

    def for_request(self, request_id: str) -> Optional[Ticket]:
        tid = self._by_request.get(request_id)
        return self._tickets.get(tid) if tid else None

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            ts = list(self._tickets.values())
        open_ = [t for t in ts if t.status == "OPEN"]
        done = [t for t in ts if t.status == "RESOLVED" and t.resolved_at]
        pending = [t for t in ts if t.status == "PENDING_APPROVAL"]
        by_reason: Dict[str, int] = {}
        by_verse: Dict[str, int] = {"cyber": 0, "ad": 0, "dynamic": 0}
        by_failed: Dict[str, int] = {}
        for t in open_:
            by_reason[t.reason] = by_reason.get(t.reason, 0) + 1
            by_verse[t.verse] = by_verse.get(t.verse, 0) + 1
            by_failed[t.failed_agent] = by_failed.get(t.failed_agent, 0) + 1
        return {
            "open": len(open_), "resolved": len(done),
            "pending_approval": len(pending), "four_eyes_threshold_inr": self.four_eyes_inr,
            "pending_approval_value_inr": round(sum((t.pending or {}).get("value", 0) for t in pending), 2),
            "open_approvals": sum(t.kind == "approval" for t in open_), "high_priority_open": sum(t.priority == "high" for t in open_),
            "open_by_reason": by_reason, "open_by_verse": by_verse, "open_by_failed_agent": by_failed,
            "oldest_open_waiting_s": round(time.time() - min(t.created_at for t in open_), 1) if open_ else 0,
            "avg_resolution_s": round(sum(t.resolved_at - t.created_at for t in done) / len(done), 1) if done else None,
        }

    # -------------------------------------------------------------- hamper
    def build_hamper(self, prompt: str, product_ids: List[str], quantity: Optional[int] = None,
                     budget: Optional[float] = None) -> Dict[str, Any]:
        """Validate and price a hand-built hamper. Unknown ids are an error; everything else is a warning."""
        ids = [p.strip().upper() for p in product_ids if p and p.strip()]
        if not ids:
            raise HumanSIError("hamper needs at least one product id")
        if len(set(ids)) != len(ids):
            raise HumanSIError("duplicate product ids in hamper")
        unknown = [p for p in ids if p not in self.products]
        if unknown:
            raise HumanSIError(f"unknown product ids: {unknown}", 422, {"unknown": unknown})
        items = [self.products.get(p) for p in ids]
        qty = int(quantity or parse_quantity(prompt) or 1)
        budget = budget if budget is not None else parse_budget_inr(prompt)
        unit = round(sum(p.price for p in items), 2)
        warnings: List[str] = []
        if budget is not None and unit > budget:
            warnings.append(f"unit price ₹{unit:,.0f} exceeds the buyer's budget ₹{budget:,.0f}")
        non_eco = [p.id for p in items if not p.is_eco]
        if non_eco and wants_eco(prompt):
            warnings.append(f"buyer asked for eco products but these lack the 'eco' tag: {non_eco}")
        low = [p.id for p in items if p.stock < qty]
        if low:
            warnings.append(f"not enough stock for {qty} hampers: {low}")
        esg = calculate_esg([p.to_dict() for p in items], qty)
        return {
            "items": [{"id": p.id, "name": p.name, "price": p.price, "eco": p.is_eco} for p in items],
            "quantity": qty, "unit_price": unit, "order_total": round(unit * qty, 2), "budget_per_hamper": budget,
            "all_eco": not non_eco, "esg": {"per_hamper": esg["per_hamper"], "total": esg["total"]},
            "warnings": warnings,
        }

    @staticmethod
    def _hamper_text(h: Dict[str, Any]) -> str:
        lines = ", ".join(f"{i['name']} ({i['id']}, ₹{i['price']:,.0f})" for i in h["items"])
        return (f"Hamper built by our team: {lines}. ₹{h['unit_price']:,.0f} per hamper x {h['quantity']} = "
                f"₹{h['order_total']:,.0f}. Saves about {h['esg']['total']['carbon_saved_kg']} kg CO2e and "
                f"{h['esg']['total']['plastic_saved_kg']} kg of plastic.")

    # ------------------------------------------------------------- resolve
    def resolve(self, ticket_id: str, *, by: str, answer: Optional[str] = None,
                product_ids: Optional[List[str]] = None, quantity: Optional[int] = None,
                budget: Optional[float] = None, note: str = "", acknowledge_warnings: bool = False,
                decision: Optional[str] = None) -> Dict[str, Any]:
        """The human override. Answer the query, build the hamper, or both; or approve / deny an approval ticket."""
        with self._lock:
            t = self._tickets.get(ticket_id)
            if t is None:
                raise HumanSIError("unknown ticket", 404)
            if t.status == "PENDING_APPROVAL":
                raise HumanSIError("ticket is pending_approval: a second admin must confirm or reject it first", 409,
                                   {"proposed_by": (t.pending or {}).get("proposed_by")})
            if t.status != "OPEN":
                raise HumanSIError(f"ticket already {t.status.lower()}", 409)
            if t.kind == "approval":
                if decision not in ("approve", "deny"):
                    raise HumanSIError("this is an approval ticket: send decision 'approve' or 'deny'")
                t.status, t.resolved_at = "RESOLVED", time.time()
            elif decision:
                raise HumanSIError("decision is only for approval tickets; answer or build the hamper instead")
        if t.kind == "approval":
            return self._decide(t, by, decision == "approve", (answer or "").strip() or note)
        with self._lock:
            if t.status != "OPEN":
                raise HumanSIError(f"ticket already {t.status.lower()}", 409)
            if not (answer and answer.strip()) and not product_ids:
                raise HumanSIError("give an answer, a hamper (product_ids), or both")
            hamper = self.build_hamper(t.prompt, product_ids, quantity, budget) if product_ids else None
            if hamper and hamper["warnings"] and not acknowledge_warnings:
                raise HumanSIError("the hamper breaks some of the buyer's constraints; resend with "
                                   "acknowledge_warnings=true to override them", 409, {"warnings": hamper["warnings"]})
            final = " ".join(x for x in [(answer or "").strip(), self._hamper_text(hamper) if hamper else ""] if x)
            value = float(hamper["order_total"]) if hamper else 0.0
            overrode = bool(hamper and hamper["warnings"])
            if self.four_eyes_inr and self.four_eyes_inr > 0 and value > self.four_eyes_inr:
                # Four-eyes: park it (claimed inside the lock, so nobody else can resolve it meanwhile)
                t.status = "PENDING_APPROVAL"
                t.pending = {"proposed_by": by, "proposed_at": time.time(), "answer": final, "hamper": hamper,
                             "note": note[:500], "value": value, "overrode_warnings": overrode,
                             "threshold_inr": self.four_eyes_inr}
            else:
                t.status = "RESOLVED"   # claim it inside the lock: two CEOs can't resolve the same ticket
                t.resolved_at = time.time()
                t.resolution = {"by": by, "answer": final, "hamper": hamper, "note": note[:500],
                                "overrode_warnings": overrode}
        if t.status == "PENDING_APPROVAL":
            blk = self.treewinder.record_event(
                "human_si", {"event": "override_proposed", "ticket_id": t.id, "by": by, "pending": t.pending},
                request_id=t.request_id, session_id=t.session_id, agent_id="human_si", verdict="PENDING_APPROVAL")
            t.pending["ledger_block"] = {"index": blk.index, "hash": blk.hash}
            return t.public()   # the buyer is NOT told anything until a second admin approves
        return self._finalize(t)

    def confirm(self, ticket_id: str, *, by: str, decision: str, note: str = "") -> Dict[str, Any]:
        """Four-eyes: a second admin approves or rejects a high-value override. Nobody approves their own."""
        if decision not in ("approve", "reject"):
            raise HumanSIError("decision must be 'approve' or 'reject'")
        with self._lock:
            t = self._tickets.get(ticket_id)
            if t is None:
                raise HumanSIError("unknown ticket", 404)
            if t.status != "PENDING_APPROVAL" or not t.pending:
                raise HumanSIError(f"ticket is {t.status.lower()}, not pending_approval", 409)
            p = t.pending
            who = (by or "").strip().lower()
            if not who:
                raise HumanSIError("confirming admin is unknown", 403)
            if who == str(p.get("proposed_by", "")).strip().lower():
                raise HumanSIError("four-eyes rule: you cannot confirm your own override; another admin must", 403)
            if who == str(t.user_id or "").strip().lower():
                raise HumanSIError("four-eyes rule: the buyer who raised the ticket cannot confirm it", 403)
            if decision == "approve":
                t.status, t.resolved_at = "RESOLVED", time.time()
                t.resolution = {"by": p["proposed_by"], "answer": p["answer"], "hamper": p["hamper"],
                                "note": p["note"], "overrode_warnings": p["overrode_warnings"],
                                "four_eyes": {"proposed_by": p["proposed_by"], "approved_by": by,
                                              "value": p["value"], "note": note[:500]}}
                t.pending = None
            else:
                t.status, t.pending = "OPEN", None
        if decision == "approve":
            return self._finalize(t)
        self.treewinder.record_event(
            "human_si", {"event": "override_rejected", "ticket_id": t.id, "by": by,
                         "proposed_by": p["proposed_by"], "value": p["value"], "note": note[:500]},
            request_id=t.request_id, session_id=t.session_id, agent_id="human_si", verdict="REJECTED")
        out = t.public()
        out["rejected"] = {"by": by, "proposed_by": p["proposed_by"], "value": p["value"], "note": note[:500]}
        return out

    def _finalize(self, t: Ticket) -> Dict[str, Any]:
        """Write the override to the ledger and deliver it to the buyer (t is already RESOLVED, claimed under the lock)."""
        r = t.resolution
        fe = r.get("four_eyes") or {}
        payload = {"event": "override", "ticket_id": t.id, "by": r["by"], "reason": t.reason,
                   "ai_answer": t.ai_answer, "human_answer": r["answer"], "hamper": r["hamper"], "note": r["note"],
                   "overrode_warnings": r["overrode_warnings"],
                   "response_time_s": round(t.resolved_at - t.created_at, 1)}
        if fe:
            payload.update(four_eyes=True, proposed_by=fe["proposed_by"], approved_by=fe["approved_by"],
                           approval_note=fe["note"], value=fe["value"])
        blk = self.treewinder.record_event("human_si", payload, request_id=t.request_id, session_id=t.session_id,
                                           agent_id="human_si", verdict="HUMAN_OVERRIDE")
        r["ledger_block"] = {"index": blk.index, "hash": blk.hash}
        if self.memory is not None and t.session_id != "-":
            self.memory.append(t.session_id, "assistant", f"[Human SI, ticket {t.id}] {r['answer']}")
        return t.public()

    def _decide(self, t: Ticket, by: str, approved: bool, note: str) -> Dict[str, Any]:
        handler = self._handlers.get(t.action)
        try:
            outcome = handler(t, approved, by) if handler else {"applied": False, "detail": "no handler registered"}
        except Exception as exc:  # the decision is recorded even if acting on it fails
            outcome = {"applied": False, "detail": f"handler failed: {exc}"}
        t.resolution = {"by": by, "decision": "approved" if approved else "denied", "note": note[:500],
                        "outcome": outcome}
        blk = self.treewinder.record_event(
            "human_si", {"event": "approval", "ticket_id": t.id, "by": by, "action": t.action,
                         "decision": t.resolution["decision"], "details": t.details, "outcome": outcome,
                         "note": note[:500], "response_time_s": round(t.resolved_at - t.created_at, 1)},
            request_id=t.request_id, agent_id="human_si", verdict="APPROVED" if approved else "DENIED")
        t.resolution["ledger_block"] = {"index": blk.index, "hash": blk.hash}
        return t.public()

    # ------------------------------------------------------------- restore
    def _rebuild(self) -> None:
        """Restore the queue from the ledger (QUEUED blocks without a later HUMAN_OVERRIDE are still open,
        and a proposed four-eyes override without a later approve/reject is still PENDING_APPROVAL)."""
        for b in self.treewinder.ledger.blocks(kind="human_si", limit=10 ** 9, newest_first=False):
            p = b.payload
            if p.get("event") == "queued" and isinstance(p.get("ticket"), dict):
                try:
                    t = Ticket(**p["ticket"])
                except TypeError:
                    continue
                self._tickets[t.id] = t
                self._by_request[t.request_id] = t.id
            elif p.get("event") == "approval" and p.get("ticket_id") in self._tickets:
                t = self._tickets[p["ticket_id"]]
                t.status, t.resolved_at = "RESOLVED", b.ts
                t.resolution = {"by": p.get("by"), "decision": p.get("decision"), "note": p.get("note", ""),
                                "outcome": p.get("outcome"), "ledger_block": {"index": b.index, "hash": b.hash}}
            elif p.get("event") == "override_proposed" and p.get("ticket_id") in self._tickets:
                t = self._tickets[p["ticket_id"]]
                t.status = "PENDING_APPROVAL"
                t.pending = {**(p.get("pending") or {}), "ledger_block": {"index": b.index, "hash": b.hash}}
            elif p.get("event") == "override_rejected" and p.get("ticket_id") in self._tickets:
                t = self._tickets[p["ticket_id"]]
                t.status, t.pending = "OPEN", None
            elif p.get("event") == "override" and p.get("ticket_id") in self._tickets:
                t = self._tickets[p["ticket_id"]]
                t.status, t.resolved_at, t.pending = "RESOLVED", b.ts, None
                t.resolution = {"by": p.get("by"), "answer": p.get("human_answer"), "hamper": p.get("hamper"),
                                "note": p.get("note", ""), "overrode_warnings": p.get("overrode_warnings", False),
                                "ledger_block": {"index": b.index, "hash": b.hash}}
                if p.get("four_eyes"):
                    t.resolution["four_eyes"] = {"proposed_by": p.get("proposed_by"), "approved_by": p.get("approved_by"),
                                                 "value": p.get("value"), "note": p.get("approval_note", "")}
