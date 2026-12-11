"""
Business layer API (gifting platform, P0): a client's gifting requests, their proposals and their messages.

    POST /v1/requests                     structured brief -> runs the existing AI pipeline -> request + proposal
    GET  /v1/requests                     the caller's company's requests (admins: all), status filter + paging
    GET  /v1/requests/{id}                request, current proposal, message history
    GET  /v1/requests/{id}/proposals      every proposal version, newest first
    POST /v1/requests/{id}/messages       "ask for changes": free text through the same AI session
    POST /v1/requests/{id}/proposals/{pid}/swap   replace one item -> rules re-checked -> new proposal version
    POST /v1/requests/{id}/approve        approve the current proposal -> human_approval ledger block + receipt
    POST /v1/requests/{id}/cancel

The AI is reached ONLY through the existing /v1/chat handler (same Cyber Verse checks, caches, traffic gate,
organizer pool, CRAG and ledger). Nothing in the engine changes. A request is saved only after the pipeline
answered 200, so a security block or an overload leaves no half-made request behind.
"""
from __future__ import annotations

import enum
import json
import re
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, List, Optional

from anyio import to_thread


from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from ..engine import EdgeSIEngine, get_engine
from ..storage.business import BusinessError, Scope
from ..storage.models import GiftRequest, Proposal, RequestMessage, RequestStatus
from .deps import Principal, rate_limited, require_buyer

router = APIRouter(prefix="/v1/requests", tags=["requests"])

# ids are server-made ("gr_" + 12 hex); anything else is rejected with 422 before touching the database
RequestId = Annotated[str, Path(max_length=32, pattern=r"^gr_[0-9a-f]{6,24}$")]
ProposalId = Annotated[str, Path(max_length=32, pattern=r"^pr_[0-9a-f]{6,24}$")]


# ---------------------------------------------------------------- schemas
class Preference(str, enum.Enum):
    ECO_FRIENDLY = "eco_friendly"
    PLASTIC_FREE = "plastic_free"
    LOCALLY_MADE = "locally_made"
    HANDMADE = "handmade"


PREFERENCE_TEXT = {
    Preference.ECO_FRIENDLY: "eco-friendly",
    Preference.PLASTIC_FREE: "plastic-free",
    Preference.LOCALLY_MADE: "locally made",
    Preference.HANDMADE: "handmade",
}


def _normalise_preference(v: Any) -> Any:
    """Accept the labels a UI shows ("eco-friendly", "Locally made") as well as the canonical values."""
    if isinstance(v, str):
        return re.sub(r"[\s\-]+", "_", v.strip().lower())
    return v


class GiftBrief(BaseModel):
    model_config = {"extra": "forbid"}
    occasion: str = Field(..., min_length=1, max_length=80, examples=["Diwali"])
    recipients_count: int = Field(..., ge=1, le=100_000, examples=[120])
    budget_per_gift: float = Field(..., gt=0, le=10_000_000, description="INR per gift", examples=[1200])
    preferences: List[Preference] = Field(default_factory=list, max_length=4)
    notes: str = Field("", max_length=2000)

    @field_validator("preferences", mode="before")
    @classmethod
    def _labels(cls, v: Any) -> Any:
        return [_normalise_preference(x) for x in v] if isinstance(v, list) else v

    @field_validator("preferences")
    @classmethod
    def _unique(cls, v: List[Preference]) -> List[Preference]:
        return list(dict.fromkeys(v))

    @field_validator("occasion", "notes")
    @classmethod
    def _strip(cls, v: str) -> str:
        return " ".join(v.split())          # one line, no control characters smuggled into the prompt


class MessageIn(BaseModel):
    model_config = {"extra": "forbid"}
    text: str = Field(..., min_length=1, max_length=4000)


class SwapIn(BaseModel):
    model_config = {"extra": "forbid", "populate_by_name": True}
    remove: str = Field(..., alias="remove_id", min_length=2, max_length=16, pattern=r"^[A-Za-z0-9]+$",
                        description="Product id to take out (also accepted as `remove_id`)")
    add: str = Field(..., alias="add_id", min_length=2, max_length=16, pattern=r"^[A-Za-z0-9]+$",
                     description="Product id to put in (also accepted as `add_id`)")


class ApproveIn(BaseModel):
    model_config = {"extra": "forbid"}
    proposal_id: Optional[str] = Field(None, max_length=32, pattern=r"^pr_[0-9a-f]+$",
                                       description="Must be the current proposal; protects against approving a stale one")


