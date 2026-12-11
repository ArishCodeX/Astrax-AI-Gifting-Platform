"""
Edge SI FastAPI server: every layer of the architecture (Parts 1-8) behind one API.

Run from the astrax folder:
    python run_server.py        (or: python main.py --help)
Then open http://127.0.0.1:8000/docs
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Any, Dict, List, Optional

import copy
import threading
from collections import Counter
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, Field

from .. import __version__
from ..agents.catalog import AgentProfile
from ..engine import EdgeSIEngine, get_engine
from ..human_si.queue import HumanSIError
from ..cyber_verse.base import CyberRequest
from ..security.auth import AuthError
from ..traffic.agent_locks import AgentBusy
from ..traffic.gate import Overloaded
from ..traffic.monitor import TrafficMiddleware
from anyio import to_thread
from .body_limit import BodyLimits, BodySizeLimitMiddleware
from .deps import Principal, client_ip, current_user, rate_limited, require_admin, require_buyer

@asynccontextmanager
async def lifespan(_app: FastAPI):
    engine = get_engine()
    # sandbox warm-up, DevOps, Zenith, and the three verses: Cyber (base), AD (left), Dynamic (right)
    engine.start_verses()
    print("[edge_si] architecture online:")
    for layer, line in engine.boot_report().items():
        print(f"[edge_si]   part {layer:<14} {line}")
    print(f"[edge_si]   {engine.apex.boot_line()}")
    print(f"[edge_si]   {engine.infra_line()}")
    yield
    engine.stop_verses()


app = FastAPI(
    lifespan=lifespan,
    title="Edge SI Architecture",
    version=__version__,
    description="Hierarchical agentic backend: cached vector layer, semantic KV-style routing, "
    "per-agent CRAG, Treewinder ledger, Organizer LLM, Antibot, tri-traffic and Human SI edge layer.",
)


app.add_middleware(TrafficMiddleware, engine_provider=lambda: get_engine())


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.exception_handler(AgentBusy)
async def _agent_busy(_request: Request, exc: AgentBusy):
    """A session / agent lock that could not be had in time: 503 + Retry-After, never a 500."""
    return JSONResponse({"detail": str(exc)}, status_code=503, headers={"Retry-After": "10"})


# P0: body size limits. Added last, so it is the OUTERMOST middleware: Content-Length is checked
# before anything (traffic monitor, security headers, FastAPI's JSON parser) reads the body.
app.add_middleware(BodySizeLimitMiddleware, limits=lambda: BodyLimits.from_config(get_engine().cfg))


# ------------------------------------------------------------------ schemas
class RouteRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=8000, examples=["I need 500 eco-friendly welcome kits for $50 each"])
    metadata: Optional[Dict[str, Any]] = None


class CandidateOut(BaseModel):
    agent_id: str
    semantic: float
    lexical: float
    prior: float
    total: float


class RouteResponse(BaseModel):
    agent_id: str
    confidence: float
    source: str
    route_path: List[str]
    cache_entry_id: Optional[str]
    matched_prompt: Optional[str]
    similarity: Optional[float]
    candidates: List[CandidateOut]
    metadata: Dict[str, Any]
    latency_ms: float


class CorrectionRequest(BaseModel):
    cache_entry_id: str
    correct_agent_id: str
    reason: str = ""


class ChatRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=8000, examples=["I need 500 eco-friendly welcome kits for $50 each"])
    session_id: Optional[str] = Field(None, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")


class AgentIn(BaseModel):
    id: str
    name: str
    description: str
    keywords: List[str] = []
    examples: List[str] = []
    tools: List[str] = []
    sensitivity: str = "standard"


# ---------------------------------------------------------------- endpoints
@app.get("/health")
def health(engine: EdgeSIEngine = Depends(get_engine)):
    return {
        "status": "ok",
        "version": __version__,
        "embedder": engine.embedder.name,
        "embedding_dim": engine.embedder.dim,
        "agents": len(engine.catalog.all()),
        "cached_prompts": len(engine.cache),
        "llm": {"provider": engine.llm.provider, "model": engine.llm.model},
    }


@app.post("/v1/route", response_model=RouteResponse)
def route(req: RouteRequest, _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """Embed the prompt, try the semantic KV route cache, else hybrid-match an agent and cache the route."""
    scan = engine.antibot.scan(req.prompt)
    if scan.blocked:
        engine.security_event("prompt_injection", {"path": "/v1/route", "risk": scan.risk,
                                                   "categories": scan.categories}, user_id=_user.username)
        raise HTTPException(403, {"message": "blocked by Antibot", "security": scan.to_dict()})
    decision = engine.router.route(scan.sanitized_prompt, user_id=_user.username, extra_metadata=req.metadata)
    return asdict(decision)


@app.post("/v1/route/correct")
def correct_route(req: CorrectionRequest, _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """Fix a cached route (used later by CRAG, the Organizer and the Human SI layer)."""
    try:
        ok = engine.router.correct_route(req.cache_entry_id, req.correct_agent_id, req.reason)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not ok:
        raise HTTPException(404, "cache entry not found")
    engine.treewinder.record_event("correction", {"cache_entry_id": req.cache_entry_id, "reason": req.reason,
                                                  "source": "api"}, agent_id=req.correct_agent_id)
    return {"status": "corrected", "cache_entry_id": req.cache_entry_id, "agent_id": req.correct_agent_id}


@app.get("/v1/cache/stats")
def cache_stats(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    return engine.cache.summary()


@app.get("/v1/cache/entries")
def cache_entries(limit: int = 50, _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    entries = sorted(engine.cache.entries(), key=lambda e: e.last_used, reverse=True)[: max(1, min(limit, 500))]
    return [asdict(e) for e in entries]


@app.delete("/v1/cache/entries/{entry_id}")
def delete_cache_entry(entry_id: str, _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    if not engine.cache.remove(entry_id):
        raise HTTPException(404, "cache entry not found")
    return {"status": "deleted", "id": entry_id}


# ------------------------------------------------------------ Part 2: Organizer
@app.post("/v1/chat")
async def chat(req: ChatRequest, request: Request, user: Principal = Depends(rate_limited),
               engine: EdgeSIEngine = Depends(get_engine)):
    """Full pipeline with tri-traffic lanes:
      FAST     secondary cached organizer answers instantly (no LLM, no slot needed)
      COALESCE a similar request is already running -> wait for it, then answer from cache
      STANDARD / SLOW  Antibot -> router -> Organizer -> agent + CRAG -> global CRAG -> ledger,
               inside a traffic-gate slot (slow lane = FIFO overflow queue; 503 when even that is full)
    Buyers and admins. The caller's identity comes from the JWT, never from the request body."""
    if req.session_id and not engine.memory.claim(req.session_id, user.username) and not user.is_admin:
        raise HTTPException(403, "this session belongs to another user")
    sec, mon = engine.secondary, engine.monitor

    # ---- Cyber Triangle Verse: 10 security agents BEFORE the FAST lane and the traffic gate
    cv = None
    prompt = req.prompt
    if engine.cfg.cyber_enabled:
        cv = await to_thread.run_sync(engine.cyber.inspect, CyberRequest(
            user_id=user.username, role=user.role, ip=client_ip(request), prompt=req.prompt,
            session_id=req.session_id, path="/v1/chat"))
        if not cv.allowed:
            headers = {"Retry-After": str(cv.retry_after)} if cv.retry_after else {}
            return JSONResponse(status_code=cv.status, headers=headers, content={
                "detail": cv.reason, "request_id": cv.request_id,
                "security": {"verdict": "BLOCKED", "source": "cyber_verse", "blocked_by": cv.blocked_by}})
        engine.cyber.redeem_pass(cv)          # single-use ingress pass, checked before the gate
        prompt = cv.prompt                    # personal data already redacted

    def finish(d: dict, lane: str):
        mon.lane(lane)
        d["lane"] = lane
        if not req.session_id:
            engine.memory.claim(d["session_id"], user.username)
        if cv is not None:
            d = engine.cyber.egress(cv, d)    # DLP on the answer, strikes, trust, audit
        if d.get("blocked"):
            return JSONResponse(status_code=403, content={"detail": d["answer"], "request_id": d["request_id"],
                                                          "security": d["security"]}, headers={"X-Edge-Lane": lane})
        return JSONResponse(content=d, headers={"X-Edge-Lane": lane})

    hit = await to_thread.run_sync(sec.lookup, prompt, req.session_id, user.username)
    if hit:
        return finish(hit, "fast")

    leader, flight = sec.join_flight(prompt, req.session_id)
    if not leader:
        await to_thread.run_sync(flight.done.wait, sec.follower_timeout)
        hit = await to_thread.run_sync(sec.lookup, prompt, req.session_id, user.username)
        if hit:
            return finish(hit, "coalesced")
    try:
        async with engine.gate.slot() as lane:            # admitted (standard) or after queueing (slow)
            async with engine.pool.lease() as sub_org:    # any free sub-organizer of the pool
                d = await to_thread.run_sync(sec.compute, prompt, req.session_id, user.username, sub_org)
    except Overloaded as exc:
        mon.lane("shed")
        raise HTTPException(503, str(exc), headers={"Retry-After": str(exc.retry_after), "X-Edge-Lane": "shed"})
    except AgentBusy as exc:
        mon.lane("shed")
        raise HTTPException(503, str(exc), headers={"Retry-After": "10", "X-Edge-Lane": "shed"})
    finally:
        if leader:
            sec.land(flight)
    return finish(d, lane)


