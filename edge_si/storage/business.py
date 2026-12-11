"""
Business layer storage (gifting platform, P0): gift requests, their proposals and their messages.

Every public method is ONE unit of work (Database.orm(): commit on success, rollback on any error,
session always closed). Reads that return a request with its proposal/messages load them with
selectinload, so a page of N requests costs 2 queries, never N+1.

This module never touches the AI engine: the API layer runs the existing /v1/chat pipeline and hands
the result here to be recorded.
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session as OrmSession, selectinload

from .models import GiftRequest, Proposal, ProposalSource, RequestMessage, RequestStatus
from .store import Database

# statuses in which the client can still change or approve the request
OPEN_STATUSES = (RequestStatus.CURATING, RequestStatus.READY, RequestStatus.WITH_TEAM, RequestStatus.TEAM_REPLIED)
APPROVABLE = (RequestStatus.READY, RequestStatus.TEAM_REPLIED)


class BusinessError(Exception):
    """Maps to an HTTP status in the API layer."""

    def __init__(self, status: int, message: str, **extra: Any):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


@dataclass(frozen=True)
class Scope:
    """Who may see what. Admins see everything; a buyer sees their company's requests, or only their own
    when their account has no company."""
    username: str
    company: str
    is_admin: bool

    def where(self, stmt):
        if self.is_admin:
            return stmt
        if self.company:
            return stmt.where(GiftRequest.company == self.company)
        return stmt.where(GiftRequest.created_by == self.username)


# ---------------------------------------------------------------- hamper -> proposal
def proposal_fields_from_hamper(hamper: Dict[str, Any], quantity_fallback: int) -> Optional[Dict[str, Any]]:
    """The gifting agent's hamper JSON -> Proposal columns. None when there is no usable hamper
    (infeasible, empty, or a non-gifting answer)."""
    if not isinstance(hamper, dict) or not hamper.get("selected"):
        return None
    if hamper.get("status") not in (None, "optimal", "feasible"):
        return None
    items = []
    for p in hamper["selected"]:
        items.append({
            "product_id": p.get("id"), "name": p.get("name"), "category": p.get("category"),
            "tags": list(p.get("tags") or []), "unit_price": float(p.get("price") or 0),
            "qty_per_hamper": int(p.get("qty") or 1), "weight_g": float(p.get("weight_g") or 0),
            "carbon_saved_g": float(p.get("carbon_saved_g") or 0),
            "plastic_saved_g": float(p.get("plastic_saved_g") or 0),
            "image_url": p.get("image_url"),
        })
    per_gift = float(hamper.get("total_price") or sum(i["unit_price"] * i["qty_per_hamper"] for i in items))
    quantity = int(hamper.get("quantity") or quantity_fallback or 1)
    budget = float(hamper.get("budget") or 0)
    plastic = hamper.get("total_plastic_saved_g")
    if plastic is None:
        plastic = sum(i["plastic_saved_g"] * i["qty_per_hamper"] for i in items)
    return {
        "items": items,
        "per_gift": round(per_gift, 2),
        "quantity": quantity,
        "order_total": round(float(hamper.get("order_total") or per_gift * quantity), 2),
        "budget_used_pct": float(hamper.get("budget_used_pct")
                                 or (round(100 * per_gift / budget, 1) if budget else 0.0)),
        "co2_saved_g": float(hamper.get("total_carbon_saved_g")
                             or sum(i["carbon_saved_g"] * i["qty_per_hamper"] for i in items)),
        "plastic_saved_g": float(plastic),
    }


def hamper_from_chat(d: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    data = ((d.get("result") or {}).get("data") or {})
    h = data.get("hamper")
    return h if isinstance(h, dict) else None


# ---------------------------------------------------------------- store
class BusinessStore:
    def __init__(self, db: Database, clock: Callable[[], float] = time.time):
        self.db = db
        self.clock = clock

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _get(s: OrmSession, scope: Scope, request_id: str, *, for_update: bool = False,
             with_messages: bool = False) -> GiftRequest:
        stmt = select(GiftRequest).where(GiftRequest.id == request_id).options(
            selectinload(GiftRequest.current_proposal))
        if with_messages:
            stmt = stmt.options(selectinload(GiftRequest.messages))
        if for_update:
            stmt = stmt.with_for_update()          # Postgres row lock; SQLite is already serialised
        gr = s.execute(scope.where(stmt)).scalar_one_or_none()
        if gr is None:
            # 404 for "not yours" too, so request ids can't be probed across companies
            raise BusinessError(404, "gift request not found")
        return gr

    def _add_message(self, s: OrmSession, gr: GiftRequest, role: str, author: str, content: str,
                     proposal_id: Optional[str] = None, now: Optional[float] = None) -> None:
        s.add(RequestMessage(request_id=gr.id, role=role, author=author[:64], content=content,
                             proposal_id=proposal_id, created_at=now or self.clock()))

    def _add_proposal(self, s: OrmSession, gr: GiftRequest, fields: Dict[str, Any], source: ProposalSource,
                      ledger_request_id: Optional[str], now: float) -> Proposal:
        p = Proposal(id=new_id("pr"), request_id=gr.id, source=source, ledger_request_id=ledger_request_id,
                     created_at=now, **fields)
        s.add(p)
        gr.current_proposal_id = p.id
        return p

    def _apply_ai_result(self, s: OrmSession, gr: GiftRequest, d: Dict[str, Any], now: float) -> Optional[Proposal]:
        """Record one AI pipeline answer on the request: the AI message, a proposal if it built a hamper,
        and the status (ready / with_team)."""
        if d.get("session_id"):
            gr.session_id = d["session_id"]
        proposal = None
        fields = proposal_fields_from_hamper(hamper_from_chat(d) or {}, gr.recipients_count)
        if fields and not d.get("needs_human"):
            proposal = self._add_proposal(s, gr, fields, ProposalSource.AI, d.get("request_id"), now)
            gr.status = RequestStatus.READY
        if d.get("needs_human"):
            gr.status = RequestStatus.WITH_TEAM
            ticket = (d.get("human_si") or {}).get("ticket_id")
            if ticket:
                gr.human_si_ticket_id = ticket
        self._add_message(s, gr, "ai", "concierge", str(d.get("answer") or ""),
                          proposal.id if proposal else None, now)
        gr.updated_at = now
        return proposal

    # ------------------------------------------------------------ commands
    def create_from_ai(self, *, scope: Scope, occasion: str, recipients_count: int, budget_per_gift: float,
                       preferences: List[str], notes: str, brief_text: str, ai: Dict[str, Any]) -> str:
        """Save a new request with its first AI answer (called only after the pipeline answered 200)."""
        now = self.clock()
        with self.db.orm() as s:
            gr = GiftRequest(id=new_id("gr"), company=scope.company, created_by=scope.username, occasion=occasion,
                             recipients_count=recipients_count, budget_per_gift=budget_per_gift,
                             preferences=list(preferences), notes=notes, status=RequestStatus.CURATING,
                             created_at=now, updated_at=now)
            s.add(gr)
            s.flush()
            self._add_message(s, gr, "client", scope.username, brief_text, now=now)
            self._apply_ai_result(s, gr, ai, now)
            return gr.id

    def add_ai_turn(self, *, scope: Scope, request_id: str, text: str, ai: Dict[str, Any]) -> None:
        now = self.clock()
        with self.db.orm() as s:
            gr = self._get(s, scope, request_id, for_update=True)
            if gr.status not in OPEN_STATUSES:
                raise BusinessError(409, f"request is {gr.status.value}; it can't be changed")
            self._add_message(s, gr, "client", scope.username, text, now=now)
            self._apply_ai_result(s, gr, ai, now)

    def check_open(self, *, scope: Scope, request_id: str) -> Tuple[Optional[str], str]:
        """Before running the AI for a follow-up: the request must exist for this caller and be open.
        Returns (session_id, created_by)."""
        with self.db.orm() as s:
            gr = self._get(s, scope, request_id)
            if gr.status not in OPEN_STATUSES:
                raise BusinessError(409, f"request is {gr.status.value}; it can't be changed")
            return gr.session_id, gr.created_by

    def approve(self, *, scope: Scope, request_id: str, proposal_id: Optional[str],
                write_ledger: Callable[[GiftRequest, Proposal], Dict[str, Any]]) -> Dict[str, Any]:
        """Approve the current proposal. The ledger block is written inside the unit of work: if it fails,
        nothing is approved."""
        now = self.clock()
        with self.db.orm() as s:
            gr = self._get(s, scope, request_id, for_update=True)
            if gr.status not in APPROVABLE:
                raise BusinessError(409, f"request is {gr.status.value}; only a ready proposal can be approved")
            current = gr.current_proposal
            if current is None:
                raise BusinessError(409, "request has no proposal to approve")
            if proposal_id and proposal_id != current.id:
                raise BusinessError(409, "that proposal is no longer the current one", current_proposal_id=current.id)
            receipt = write_ledger(gr, current)
            gr.status = RequestStatus.APPROVED
            gr.updated_at = now
            self._add_message(s, gr, "system", scope.username,
                              f"Proposal {current.id} approved by {scope.username}.", current.id, now)
            return {"request_id": gr.id, "proposal_id": current.id, "receipt": receipt}

    def swap(self, *, scope: Scope, request_id: str, proposal_id: str, remove: str, add: str,
             price: Callable[[GiftRequest, List[str]], Dict[str, Any]],
             product: Callable[[str], Optional[Dict[str, Any]]]) -> Proposal:
        """Replace one item of the current proposal and save the result as a NEW proposal version.
        `price` is the existing Human SI hamper checker (budget, eco, stock); any warning -> 409, nothing saved."""
        now = self.clock()
        remove, add = remove.strip().upper(), add.strip().upper()
        with self.db.orm() as s:
            gr = self._get(s, scope, request_id, for_update=True)
            if gr.status not in APPROVABLE:
                raise BusinessError(409, f"request is {gr.status.value}; only a ready proposal can be edited")
            current = gr.current_proposal
            if current is None or current.id != proposal_id:
                raise BusinessError(409, "that proposal is no longer the current one",
                                    current_proposal_id=current.id if current else None)
            ids = [str(i.get("product_id", "")).upper() for i in current.items]
            if remove not in ids:
                raise BusinessError(422, f"{remove} is not in this proposal", product_ids=ids)
            if add in ids:
                raise BusinessError(422, f"{add} is already in this proposal", product_ids=ids)
            new_ids = [add if pid == remove else pid for pid in ids]
            priced = price(gr, new_ids)                      # raises BusinessError(422) for unknown ids
            if priced["warnings"]:
                raise BusinessError(409, "the swap breaks this request's rules", warnings=priced["warnings"])
            items = []
            for pid in new_ids:
                p = product(pid) or {}
                items.append({"product_id": pid, "name": p.get("name"), "category": p.get("category"),
                              "tags": list(p.get("tags") or []), "unit_price": float(p.get("price") or 0),
                              "qty_per_hamper": 1, "weight_g": float(p.get("weight_g") or 0),
                              "carbon_saved_g": float(p.get("carbon_saved_g") or 0),
                              "plastic_saved_g": float(p.get("plastic_saved_g") or 0), "image_url": p.get("image_url")})
            per_gift = float(priced["unit_price"])
            fields = {
                "items": items, "per_gift": per_gift, "quantity": int(priced["quantity"]),
                "order_total": float(priced["order_total"]),
                "budget_used_pct": round(100 * per_gift / gr.budget_per_gift, 1) if gr.budget_per_gift else 0.0,
                "co2_saved_g": sum(i["carbon_saved_g"] for i in items),
                "plastic_saved_g": sum(i["plastic_saved_g"] for i in items),
            }
            new = self._add_proposal(s, gr, fields, ProposalSource.CLIENT, None, now)
            gr.status = RequestStatus.READY
            gr.updated_at = now
            self._add_message(s, gr, "system", scope.username,
                              f"{scope.username} swapped {remove} for {add}.", new.id, now)
            return new

    def cancel(self, *, scope: Scope, request_id: str) -> None:
        now = self.clock()
        with self.db.orm() as s:
            gr = self._get(s, scope, request_id, for_update=True)
            if gr.status not in OPEN_STATUSES:
                raise BusinessError(409, f"request is {gr.status.value}; it can't be cancelled")
            gr.status = RequestStatus.CANCELLED
            gr.updated_at = now
            self._add_message(s, gr, "system", scope.username, f"Request cancelled by {scope.username}.", now=now)

    # ------------------------------------------------------------ queries
    def list(self, *, scope: Scope, status: Optional[RequestStatus], company: Optional[str],
             limit: int, offset: int) -> Tuple[List[GiftRequest], int]:
        with self.db.orm() as s:
            base = scope.where(select(GiftRequest))
            if status is not None:
                base = base.where(GiftRequest.status == status)
            if company and scope.is_admin:
                base = base.where(GiftRequest.company == company)
            total = s.execute(select(func.count()).select_from(base.order_by(None).subquery())).scalar_one()
            rows = s.execute(base.options(selectinload(GiftRequest.current_proposal))
                             .order_by(GiftRequest.created_at.desc(), GiftRequest.id)
                             .limit(limit).offset(offset)).scalars().all()
            return list(rows), int(total)

    def get(self, *, scope: Scope, request_id: str) -> GiftRequest:
        with self.db.orm() as s:
            return self._get(s, scope, request_id, with_messages=True)

    def proposals(self, *, scope: Scope, request_id: str) -> List[Proposal]:
        with self.db.orm() as s:
            self._get(s, scope, request_id)
            return list(s.execute(select(Proposal).where(Proposal.request_id == request_id)
                                  .order_by(Proposal.created_at.desc(), Proposal.id)).scalars().all())

    def counts(self) -> Dict[str, int]:
        with self.db.orm() as s:
            return {m.__tablename__: int(s.execute(select(func.count()).select_from(m)).scalar_one())
                    for m in (GiftRequest, Proposal, RequestMessage)}