class ProposalItemOut(BaseModel):
    product_id: str
    name: Optional[str] = None
    category: Optional[str] = None
    tags: List[str] = []
    unit_price: float
    qty_per_hamper: int = 1
    weight_g: float = 0
    carbon_saved_g: float = 0
    plastic_saved_g: float = 0
    image_url: Optional[str] = None


class ProposalOut(BaseModel):
    id: str
    request_id: str
    source: str
    items: List[ProposalItemOut]
    per_gift: float
    quantity: int
    order_total: float
    budget_used_pct: float
    co2_saved_g: float
    plastic_saved_g: float
    ledger_request_id: Optional[str]
    created_at: str


class MessageOut(BaseModel):
    id: int
    role: str
    author: str
    content: str
    proposal_id: Optional[str]
    created_at: str


class RequestOut(BaseModel):
    id: str
    company: str
    created_by: str
    occasion: str
    recipients_count: int
    budget_per_gift: float
    preferences: List[str]
    notes: str
    status: str
    session_id: Optional[str]
    human_si_ticket_id: Optional[str]
    current_proposal: Optional[ProposalOut]
    created_at: str
    updated_at: str


class RequestDetailOut(RequestOut):
    messages: List[MessageOut]


class RequestListOut(BaseModel):
    items: List[RequestOut]
    total: int
    limit: int
    offset: int


class ReceiptOut(BaseModel):
    ledger_request_id: str
    block_index: int
    block_hash: str
    prev_hash: str
    signed: bool
    approved_at: str


class ApproveOut(BaseModel):
    request_id: str
    proposal_id: str
    status: str
    receipt: ReceiptOut


# ---------------------------------------------------------------- helpers
def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _proposal_out(p: Optional[Proposal]) -> Optional[ProposalOut]:
    if p is None:
        return None
    return ProposalOut(id=p.id, request_id=p.request_id, source=p.source.value,
                       items=[ProposalItemOut(**i) for i in p.items], per_gift=p.per_gift, quantity=p.quantity,
                       order_total=p.order_total, budget_used_pct=p.budget_used_pct, co2_saved_g=p.co2_saved_g,
                       plastic_saved_g=p.plastic_saved_g, ledger_request_id=p.ledger_request_id,
                       created_at=_iso(p.created_at))


def _request_fields(gr: GiftRequest) -> Dict[str, Any]:
    return dict(id=gr.id, company=gr.company, created_by=gr.created_by, occasion=gr.occasion,
                recipients_count=gr.recipients_count, budget_per_gift=gr.budget_per_gift,
                preferences=list(gr.preferences or []), notes=gr.notes, status=gr.status.value,
                session_id=gr.session_id, human_si_ticket_id=gr.human_si_ticket_id,
                current_proposal=_proposal_out(gr.current_proposal), created_at=_iso(gr.created_at),
                updated_at=_iso(gr.updated_at))


def _message_out(m: RequestMessage) -> MessageOut:
    return MessageOut(id=m.id, role=m.role, author=m.author, content=m.content, proposal_id=m.proposal_id,
                      created_at=_iso(m.created_at))


def _detail(gr: GiftRequest) -> RequestDetailOut:
    return RequestDetailOut(**_request_fields(gr), messages=[_message_out(m) for m in gr.messages])


def _scope(user: Principal, engine: EdgeSIEngine) -> Scope:
    u = engine.users.get(user.username)
    return Scope(username=user.username, company=(u.company if u else "") or "", is_admin=user.is_admin)


def _raise(exc: BusinessError):
    detail: Any = exc.message if not exc.extra else {"error": exc.message, **exc.extra}
    raise HTTPException(exc.status, detail)


def brief_to_prompt(b: GiftBrief) -> str:
    """The structured brief as the sentence the existing parser and gifting agent already understand."""
    budget = f"{b.budget_per_gift:.0f}" if b.budget_per_gift == int(b.budget_per_gift) else f"{b.budget_per_gift:.2f}"
    text = f"I need {b.recipients_count} {b.occasion} gift hampers for ₹{budget} each."
    if b.preferences:
        text += " Preferences: " + ", ".join(PREFERENCE_TEXT[p] for p in b.preferences) + "."
    if b.notes:
        text += f" Notes: {b.notes}"
    return text


def request_prompt(gr: GiftRequest) -> str:
    """A stored request as its brief sentence (what the hamper checker reads for eco / budget intent)."""
    return brief_to_prompt(GiftBrief(occasion=gr.occasion, recipients_count=gr.recipients_count,
                                     budget_per_gift=gr.budget_per_gift, preferences=list(gr.preferences or []),
                                     notes=gr.notes))