@app.get("/v1/llm/status")
def llm_status(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """Which model is active, whether Ollama is reachable, and total tokens used."""
    return engine.llm.health()


@app.get("/v1/sessions/{session_id}")
def get_session(session_id: str, user: Principal = Depends(require_buyer), engine: EdgeSIEngine = Depends(get_engine)):
    if engine.memory.owner(session_id) not in (None, user.username) and not user.is_admin:
        raise HTTPException(403, "this session belongs to another user")
    return [m.to_dict() for m in engine.memory.history(session_id)]


@app.delete("/v1/sessions/{session_id}")
def clear_session(session_id: str, user: Principal = Depends(require_buyer), engine: EdgeSIEngine = Depends(get_engine)):
    if engine.memory.owner(session_id) not in (None, user.username) and not user.is_admin:
        raise HTTPException(403, "this session belongs to another user")
    if not engine.memory.clear(session_id):
        raise HTTPException(404, "session not found")
    return {"status": "cleared", "session_id": session_id}


# --------------------------------------------------------- Part 3: tools + data
class HamperToolRequest(BaseModel):
    model_config = {"extra": "forbid"}
    max_budget: float = Field(..., gt=0, description="per-hamper budget in INR")
    quantity: int = Field(1, ge=1)
    eco_only: bool = True
    min_items: int = Field(3, ge=1)
    max_items: int = Field(6, ge=1)
    max_weight_g: Optional[float] = None
    exclude: List[str] = Field(default_factory=list, max_length=100)
    require_tags: List[str] = Field(default_factory=list, max_length=20,
                                    description="every item must carry these catalogue tags, e.g. ['local']")
    exclude_tags: List[str] = Field(default_factory=list, max_length=20,
                                    description="no item may carry these tags, e.g. ['plastic']")


class ESGToolRequest(BaseModel):
    model_config = {"extra": "forbid"}
    product_ids: List[str] = Field(..., max_length=100)
    quantity: int = Field(1, ge=1)


@app.get("/v1/products")
def list_products(_user: Principal = Depends(require_buyer), engine: EdgeSIEngine = Depends(get_engine)):
    return [p.to_dict() for p in engine.products.all()]


@app.post("/v1/tools/optimize-hamper")
def tool_optimize_hamper(req: HamperToolRequest, _user: Principal = Depends(rate_limited), engine: EdgeSIEngine = Depends(get_engine)):
    """Call the OR-Tools knapsack directly (no LLM, no CRAG) - handy for the demo UI."""
    from ..security.sandbox import SandboxError

    products = [p.to_dict() for p in engine.products.all() if p.is_eco or not req.eco_only]
    try:
        return engine.sandbox.run("optimize_hamper", dict(
            products=products, max_budget=req.max_budget, max_weight_g=req.max_weight_g, min_items=req.min_items,
            max_items=req.max_items, quantity=req.quantity, exclude=req.exclude,
            require_tags=[t[:40] for t in req.require_tags], exclude_tags=[t[:40] for t in req.exclude_tags]))
    except SandboxError as exc:
        raise HTTPException(422, str(exc))


@app.post("/v1/tools/esg")
def tool_esg(req: ESGToolRequest, _user: Principal = Depends(rate_limited), engine: EdgeSIEngine = Depends(get_engine)):
    from ..security.sandbox import SandboxError

    unknown = [i for i in req.product_ids if i not in engine.products]
    if unknown:
        raise HTTPException(400, f"unknown product ids: {unknown[:10]}")
    keep = ("id", "name", "carbon_saved_g", "plastic_saved_g")
    items = [{k: engine.products.get(i).to_dict()[k] for k in keep} for i in req.product_ids]
    try:
        return engine.sandbox.run("calculate_esg", {"items": items, "quantity": req.quantity})
    except SandboxError as exc:
        raise HTTPException(422, str(exc))


# ------------------------------------------------------ Part 4: Treewinder ledger
@app.get("/v1/treewinder/report")
def treewinder_report(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """Per-agent CRAG health (pass rate, corrections, top failure reasons) + ledger integrity."""
    return engine.treewinder.report()


@app.get("/v1/ledger")
def ledger_blocks(request_id: Optional[str] = None, agent_id: Optional[str] = None, kind: Optional[str] = None,
                  session_id: Optional[str] = None, limit: int = 50, offset: int = 0,
                  _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    blocks = engine.ledger.blocks(request_id=request_id, agent_id=agent_id, kind=kind, session_id=session_id,
                                  limit=max(1, min(limit, 500)), offset=max(0, offset))
    return [asdict(b) for b in blocks]


@app.get("/v1/ledger/verify")
def ledger_verify(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """Recompute the whole hash chain from disk; reports the first tampered block, if any."""
    return asdict(engine.ledger.verify())


@app.get("/v1/ledger/receipt/{request_id}")
def ledger_receipt(request_id: str, _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """Audit proof for one request: its blocks, in order, plus the current chain verification."""
    blocks = engine.ledger.blocks(request_id=request_id, limit=500, newest_first=False)
    if not blocks:
        raise HTTPException(404, "no ledger entries for this request")
    v = engine.ledger.verify()
    return {"request_id": request_id, "blocks": [asdict(b) for b in blocks], "chain_valid": v.valid,
            "chain_head": v.head_hash, "signed": v.signed}


@app.get("/v1/agents")
def list_agents(_user: Principal = Depends(require_buyer), engine: EdgeSIEngine = Depends(get_engine)):
    return [asdict(a) for a in engine.catalog.all()]


@app.post("/v1/agents", status_code=201)
def register_agent(agent: AgentIn, _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    try:
        engine.catalog.register(AgentProfile(**agent.model_dump()))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    engine.router.reindex_agents()
    engine.runtime.sync()
    return {"status": "registered", "id": agent.id}


# ----------------------------------------------------------- Part 5: auth
class LoginRequest(BaseModel):
    username: str = Field(..., max_length=64)
    password: str = Field(..., max_length=128)


class SignupRequest(BaseModel):
    username: str = Field(..., max_length=64)
    password: str = Field(..., min_length=8, max_length=128)
    company: str = Field("", max_length=120)


class NewUserRequest(SignupRequest):
    role: str = Field("buyer", pattern="^(admin|buyer)$")


def _login(engine: EdgeSIEngine, request: Request, username: str, password: str):
    try:
        return engine.auth.login(username, password)
    except AuthError as exc:
        engine.security_event("login_failed" if exc.status == 401 else "login_locked",
                              {"username": username[:64], "ip": client_ip(request)}, user_id=username[:64],
                              verdict="BLOCKED" if exc.status == 429 else "FLAGGED")
        raise HTTPException(exc.status, str(exc))


@app.post("/v1/auth/token", tags=["auth"])
def token(request: Request, form: OAuth2PasswordRequestForm = Depends(), engine: EdgeSIEngine = Depends(get_engine)):
    """OAuth2 password flow (used by the Authorize button in /docs). Returns a JWT."""
    return _login(engine, request, form.username, form.password)


@app.post("/v1/auth/login", tags=["auth"])
def login(req: LoginRequest, request: Request, engine: EdgeSIEngine = Depends(get_engine)):
    """JSON login for the frontend. Returns a JWT."""
    return _login(engine, request, req.username, req.password)


@app.post("/v1/auth/signup", status_code=201, tags=["auth"])
def signup(req: SignupRequest, engine: EdgeSIEngine = Depends(get_engine)):
    """Self-service signup always creates a *buyer*; only an admin can create admins."""
    if not engine.cfg.allow_buyer_signup:
        raise HTTPException(403, "signup is disabled; ask an admin for an account")
    try:
        return engine.users.create(req.username, req.password, "buyer", req.company).public()
    except AuthError as exc:
        raise HTTPException(exc.status, str(exc))


@app.get("/v1/auth/me", tags=["auth"])
def me(user: Principal = Depends(current_user)):
    return {"username": user.username, "role": user.role}


@app.post("/v1/auth/logout", tags=["auth"])
def logout(user: Principal = Depends(current_user), engine: EdgeSIEngine = Depends(get_engine)):
    engine.auth.tokens.revoke(user.jti)
    return {"status": "logged out"}


@app.get("/v1/auth/users", tags=["auth"])
def list_users(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    return [u.public() for u in engine.users.all()]


@app.post("/v1/auth/users", status_code=201, tags=["auth"])
def create_user(req: NewUserRequest, _user: Principal = Depends(require_admin),
                engine: EdgeSIEngine = Depends(get_engine)):
    try:
        return engine.users.create(req.username, req.password, req.role, req.company).public()
    except AuthError as exc:
        raise HTTPException(exc.status, str(exc))


@app.post("/v1/auth/users/{username}/disable", tags=["auth"])
def disable_user(username: str, _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    if username.lower() == _user.username.lower():
        raise HTTPException(400, "you cannot disable your own account")
    if not engine.users.set_disabled(username, True):
        raise HTTPException(404, "user not found")
    return {"status": "disabled", "username": username}


# -------------------------------------------------------- Part 5: security
class ScanRequest(BaseModel):
    text: str = Field(..., max_length=20000)


@app.get("/v1/security/logs", tags=["security"])
def security_logs(limit: int = 50, event: Optional[str] = None, verdict: Optional[str] = None,
                  user_id: Optional[str] = None, _user: Principal = Depends(require_admin),
                  engine: EdgeSIEngine = Depends(get_engine)):
    """Blocked attacks and other security events, read from the tamper-evident Treewinder ledger (admin only)."""
    blocks = engine.ledger.blocks(kind="security", limit=100_000)
    by_event = Counter(b.payload.get("event") for b in blocks)
    by_category = Counter(c for b in blocks for c in (b.payload.get("categories") or []))
    by_user = Counter(b.payload.get("user_id") for b in blocks if b.verdict == "BLOCKED")
    selected = [b for b in blocks
                if (event is None or b.payload.get("event") == event)
                and (verdict is None or b.verdict == verdict.upper())
                and (user_id is None or b.payload.get("user_id") == user_id)][: max(1, min(limit, 500))]
    v = engine.ledger.verify()
    return {
        "summary": {
            "total_events": len(blocks),
            "blocked": sum(b.verdict == "BLOCKED" for b in blocks),
            "flagged": sum(b.verdict == "FLAGGED" for b in blocks),
            "by_event": dict(by_event),
            "by_attack_category": dict(by_category),
            "top_blocked_users": [{"user_id": u, "count": c} for u, c in by_user.most_common(5)],
            "sandbox": engine.sandbox.stats,
            "ledger_valid": v.valid,
        },
        "events": [asdict(b) for b in selected],
    }


@app.post("/v1/security/scan", tags=["security"])
def security_scan(req: ScanRequest, _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """Dry-run the Antibot on any text (no logging) - for tuning and for the demo."""
    return engine.antibot.scan(req.text).to_dict()


# ------------------------------------------------------ Part 6: system load
@app.get("/v1/system/load", tags=["system"])
def system_load(_user: Principal = Depends(current_user), engine: EdgeSIEngine = Depends(get_engine)):
    """Live load: active requests, lanes, latency, cache hit rates, LLM queue, sandbox."""
    gate = engine.gate.summary()
    traffic = engine.monitor.summary()
    chat = engine.monitor.summary("/v1/chat")
    llm = engine.llm.load() if hasattr(engine.llm, "load") else {}
    util = gate["utilisation"]
    status = "overloaded" if gate["queued"] >= engine.gate.slow_queue_max * 0.8 else \
             "busy" if util >= 1 else "healthy"
    route_cache = engine.cache.summary()
    resp_cache = engine.secondary.summary()
    pool = engine.pool.summary()
    locks = engine.agent_locks.summary()
    return {
        "status": status,
        "active_requests": traffic["active_requests"],
        "queued_requests": gate["queued"],
        "organizer_pool_active": pool["active"],
        "organizer_pool_queued": gate["queued"] + pool["waiting_for_member"],
        "agent_lock_wait_times": {a: {k: v[k] for k in ("avg_wait_ms", "max_wait_ms", "last_wait_ms", "had_to_wait",
                                                         "acquisitions", "waiting_now", "busy_now")}
                                  for a, v in locks.items()},
        "organizer_pool": pool,
        "agent_locks": locks,
        "cache_hit_rate": {"response_cache": resp_cache["hit_rate"], "route_cache": route_cache["hit_rate"]},
        "avg_latency_ms": {"all": traffic["latency_ms"]["avg"], "chat": chat["latency_ms"]["avg"]},
        "traffic": traffic,
        "chat_latency_ms": chat["latency_ms"],
        "gate": gate,
        "secondary_organizer": resp_cache,
        "route_cache": route_cache,
        "llm": {"provider": engine.llm.provider, "model": engine.llm.model, **llm},
        "sandbox": engine.sandbox.stats,
        "dag_pool": engine.dynamic.dag_pool.status(),
    }


@app.get("/v1/system/infrastructure", tags=["system"])
def system_infrastructure(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """P1: which backends hold the distributed state (PostgreSQL / SQLite, Redis / fakeredis), table sizes,
    and the shared DAG thread pool."""
    return engine.infra_status()


@app.delete("/v1/system/response-cache", tags=["system"])
def clear_response_cache(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    engine.secondary.clear()
    return {"status": "cleared"}


# ------------------------------------------------------------ Part 7: DevOps
class DeploymentEvent(BaseModel):
    model_config = {"extra": "forbid"}
    deployment_id: str = Field(..., pattern=r"^[A-Za-z0-9_\-]{1,64}$")
    tenant: str = Field(..., max_length=64)
    step: str = Field(..., max_length=64)
    status: str = Field(..., pattern="^(STARTED|OK|FAILED|ROLLED_BACK|SUCCEEDED)$")
    detail: Dict[str, Any] = Field(default_factory=dict)


@app.get("/v1/devops/status", tags=["devops"])
def devops_status(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """Self-fixing agent: per-agent level, health since the last fix, active controls, recent actions."""
    out = engine.devops.status()
    out["recent_actions"] = [asdict(b) for b in engine.ledger.blocks(kind="devops", limit=20)]
    return out


@app.post("/v1/devops/check", tags=["devops"])
def devops_check(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """Run one monitoring pass now (the background monitor also runs every EDGE_SI_DEVOPS_INTERVAL seconds)."""
    return {"actions": engine.devops.check()}


@app.post("/v1/devops/reset/{agent_id}", tags=["devops"])
def devops_reset(agent_id: str, _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """Undo all self-fixes for an agent (prompt patches, safe mode, tool lockout)."""
    if agent_id not in engine.catalog:
        raise HTTPException(404, "unknown agent")
    return engine.devops.reset(agent_id)


@app.post("/v1/devops/deployments", status_code=201, tags=["devops"])
def log_deployment(ev: DeploymentEvent, user: Principal = Depends(require_admin),
                   engine: EdgeSIEngine = Depends(get_engine)):
    """Used by scripts/deploy_vpc.py (VPC hosting bot) to record each deployment step in the ledger."""
    blk = engine.treewinder.record_event("deployment", {**ev.model_dump(), "by": user.username},
                                         request_id=ev.deployment_id, agent_id="vpc_hosting_bot",
                                         verdict=ev.status)
    if engine.cfg.ad_enabled:   # AD Verse RollbackAgent: a failed deployment reverts prompts + clears bad cache
        engine.ad.rollback.on_deployment(ev.model_dump())
    return {"index": blk.index, "hash": blk.hash}


@app.get("/v1/devops/deployments", tags=["devops"])
def list_deployments(deployment_id: Optional[str] = None, limit: int = 100,
                     _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    blocks = engine.ledger.blocks(kind="deployment", request_id=deployment_id, limit=max(1, min(limit, 500)),
                                  newest_first=deployment_id is None)
    return [asdict(b) for b in blocks]


# ------------------------------------------------------- Part 8: Human SI (CEO)
class ResolveRequest(BaseModel):
    model_config = {"extra": "forbid"}
    ticket_id: str = Field(..., pattern=r"^HSI-[0-9a-f]{8}$")
    answer: Optional[str] = Field(None, max_length=4000, description="The human's answer to the buyer")
    product_ids: Optional[List[str]] = Field(None, max_length=20, description="Hand-built hamper, e.g. [\"P002\", \"P004\"]")
    quantity: Optional[int] = Field(None, ge=1, le=1_000_000, description="Default: parsed from the buyer's request")
    budget_per_hamper: Optional[float] = Field(None, gt=0, description="Default: parsed from the buyer's request")
    note: str = Field("", max_length=500, description="Internal note, kept in the ledger")
    acknowledge_warnings: bool = Field(False, description="Override budget / eco / stock warnings on purpose")
    decision: Optional[str] = Field(None, pattern="^(approve|deny)$",
                                    description="Approval tickets only (e.g. a Zenith scale request)")


def _hsi_error(exc: HumanSIError):
    return HTTPException(exc.status, {"error": str(exc), **exc.details} if exc.details else str(exc))


@app.get("/v1/human_si/queue", tags=["human_si"])
def human_si_queue(status: str = "OPEN", limit: int = 100, verse: Optional[str] = None,
                   _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """CEO inbox: every request that came back needs_human=true. High priority (tool lockout) first, then oldest.
    Each ticket names the verse that escalated it (verse), the verse agent that caught it (detected_by) and the
    agent that failed (failed_agent); ?verse=cyber|ad|dynamic filters."""
    status = status.upper()
    if status not in ("OPEN", "PENDING_APPROVAL", "RESOLVED", "ALL"):
        raise HTTPException(422, "status must be OPEN, PENDING_APPROVAL, RESOLVED or ALL")
    if verse is not None and verse not in ("cyber", "ad", "dynamic"):
        raise HTTPException(422, "verse must be cyber, ad or dynamic")
    return {"stats": engine.human_si.stats(),
            "tickets": engine.human_si.queue(status, max(1, min(limit, 500)), verse=verse)}


@app.post("/v1/human_si/resolve", tags=["human_si"])
def human_si_resolve(req: ResolveRequest, user: Principal = Depends(require_admin),
                     engine: EdgeSIEngine = Depends(get_engine)):
    """The human override: answer the query and/or build the hamper by hand. Logged as a human_si ledger block.
    Four-eyes: a hamper whose order total is above the threshold comes back as PENDING_APPROVAL and is only
    delivered once another admin calls POST /v1/human_si/confirm."""
    try:
        return engine.human_si.resolve(req.ticket_id, by=user.username, answer=req.answer,
                                       product_ids=req.product_ids, quantity=req.quantity,
                                       budget=req.budget_per_hamper, note=req.note,
                                       acknowledge_warnings=req.acknowledge_warnings, decision=req.decision)
    except HumanSIError as exc:
        raise _hsi_error(exc)


class ConfirmRequest(BaseModel):
    model_config = {"extra": "forbid"}
    ticket_id: str = Field(..., pattern=r"^HSI-[0-9a-f]{8}$")
    decision: str = Field(..., pattern="^(approve|reject)$")
    note: str = Field("", max_length=500, description="Why it was approved / rejected, kept in the ledger")


@app.post("/v1/human_si/confirm", tags=["human_si"])
def human_si_confirm(req: ConfirmRequest, user: Principal = Depends(require_admin),
                     engine: EdgeSIEngine = Depends(get_engine)):
    """Four-eyes rule: a hand-built hamper above the threshold (default ₹50,000) waits in PENDING_APPROVAL
    until a SECOND admin approves it (then it is delivered) or rejects it (back to OPEN).
    The admin who proposed it gets 403; so does the buyer who raised the ticket."""
    try:
        return engine.human_si.confirm(req.ticket_id, by=user.username, decision=req.decision, note=req.note)
    except HumanSIError as exc:
        raise _hsi_error(exc)


@app.get("/v1/human_si/tickets/{ticket_id}", tags=["human_si"])
def human_si_ticket(ticket_id: str, user: Principal = Depends(require_buyer),
                    engine: EdgeSIEngine = Depends(get_engine)):
    """Buyers check their own ticket (status and the human's answer); admins can read any ticket."""
    t = engine.human_si.get(ticket_id)
    if t is None or (not user.is_admin and t.user_id != user.username):
        raise HTTPException(404, "unknown ticket")
    d = t.public()
    if not user.is_admin:  # buyers don't see internal notes or the failed AI draft
        d.pop("ai_answer", None)
        d.pop("pending", None)   # four-eyes: who proposed what is internal until it is approved
        if d.get("resolution"):
            d["resolution"] = {k: v for k, v in d["resolution"].items() if k in ("answer", "hamper")}
    return d


# ------------------------------------------- Pyramid Verse: Zenith + Fusion swarm
@app.get("/v1/zenith/status", tags=["zenith"])
def zenith_status(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """Auto-scaler: current heat, pool size, replicas, pending CEO approvals, recent scaling events."""
    return engine.zenith.status()


@app.post("/v1/zenith/check", tags=["zenith"])
def zenith_check(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """Run one Zenith pass now (the background loop runs every EDGE_SI_ZENITH_INTERVAL seconds)."""
    return {"events": engine.zenith.check(), "pool_size": engine.pool.size}


@app.get("/v1/fusion/agents", tags=["fusion"])
def fusion_agents(_user: Principal = Depends(require_buyer), engine: EdgeSIEngine = Depends(get_engine)):
    """The 10-agent swarm: each agent's tools, the Journe keys it reads and writes, and its live controls."""
    from ..fusion.agents import FUSION_CLASSES
    from ..fusion.layout import SWARM
    return [{"id": p.id, "name": p.name, "description": p.description, "tools": p.tools,
             "engine": "fusion" if p.id in FUSION_CLASSES else "core", **SWARM.get(p.id, {}),
             "controls": engine.controls.snapshot().get(p.id, {})} for p in engine.catalog.all()]


@app.get("/v1/fusion/memory/{session_id}", tags=["fusion"])
def fusion_memory(session_id: str, user: Principal = Depends(require_buyer), engine: EdgeSIEngine = Depends(get_engine)):
    """Journe 2.0: what the shared memory stack holds for a conversation (who wrote each fact, and when)."""
    from ..fusion import journe
    owner = engine.memory.owner(session_id)
    if owner is None or (owner != user.username and not user.is_admin):
        raise HTTPException(404, "unknown session")
    with engine.session_locks.hold(session_id, holder="api_fusion_memory", timeout=10):   # P0: no torn reads
        return journe.snapshot(engine.memory.state(session_id))


# ------------------------------------------- Pyramid Verse Part 1: Cyber Triangle Verse
class FirewallRule(BaseModel):
    model_config = {"extra": "forbid"}
    kind: str = Field(..., pattern="^(user|ip)$")
    value: str = Field(..., min_length=1, max_length=64)
    minutes: Optional[float] = Field(None, gt=0, le=60 * 24 * 30, description="omit for a permanent block")
    reason: str = Field("blocked by an admin", max_length=200)


class ThreatSignature(BaseModel):
    model_config = {"extra": "forbid"}
    id: str = Field(..., pattern=r"^[A-Za-z0-9_\-]{2,32}$")
    family: str = Field(..., max_length=40)
    severity: str = Field(..., pattern="^(high|medium)$")
    pattern: str = Field(..., max_length=500)


@app.get("/v1/cyber_verse/status", tags=["cyber_verse"])
def cyber_status(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """All 10 security agents: what each has seen, trust scores, firewall blocks, internal-token stats."""
    return engine.cyber.status()


@app.get("/v1/cyber_verse/audit", tags=["cyber_verse"])
def cyber_audit(limit: int = 50, verdict: Optional[str] = None, _user: Principal = Depends(require_admin),
                engine: EdgeSIEngine = Depends(get_engine)):
    """The security_verse ledger blocks: every security decision, newest first."""
    blocks = engine.ledger.blocks(kind="security_verse", limit=100_000)
    if verdict:
        blocks = [b for b in blocks if b.verdict == verdict.upper()]
    return [asdict(b) for b in blocks[: max(1, min(limit, 500))]]


@app.post("/v1/cyber_verse/firewall", status_code=201, tags=["cyber_verse"])
def firewall_block(rule: FirewallRule, user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    entry = engine.cyber.firewall.block(rule.kind, rule.value, rule.minutes * 60 if rule.minutes else None,
                                        rule.reason, user.username)
    engine.cyber.audit.record_event("firewall_rule_added", "BLOCK", **entry)
    return entry


@app.delete("/v1/cyber_verse/firewall/{kind}/{value}", tags=["cyber_verse"])
def firewall_unblock(kind: str, value: str, user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    if not engine.cyber.firewall.unblock(kind, value):
        raise HTTPException(404, "no such block")
    engine.cyber.audit.record_event("firewall_rule_removed", "ALLOW", target=f"{kind}:{value}", by=user.username)
    return {"unblocked": f"{kind}:{value}"}


@app.post("/v1/cyber_verse/threat_intel", status_code=201, tags=["cyber_verse"])
def add_threat_signature(sig: ThreatSignature, user: Principal = Depends(require_admin),
                         engine: EdgeSIEngine = Depends(get_engine)):
    """Add a jailbreak signature to the local threat-intel feed (saved to edge_si_data/threat_intel.json)."""
    import re as _re
    try:
        _re.compile(sig.pattern)
    except _re.error as exc:
        raise HTTPException(422, f"bad pattern: {exc}")
    out = engine.cyber.threat_intel.add(sig.id, sig.family, sig.severity, sig.pattern)
    engine.cyber.audit.record_event("threat_signature_added", "ALLOW", by=user.username, **sig.model_dump())
    return out


# ------------------------------------------------- Pyramid Verse Part 2: AD Verse
@app.get("/v1/ad_verse/status", tags=["ad_verse"])
def ad_status(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """All 10 infrastructure agents: what each one did last, duplicates, throttling, shards, replicas."""
    return engine.ad.status()


@app.get("/v1/ad_verse/claritus", tags=["ad_verse"])
def ad_claritus(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """ClaritusCore: live system state - active requests, pool size, health of every verse."""
    return engine.ad.claritus.snapshot()


@app.post("/v1/ad_verse/tick", tags=["ad_verse"])
def ad_tick(prune_cache: bool = False, _user: Principal = Depends(require_admin),
            engine: EdgeSIEngine = Depends(get_engine)):
    """Run every periodic AD Verse agent now (prune_cache=true also forces the CacheOptimizer)."""
    return {"actions": engine.ad.tick(force_cache=prune_cache)}


@app.get("/v1/ad_verse/actions", tags=["ad_verse"])
def ad_actions(limit: int = 50, agent: Optional[str] = None, _user: Principal = Depends(require_admin),
               engine: EdgeSIEngine = Depends(get_engine)):
    """The ad_verse ledger blocks, newest first."""
    blocks = engine.ledger.blocks(kind="ad_verse", agent_id=agent, limit=max(1, min(limit, 500)))
    return [asdict(b) for b in blocks]


@app.post("/v1/ad_verse/rollback/{agent_id}", tags=["ad_verse"])
def ad_rollback(agent_id: str, user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """RollbackAgent, by hand: previous system prompt + cache entries since the last prompt change cleared."""
    if agent_id not in engine.catalog:
        raise HTTPException(404, "unknown agent")
    return engine.ad.rollback.rollback(agent_id, f"manual rollback by {user.username}")


@app.get("/v1/ad_verse/shards", tags=["ad_verse"])
def ad_shards(query: str = "", category: Optional[str] = None, simulate: bool = False,
              _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """DBSharder: shard layout, a one-shard search, or (simulate=true) the 1000-product benchmark."""
    if simulate:
        return engine.ad.db_sharder.simulate()
    if query:
        return engine.ad.db_sharder.search(query, category)
    return engine.ad.db_sharder.status()


@app.post("/v1/ad_verse/replicas/{replica_id}/hang", tags=["ad_verse"])
def ad_hang_replica(replica_id: str, _user: Principal = Depends(require_admin),
                    engine: EdgeSIEngine = Depends(get_engine)):
    """Demo: make a mock replica stop sending heartbeats; the ReplicaManager removes it after the timeout."""
    if not engine.ad.replicas.simulate_hang(replica_id):
        raise HTTPException(404, "no such replica")
    return {"replica": replica_id, "status": "hung"}


@app.get("/v1/ad_verse/checkpoints/{session_id}", tags=["ad_verse"])
def ad_checkpoint(session_id: str, _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """StateReconciler: the last known good Journe checkpoint of a conversation."""
    cp = engine.ad.reconciler.last_good(session_id)
    if cp is None:
        raise HTTPException(404, "no checkpoint for this session")
    return cp


# ------------------------------------------- Pyramid Verse Part 3: Dynamic Routing Verse
class IntentRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=4000)


class AskRequest(BaseModel):
    caller: str = Field(..., max_length=64)
    target: str = Field(..., max_length=64)
    task: str = Field(..., min_length=1, max_length=2000)
    session_id: Optional[str] = Field(None, max_length=64)


@app.get("/v1/dynamic_verse/status", tags=["dynamic_verse"])
def dynamic_status(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """All 10 AurX / MemX / CerX agents."""
    return engine.dynamic.status()


@app.get("/v1/dynamic_verse/actions", tags=["dynamic_verse"])
def dynamic_actions(limit: int = 50, agent: Optional[str] = None, _user: Principal = Depends(require_admin),
                    engine: EdgeSIEngine = Depends(get_engine)):
    """The dynamic_verse ledger blocks, newest first."""
    return [asdict(b) for b in engine.ledger.blocks(kind="dynamic_verse", agent_id=agent, limit=max(1, min(limit, 500)))]


@app.post("/v1/dynamic_verse/plan", tags=["dynamic_verse"])
def dynamic_plan(req: IntentRequest, _user: Principal = Depends(current_user), engine: EdgeSIEngine = Depends(get_engine)):
    """Preview: the intents IntentClassifier finds and the DAG TaskPrioritizer would run (nothing is executed)."""
    dv = engine.dynamic
    intents = dv.intents.classify(req.prompt)
    plan = dv.prioritizer.build(intents.agents) if len(intents.agents) >= 2 else None
    return {"intents": intents.to_dict(), "runs_as_dag": bool(intents.multi_task and plan),
            "plan": None if plan is None else {"order": plan.order, "levels": plan.levels, "edges": plan.edges,
                                               "hard_dependencies": plan.hard_deps}}


@app.get("/v1/dynamic_verse/versions/{session_id}", tags=["dynamic_verse"])
def dynamic_versions(session_id: str, user: Principal = Depends(current_user), engine: EdgeSIEngine = Depends(get_engine)):
    """TimeTraveler: the Journe 2.0 versions kept for a conversation (owner or admin)."""
    owner = engine.memory.owner(session_id)
    if owner is not None and owner != user.username and not user.is_admin:
        raise HTTPException(403, "this session belongs to another user")
    return engine.dynamic.time_traveler.history(session_id)


@app.post("/v1/dynamic_verse/ask", tags=["dynamic_verse"])
def dynamic_ask(req: AskRequest, _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """CrossAgentCommunicator, by hand: one agent asks another directly (nothing is written to Journe)."""
    if req.caller not in engine.catalog or req.target not in engine.catalog or req.caller == req.target:
        raise HTTPException(422, "caller and target must be two different known agents")
    state: Dict[str, Any] = {}
    if req.session_id:
        with engine.session_locks.hold(req.session_id, holder="api_dynamic_ask", timeout=10):   # P0: copy, then let go
            state = copy.deepcopy(engine.memory.state(req.session_id))
    return engine.dynamic.communicator.ask(req.caller, req.target, req.task, state=state,
                                           session_id=req.session_id or "-")


# ------------------------------------------------- Pyramid Verse Part 4: the Pyramid Apex
@app.get("/v1/apex/status", tags=["apex"])
def apex_status(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """The mega-dashboard: health, metrics and live threads of all 30 verse agents (Cyber base, AD left,
    Dynamic right), the Human SI apex with every open escalation, and the Organizer core."""
    return engine.apex.status()


@app.get("/v1/apex/agents/{agent_id}", tags=["apex"])
def apex_agent(agent_id: str, _user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """One of the 30 verse agents: health, reasons, metrics, threads, open escalations."""
    a = engine.apex.agent(agent_id)
    if a is None:
        raise HTTPException(404, "unknown verse agent")
    return a


@app.get("/v1/apex/escalations", tags=["apex"])
def apex_escalations(status: str = "OPEN", verse: Optional[str] = None, agent: Optional[str] = None,
                     limit: int = 100, _user: Principal = Depends(require_admin),
                     engine: EdgeSIEngine = Depends(get_engine)):
    """Human SI tickets by the verse that escalated them (cyber | ad | dynamic) and/or the agent involved."""
    status = status.upper()
    if status not in ("OPEN", "PENDING_APPROVAL", "RESOLVED", "ALL"):
        raise HTTPException(422, "status must be OPEN, PENDING_APPROVAL, RESOLVED or ALL")
    if verse is not None and verse not in ("cyber", "ad", "dynamic"):
        raise HTTPException(422, "verse must be cyber, ad or dynamic")
    return {"stats": engine.human_si.stats(),
            "tickets": engine.human_si.queue(status, max(1, min(limit, 500)), verse=verse, agent=agent)}


@app.get("/v1/apex/diagram", tags=["apex"])
def apex_diagram(_user: Principal = Depends(require_admin), engine: EdgeSIEngine = Depends(get_engine)):
    """The Mega-Mermaid diagram of the whole Pyramid Verse (flowchart TD), ready for mermaid.render()."""
    return {"format": "mermaid", "diagram": engine.apex.diagram()}


@app.post("/v1/dynamic_verse/fallback/{agent_id}/reset", tags=["dynamic_verse"])
def dynamic_fallback_reset(agent_id: str, _user: Principal = Depends(require_admin),
                           engine: EdgeSIEngine = Depends(get_engine)):
    """FallbackRouter: put a tripped agent back into normal routing."""
    return {"agent_id": agent_id, "was_tripped": engine.dynamic.fallback.reset(agent_id)}


# ------------------------------------------------------------ business layer (gifting platform)
from .requests import router as requests_router  # noqa: E402  (after `app`: the router reaches /v1/chat lazily)

app.include_router(requests_router)
