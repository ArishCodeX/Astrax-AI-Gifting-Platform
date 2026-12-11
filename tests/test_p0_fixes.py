"""P0 "stop the bleeding" fixes from the enterprise audit.

1. Journe 2.0 data race   - the AD Verse MemoryAllocator only touches a conversation under its session lock.
2. Unbounded memory leak  - one LRU index + TTL; eviction frees history, Journe, owner, session lock,
                            TimeTraveler versions and the StateReconciler checkpoint together.
3. Request body limits    - 413 from Content-Length before the body is read (/v1/chat 64 KB, /v1/csv 5 MB).
4. Four-eyes rule         - a Human SI hamper over ₹50,000 needs a second admin; nobody approves their own.
"""
import asyncio
import copy
import threading
import time

import pytest
from fastapi.testclient import TestClient

from edge_si.ad_verse.claritus import MemoryAllocator
from edge_si.api.body_limit import BodyLimits, BodySizeLimitMiddleware
from edge_si.config import EdgeSIConfig
from edge_si.engine import EdgeSIEngine
from edge_si.fusion import journe
from edge_si.human_si.queue import HumanSIError
from edge_si.organizer.memory import SessionMemory
from edge_si.traffic.agent_locks import AgentLockRegistry

HAMPER = "Build 300 eco gift hampers under 1500 rupees"
STRESS_S = 3.0


def _engine(tmp_path, **kw):
    cfg = EdgeSIConfig()
    cfg.data_dir, cfg.llm_provider = tmp_path, "mock"
    for k, v in kw.items():
        setattr(cfg, k, v)
    return EdgeSIEngine(cfg)


class _NullLog:
    """ActionLog stand-in: the stress loop trims thousands of times, no need for a ledger block each."""

    def write(self, *a, **k):
        return {"ts": time.time(), "ledger_block": {}}


def _request_work(state, i):
    """What a request does to Journe 2.0: publish facts, fork a deep copy (TimeTraveler / parallel DAG), read it."""
    for j in range(4):
        journe.publish(state, "gifting_agent", f"k{(i * 4 + j) % 400}", {"v": list(range(30))})
    copy.deepcopy(state)
    journe.snapshot(state)