async def _run_ai(prompt: str, session_id: Optional[str], request: Request, user: Principal,
                  engine: EdgeSIEngine) -> Dict[str, Any]:
    """One turn of the EXISTING /v1/chat pipeline. A non-200 answer (security block, overload) is passed
    back to the caller unchanged, as /v1/chat would have answered it."""
    from .server import ChatRequest, chat          # lazy: server.py includes this router
    resp = await chat(ChatRequest(prompt=prompt, session_id=session_id), request, user, engine)
    body = json.loads(bytes(resp.body))
    if resp.status_code != 200:
        headers = {k: v for k, v in resp.headers.items() if k.lower() in ("retry-after", "x-edge-lane")}
        raise _Passthrough(JSONResponse(status_code=resp.status_code, content=body, headers=headers))
    return body


class _Passthrough(Exception):
    def __init__(self, response: JSONResponse):
        self.response = response


# ---------------------------------------------------------------- endpoints
@router.post("", status_code=201, response_model=RequestDetailOut,
             responses={403: {"description": "blocked by the Cyber Verse"}, 429: {}, 503: {}})
async def create_request(brief: GiftBrief, request: Request, response: Response,
                         user: Principal = Depends(rate_limited), engine: EdgeSIEngine = Depends(get_engine)):
    """Start a gifting request from the structured brief. Runs the AI concierge once and returns the saved
    request with its first proposal (status `ready`), or status `with_team` if the AI escalated it."""
    scope = _scope(user, engine)
    prompt = brief_to_prompt(brief)
    try:
        ai = await _run_ai(prompt, None, request, user, engine)
    except _Passthrough as p:
        return p.response
    request_id = await to_thread.run_sync(lambda: engine.business.create_from_ai(
        scope=scope, occasion=brief.occasion, recipients_count=brief.recipients_count,
        budget_per_gift=brief.budget_per_gift, preferences=[p.value for p in brief.preferences],
        notes=brief.notes, brief_text=prompt, ai=ai))
    gr = await to_thread.run_sync(lambda: engine.business.get(scope=scope, request_id=request_id))
    response.headers["Location"] = f"/v1/requests/{gr.id}"
    return _detail(gr)


@router.get("", response_model=RequestListOut)
def list_requests(status: Optional[RequestStatus] = Query(None), company: Optional[str] = Query(None, max_length=120,
                  description="Admins only"), limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                  user: Principal = Depends(require_buyer), engine: EdgeSIEngine = Depends(get_engine)):
    """Newest first. Buyers see their own company's requests only; admins see all (optionally one company)."""
    rows, total = engine.business.list(scope=_scope(user, engine), status=status, company=company,
                                       limit=limit, offset=offset)
    return RequestListOut(items=[RequestOut(**_request_fields(r)) for r in rows], total=total,
                          limit=limit, offset=offset)


@router.get("/{request_id}", response_model=RequestDetailOut)
def get_request(request_id: RequestId, user: Principal = Depends(require_buyer), engine: EdgeSIEngine = Depends(get_engine)):
    try:
        return _detail(engine.business.get(scope=_scope(user, engine), request_id=request_id))
    except BusinessError as exc:
        _raise(exc)


@router.get("/{request_id}/proposals", response_model=List[ProposalOut])
def list_proposals(request_id: RequestId, user: Principal = Depends(require_buyer),
                   engine: EdgeSIEngine = Depends(get_engine)):
    try:
        return [_proposal_out(p) for p in engine.business.proposals(scope=_scope(user, engine), request_id=request_id)]
    except BusinessError as exc:
        _raise(exc)


@router.post("/{request_id}/messages", response_model=RequestDetailOut,
             responses={403: {}, 404: {}, 409: {}, 429: {}, 503: {}})
async def send_message(request_id: RequestId, body: MessageIn, request: Request, user: Principal = Depends(rate_limited),
                       engine: EdgeSIEngine = Depends(get_engine)):
    """Ask the concierge for changes in free text. Runs in the request's own AI session, so it keeps the
    context. A new hamper becomes the current proposal; an escalation moves the request to `with_team`."""
    scope = _scope(user, engine)
    try:
        session_id, created_by = await to_thread.run_sync(
            lambda: engine.business.check_open(scope=scope, request_id=request_id))
    except BusinessError as exc:
        _raise(exc)
    if session_id and created_by != user.username and not user.is_admin:
        # the AI session is bound to the person who started the request (/v1/chat enforces this too)
        raise HTTPException(403, "only the person who started this request can ask the concierge for changes")
    try:
        ai = await _run_ai(body.text, session_id, request, user, engine)
    except _Passthrough as p:
        return p.response
    try:
        await to_thread.run_sync(lambda: engine.business.add_ai_turn(scope=scope, request_id=request_id,
                                                                     text=body.text, ai=ai))
        return _detail(await to_thread.run_sync(lambda: engine.business.get(scope=scope, request_id=request_id)))
    except BusinessError as exc:
        _raise(exc)


@router.post("/{request_id}/proposals/{proposal_id}/swap", status_code=201, response_model=ProposalOut,
             responses={404: {}, 409: {"description": "stale proposal, or the swap breaks a rule (see `warnings`)"},
                        422: {}})
def swap_item(request_id: RequestId, proposal_id: ProposalId, body: SwapIn, response: Response,
              user: Principal = Depends(rate_limited), engine: EdgeSIEngine = Depends(get_engine)):
    """Swap one product of the current proposal for another. The new hamper is re-checked with the same
    checker Human SI uses (budget per gift, eco intent, stock for every recipient) plus the request's tag
    rules (locally made / handmade / no plastic). Valid -> saved as a new
    proposal version (`source: client`) and returned; any broken rule -> 409 with `warnings`, nothing saved."""
    from ..human_si.queue import HumanSIError
    from ..tools.hamper_optimizer import tag_set, tags_allowed
    from ..tools.parsing import parse_tag_constraints

    def price(gr: GiftRequest, ids: List[str]) -> Dict[str, Any]:
        prompt = request_prompt(gr)
        try:
            priced = engine.human_si.build_hamper(prompt, ids, quantity=gr.recipients_count,
                                                  budget=gr.budget_per_gift)
        except HumanSIError as exc:
            raise BusinessError(getattr(exc, "status", 422) or 422, str(exc))
        # the same tag rules the AI had to follow ("locally made", "no plastic") bind a swap too
        require, banned = (tag_set(t) for t in parse_tag_constraints(prompt))
        off = [pid for pid in ids if engine.products.get(pid)
               and not tags_allowed(engine.products.get(pid).tags, require, banned)]
        if off:
            priced["warnings"].append(f"request needs tags {sorted(require)} and excludes {sorted(banned)}; "
                                      f"these products don't fit: {off}")
        return priced

    def product(pid: str) -> Optional[Dict[str, Any]]:
        p = engine.products.get(pid)
        return p.to_dict() if p else None

    try:
        new = engine.business.swap(scope=_scope(user, engine), request_id=request_id, proposal_id=proposal_id,
                                   remove=body.remove, add=body.add, price=price, product=product)
    except BusinessError as exc:
        _raise(exc)
    response.headers["Location"] = f"/v1/requests/{request_id}/proposals"
    return _proposal_out(new)


@router.post("/{request_id}/approve", response_model=ApproveOut, responses={404: {}, 409: {}})
def approve_request(request_id: RequestId, body: Optional[ApproveIn] = None, user: Principal = Depends(require_buyer),
                    engine: EdgeSIEngine = Depends(get_engine)):
    """Approve the current proposal: writes a `human_approval` block to the Treewinder ledger and returns
    its receipt. 409 if the request isn't ready, or `proposal_id` is not the current proposal."""
    scope = _scope(user, engine)

    def write_ledger(gr: GiftRequest, p: Proposal) -> Dict[str, Any]:
        b = engine.treewinder.record_event("human_approval", {
            "gift_request_id": gr.id, "proposal_id": p.id, "approved_by": user.username, "company": gr.company,
            "per_gift": p.per_gift, "quantity": p.quantity, "order_total": p.order_total,
            "product_ids": [i.get("product_id") for i in p.items], "ai_request_id": p.ledger_request_id,
        }, request_id=gr.id, session_id=gr.session_id or "-", verdict="APPROVED")
        return {"ledger_request_id": gr.id, "block_index": b.index, "block_hash": b.hash, "prev_hash": b.prev_hash,
                "signed": b.signed, "approved_at": _iso(b.ts)}

    try:
        out = engine.business.approve(scope=scope, request_id=request_id,
                                      proposal_id=body.proposal_id if body else None, write_ledger=write_ledger)
    except BusinessError as exc:
        _raise(exc)
    return ApproveOut(request_id=out["request_id"], proposal_id=out["proposal_id"], status="approved",
                      receipt=ReceiptOut(**out["receipt"]))


@router.post("/{request_id}/cancel", response_model=RequestDetailOut, responses={404: {}, 409: {}})
def cancel_request(request_id: RequestId, user: Principal = Depends(require_buyer), engine: EdgeSIEngine = Depends(get_engine)):
    scope = _scope(user, engine)
    try:
        engine.business.cancel(scope=scope, request_id=request_id)
        return _detail(engine.business.get(scope=scope, request_id=request_id))
    except BusinessError as exc:
        _raise(exc)