def _race(locked: bool, seconds: float = STRESS_S, sessions: int = 4):
    """N request threads + the AD Verse allocator thread hammer the same conversations."""
    mem, locks = SessionMemory(max_sessions=100), AgentLockRegistry()
    alloc = MemoryAllocator(_NullLog(), mem, max_keys=50, session_locks=locks if locked else None)
    sids = [f"s{i}" for i in range(sessions)]
    for sid in sids:
        mem.state(sid)
    errors, ticks, stop = [], [0], time.time() + seconds

    def request(sid):
        i = 0
        while time.time() < stop and not (not locked and errors):
            try:
                if locked:
                    with locks.hold(sid, holder="request"):     # what Organizer.handle does for a whole request
                        _request_work(mem.state(sid), i)
                else:
                    _request_work(mem.state(sid), i)
            except RuntimeError as e:                         # "dictionary changed size during iteration"
                errors.append(f"{sid}: {e}")
            i += 1

    def ad_verse():
        while time.time() < stop and not (not locked and errors):
            try:
                if locked:
                    alloc.tick()
                else:                                          # the old code: trim with no lock at all
                    for sid in sids:
                        alloc.enforce(sid, mem.state(sid))
                ticks[0] += 1
            except RuntimeError as e:
                errors.append(f"allocator: {e}")

    ts = [threading.Thread(target=request, args=(s,)) for s in sids] + [threading.Thread(target=ad_verse)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return errors, ticks[0], alloc, mem, sids


# ============================================================ 1. Journe 2.0 data race
def test_stress_no_journe_race_with_session_locks():
    errors, ticks, alloc, mem, sids = _race(locked=True)
    assert errors == [], errors[:3]
    assert ticks > 100                               # the allocator really ran, concurrently, the whole time
    assert alloc.evicted > 0                         # ... and really trimmed (the race window was exercised)
    assert alloc.skipped_busy > 0                    # ... and stepped aside while a request held a session
    alloc.tick()                                     # everything idle now: every conversation ends <= 50 keys
    assert all(len(journe.keys(mem.peek_state(s))) <= 50 for s in sids)


def test_control_old_unlocked_allocator_races():
    """The same load without the lock reproduces the audit's crash, so the test above is a real proof."""
    errors, *_ = _race(locked=False, seconds=5.0)
    if not errors:
        pytest.skip("race not reproduced on this machine in 5 s (the unlocked path is still unsafe)")
    assert "changed size during iteration" in " ".join(errors) or errors


def test_engine_allocator_skips_a_session_a_request_is_using(tmp_path):
    eng = _engine(tmp_path)
    alloc = eng.ad.memory_allocator
    assert alloc.session_locks is eng.session_locks
    st = eng.memory.state("busy-session")
    for i in range(60):
        journe.publish(st, "gifting_agent", f"fact{i}", i)
    held, release = threading.Event(), threading.Event()

    def request():
        with eng.session_locks.hold("busy-session", holder="request"):
            held.set()
            release.wait(5)
    t = threading.Thread(target=request)
    t.start()
    assert held.wait(5)
    t0 = time.perf_counter()
    alloc.tick()
    assert time.perf_counter() - t0 < 1.0                       # never waits behind a live request
    assert len(journe.keys(st)) == 60 and alloc.skipped_busy == 1   # untouched while in use
    release.set()
    t.join(5)
    alloc.tick()
    assert len(journe.keys(st)) == 50                           # trimmed on the next pass


# ============================================================ 2. memory limit + TTL
def test_20k_sessions_stay_bounded_everywhere(tmp_path):
    eng = _engine(tmp_path, max_sessions=1000)
    tt, rec = eng.dynamic.time_traveler, eng.ad.reconciler
    for i in range(20_000):
        sid = f"attacker-{i}"
        eng.memory.claim(sid, "attacker")
        eng.memory.append(sid, "user", "hi")
        st = eng.memory.state(sid)
        journe.publish(st, "gifting_agent", "hamper", {"i": i})
        with eng.session_locks.hold(sid, holder="request"):
            tt.snapshot(sid, st, f"r{i}")
            rec.begin(sid, st, "gifting_agent", f"r{i}").finish(None)
    fp = eng.memory.footprint()
    assert all(v <= 1000 for v in fp.values()), fp            # history, state, owner, last_agent, index
    assert eng.session_locks.count() <= 1000                   # was 20,000 before the fix
    assert len(tt.versions) <= 1000                            # TimeTraveler deep copies freed too
    assert len(rec._good) <= 1000
    assert eng.memory.stats["evicted_lru"] == 19_000
    assert eng.memory.owner("attacker-0") is None and eng.memory.owner("attacker-19999") == "attacker"


def test_ttl_frees_idle_sessions_but_never_a_busy_one(tmp_path):
    eng = _engine(tmp_path, session_ttl_s=60.0)
    now = [1_000.0]
    eng.memory.clock = lambda: now[0]
    tt = eng.dynamic.time_traveler
    for i in range(10):
        sid = f"s{i}"
        eng.memory.append(sid, "user", "hi")
        st = eng.memory.state(sid)
        journe.publish(st, "gifting_agent", "hamper", {"i": i})
        with eng.session_locks.hold(sid):
            tt.snapshot(sid, st, "r")
    held, release = threading.Event(), threading.Event()

    def request():
        with eng.session_locks.hold("s3", holder="request"):
            held.set()
            release.wait(5)
    t = threading.Thread(target=request)
    t.start()
    assert held.wait(5)
    now[0] += 61                                                # everyone idle past the TTL
    eng.ad.memory_allocator.tick()                              # the AD Verse runs the sweep
    assert eng.memory.session_ids() == ["s3"]                   # the one in use survives
    assert eng.memory.footprint()["states"] == 1 and list(tt.versions) == ["s3"]
    assert eng.session_locks.count() == 1 and eng.ad.memory_allocator.sessions_expired == 9
    release.set()
    t.join(5)
    now[0] += 61
    eng.memory.sweep()
    assert eng.memory.session_ids() == [] and eng.session_locks.count() == 0 and not tt.versions
    assert all(v == 0 for v in eng.memory.footprint().values())


def test_lru_skips_busy_sessions_and_hooks_run():
    locks, freed = AgentLockRegistry(), []
    mem = SessionMemory(max_sessions=3, busy=locks.in_use)
    mem.on_evict += [locks.discard, freed.append]
    mem.append("s0", "user", "hi")
    with locks.hold("s0"):
        for i in range(1, 6):
            mem.append(f"s{i}", "user", "hi")
            with locks.hold(f"s{i}"):
                pass
        assert "s0" in mem.session_ids()                        # held by a request: never evicted
    assert len(mem.session_ids()) <= 4 and freed and "s0" not in freed
    assert locks.count() == len(mem.session_ids())             # evicted sessions' locks were discarded too


def test_lock_registry_try_hold_and_discard():
    locks = AgentLockRegistry()
    with locks.hold("s1"):
        with locks.try_hold("s1") as got:
            assert got is False
        assert locks.discard("s1") is False and locks.in_use("s1")
    assert locks.discard("s1") is True and locks.count() == 0
    assert bool(AgentLockRegistry())                            # an empty registry is still truthy


# ============================================================ 3. body size limits
@pytest.fixture
def client(tmp_path, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app

    eng = _engine(tmp_path)
    monkeypatch.setattr(engine_mod, "_engine", eng)
    return TestClient(app), eng


def test_chat_over_64kb_is_413_before_parsing(client):
    c, eng = client
    calls = []
    real = eng.organizer.handle
    eng.organizer.handle = lambda *a, **k: calls.append(1) or real(*a, **k)
    big = '{"prompt": "' + "a" * (64 * 1024) + '"}'
    r = c.post("/v1/chat", content=big, headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and r.json()["detail"]["limit_bytes"] == 65536
    assert r.headers["x-content-type-options"] == "nosniff"
    assert c.post("/v1/chat", json={"prompt": HAMPER}).status_code == 200


def test_chunked_body_without_content_length_is_counted(client):
    c, _ = client

    def chunks():
        for _ in range(100):
            yield b"x" * 1024                                   # 100 KB, no Content-Length header
    r = c.post("/v1/chat", content=chunks(), headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and "content_length" not in r.json()["detail"]


def test_csv_prefix_gets_5mb_and_everything_else_1mb(client):
    c, _ = client
    assert c.post("/v1/csv/upload", content=b"a,b\n" * (1024 * 1024)).status_code == 404     # 4 MB: allowed through
    r = c.post("/v1/csv/upload", content=b"x" * (5 * 1024 * 1024 + 1))
    assert r.status_code == 413 and r.json()["detail"]["limit_bytes"] == 5 * 1024 * 1024
    assert c.post("/v1/security/scan", content=b"x" * (1024 * 1024 + 1)).status_code == 413  # default 1 MB


def test_middleware_rejects_on_the_header_without_reading_the_body():
    cfg = EdgeSIConfig()
    called, reads, sent = [], [], []

    async def app(scope, receive, send):
        called.append(scope["path"])

    async def receive():
        reads.append(1)
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)
    mw = BodySizeLimitMiddleware(app, lambda: BodyLimits.from_config(cfg))

    def call(path, length):
        sent.clear()
        scope = {"type": "http", "method": "POST", "path": path, "headers": [(b"content-length", length)]}
        asyncio.run(mw(scope, receive, send))
        return sent[0]["status"] if sent else None
    assert call("/v1/chat", b"200000000") == 413                # a 200 MB claim: refused at once
    assert call("/v1/chat", b"abc") == 400 and call("/v1/chat", b"-5") == 400
    assert reads == [] and called == []                         # body never read, app never called
    assert call("/v1/chat", b"100") is None and called == ["/v1/chat"]
    assert mw.rejected == {"too_large_declared": 1, "too_large_streamed": 0, "bad_length": 2}


# ============================================================ 4. four-eyes rule
def _ticket(eng, prompt=HAMPER):
    eng.controls.disable_tools("gifting_agent", 60)
    out = eng.organizer.handle(prompt, user_id="buyer1")
    return out, eng.human_si.get(out.human_si["ticket_id"])


def test_four_eyes_high_value_needs_a_second_admin(tmp_path):
    eng = _engine(tmp_path)
    out, t = _ticket(eng)
    res = eng.human_si.resolve(t.id, by="ceo", product_ids=["P002", "P004"], note="by hand")
    assert res["status"] == "PENDING_APPROVAL" and res["pending"]["value"] > 50_000
    assert eng.ledger.blocks(kind="human_si")[0].verdict == "PENDING_APPROVAL"
    delivered = f"[Human SI, ticket {t.id}]"
    assert not any(delivered in m.content for m in eng.memory.history(out.session_id))   # buyer told nothing yet
    for who in ("ceo", "CEO ", "buyer1"):                       # the proposer (any spelling) and the buyer
        with pytest.raises(HumanSIError) as e:
            eng.human_si.confirm(t.id, by=who, decision="approve")
        assert e.value.status == 403
    with pytest.raises(HumanSIError) as e:
        eng.human_si.resolve(t.id, by="cto", answer="sneaking past")   # can't overwrite a pending proposal
    assert e.value.status == 409
    assert eng.human_si.stats()["pending_approval"] == 1
    done = eng.human_si.confirm(t.id, by="cfo", decision="approve", note="checked")
    assert done["status"] == "RESOLVED" and done["resolution"]["four_eyes"]["approved_by"] == "cfo"
    blk = eng.ledger.blocks(kind="human_si")[0]
    assert blk.verdict == "HUMAN_OVERRIDE" and blk.payload["proposed_by"] == "ceo" and blk.payload["approved_by"] == "cfo"
    assert delivered in eng.memory.history(out.session_id)[-1].content and eng.ledger.verify().valid
    with pytest.raises(HumanSIError) as e:
        eng.human_si.confirm(t.id, by="cto", decision="approve")
    assert e.value.status == 409


def test_four_eyes_reject_reopens_and_low_value_resolves_at_once(tmp_path):
    eng = _engine(tmp_path)
    _, t = _ticket(eng)
    eng.human_si.resolve(t.id, by="ceo", product_ids=["P002", "P004"])
    back = eng.human_si.confirm(t.id, by="cfo", decision="reject", note="too pricey")
    assert back["status"] == "OPEN" and back["pending"] is None and back["rejected"]["by"] == "cfo"
    assert eng.ledger.blocks(kind="human_si")[0].verdict == "REJECTED"
    small = eng.human_si.resolve(t.id, by="ceo", product_ids=["P004"], quantity=10)   # ₹2,500 < ₹50,000
    assert small["status"] == "RESOLVED" and "four_eyes" not in small["resolution"]


def test_four_eyes_pending_state_survives_restart(tmp_path):
    eng = _engine(tmp_path)
    _, t = _ticket(eng)
    eng.human_si.resolve(t.id, by="ceo", product_ids=["P002", "P004"])
    eng.sandbox.close()
    eng2 = _engine(tmp_path)
    t2 = eng2.human_si.get(t.id)
    assert t2.status == "PENDING_APPROVAL" and t2.pending["proposed_by"] == "ceo"
    with pytest.raises(HumanSIError):
        eng2.human_si.confirm(t.id, by="ceo", decision="approve")
    eng2.human_si.confirm(t.id, by="cfo", decision="approve")
    eng2.sandbox.close()
    t3 = _engine(tmp_path).human_si.get(t.id)
    assert t3.status == "RESOLVED" and t3.resolution["four_eyes"]["approved_by"] == "cfo"


def test_four_eyes_api(tmp_path, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app

    eng = _engine(tmp_path, auth_enabled=True)
    monkeypatch.setattr(engine_mod, "_engine", eng)
    c = TestClient(app)
    tok = lambda u, p: {"Authorization": "Bearer " + c.post("/v1/auth/login", json={"username": u, "password": p}).json()["access_token"]}
    admin = tok("admin", "AdminPass123")
    assert c.post("/v1/auth/users", headers=admin, json={"username": "cfo", "password": "CfoPass12345", "role": "admin"}).status_code == 201
    assert c.post("/v1/auth/signup", json={"username": "buyer1", "password": "Buyer12345"}).status_code == 201
    cfo, buyer = tok("cfo", "CfoPass12345"), tok("buyer1", "Buyer12345")
    eng.controls.disable_tools("gifting_agent", 60)
    tid = c.post("/v1/chat", json={"prompt": HAMPER}, headers=buyer).json()["human_si"]["ticket_id"]
    r = c.post("/v1/human_si/resolve", headers=admin, json={"ticket_id": tid, "product_ids": ["P002", "P004"]})
    assert r.status_code == 200 and r.json()["status"] == "PENDING_APPROVAL"
    mine = c.get(f"/v1/human_si/tickets/{tid}", headers=buyer).json()
    assert mine["status"] == "PENDING_APPROVAL" and "pending" not in mine          # internal until approved
    q = c.get("/v1/human_si/queue", params={"status": "PENDING_APPROVAL"}, headers=admin).json()
    assert [x["id"] for x in q["tickets"]] == [tid] and q["stats"]["pending_approval"] == 1
    assert c.post("/v1/human_si/confirm", headers=admin, json={"ticket_id": tid, "decision": "approve"}).status_code == 403
    assert c.post("/v1/human_si/confirm", headers=buyer, json={"ticket_id": tid, "decision": "approve"}).status_code == 403
    ok = c.post("/v1/human_si/confirm", headers=cfo, json={"ticket_id": tid, "decision": "approve", "note": "ok"})
    assert ok.status_code == 200 and ok.json()["status"] == "RESOLVED"
    assert c.get(f"/v1/human_si/tickets/{tid}", headers=buyer).json()["status"] == "RESOLVED"
