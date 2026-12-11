"""Part 6 upgrade tests: FIFO agent locks, parallel sub-organizer pool, session locks, load metrics."""
import asyncio
import threading
import time

import httpx
import pytest

from edge_si.traffic.agent_locks import AgentBusy, AgentLockRegistry, FairLock
from test_part6_traffic import SlowLLM, _engine

MIXED = [
    ("gifting_agent", "Build 200 eco gift hampers under 1500 rupees"),
    ("gifting_agent", "Build 300 eco gift hampers under 2500 rupees"),
    ("esg_agent", "ESG impact certificate for P002, P004 and P006 for 100 hampers"),
    ("esg_agent", "ESG impact certificate for P003 and P012 for 250 hampers"),
    ("quotation_agent", "Send me a quotation for 120 hampers with GST"),
]


# ------------------------------------------------------------------ locks
def test_fair_lock_is_first_come_first_served():
    lock, order = FairLock(), []
    lock.acquire()

    def worker(i):
        lock.acquire()
        order.append(i)
        lock.release()

    threads = []
    for i in range(5):
        t = threading.Thread(target=worker, args=(i,))
        t.start()
        threads.append(t)
        time.sleep(0.02)  # make arrival order deterministic
    lock.release()
    [t.join() for t in threads]
    assert order == [0, 1, 2, 3, 4]


def _timed(reg, agent, hold, out, key):
    t0 = time.perf_counter()
    with reg.hold(agent, key) as waited:
        time.sleep(hold)
    out[key] = (waited, time.perf_counter() - t0)


def test_same_agent_queues_different_agents_run_in_parallel():
    reg, out = AgentLockRegistry(), {}
    t0 = time.perf_counter()
    ts = [threading.Thread(target=_timed, args=(reg, "gifting_agent", 0.2, out, "g1")),
          threading.Thread(target=_timed, args=(reg, "esg_agent", 0.2, out, "e1"))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert time.perf_counter() - t0 < 0.33                     # parallel: ~0.2 s, not 0.4 s
    assert out["e1"][0] < 20 and out["g1"][0] < 20

    out = {}
    t0 = time.perf_counter()
    ts = [threading.Thread(target=_timed, args=(reg, "gifting_agent", 0.2, out, k)) for k in ("a", "b")]
    ts[0].start(); time.sleep(0.02); ts[1].start()
    [t.join() for t in ts]
    assert time.perf_counter() - t0 >= 0.38                    # serialised
    assert out["b"][0] >= 150                                  # 2nd waited for the 1st
    s = reg.summary()["gifting_agent"]
    assert s["acquisitions"] == 3 and s["had_to_wait"] == 1 and s["max_wait_ms"] >= 150


def test_lock_timeout_raises_agent_busy():
    reg = AgentLockRegistry(timeout_s=0.05)
    with reg.hold("esg_agent"):
        with pytest.raises(AgentBusy):
            with reg.hold("esg_agent"):
                pass
    assert reg.summary()["esg_agent"]["timeouts"] == 1


# ------------------------------------------------------------ end to end
@pytest.fixture
def app_for(monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app

    def use(eng):
        monkeypatch.setattr(engine_mod, "_engine", eng)
        return app
    return use


async def _fire(app, prompts):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=60) as c:
        async def one(p):
            t0 = time.perf_counter()
            r = await c.post("/v1/chat", json={"prompt": p})
            return r, (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        res = await asyncio.gather(*[one(p) for p in prompts])
        load = (await c.get("/v1/system/load")).json()
        return res, (time.perf_counter() - t0) * 1000, load


def test_mixed_burst_parallel_across_agents_queued_within_agent(tmp_path, app_for):
    llm = SlowLLM(delay=0.25)          # every model call takes 250 ms, like a small local model
    eng = _engine(tmp_path, llm)
    app = app_for(eng)
    res, wall_ms, load = asyncio.run(_fire(app, [p for _, p in MIXED]))
    by_agent = {}
    for (agent, _), (r, ms) in zip(MIXED, res):
        d = r.json()
        assert r.status_code == 200 and d["result"]["agent_id"] == agent, d.get("decision")
        by_agent.setdefault(agent, []).append((d["agent_lock_wait_ms"], ms, d["sub_organizer"]))

    gift_waits = sorted(w for w, _, _ in by_agent["gifting_agent"])
    esg_waits = sorted(w for w, _, _ in by_agent["esg_agent"])
    assert gift_waits[0] < 50 and gift_waits[1] >= 150      # 2nd Gifting waited for the 1st to release
    assert esg_waits[0] < 50 and esg_waits[1] >= 150        # same rule for the two ESG requests
    assert by_agent["quotation_agent"][0][0] < 50           # Quotation never waited
    assert len({so for v in by_agent.values() for _, _, so in v}) == 5   # 5 different sub-organizers
    # parallel across agents: ~2 agent-runs deep, far less than 5 serial runs
    serial_ms = 5 * 250
    assert wall_ms < serial_ms * 0.8, wall_ms
    assert load["organizer_pool_active"] == 0 and load["organizer_pool_queued"] == 0
    w = load["agent_lock_wait_times"]
    assert w["gifting_agent"]["had_to_wait"] == 1 and w["quotation_agent"]["had_to_wait"] == 0
    assert eng.ledger.verify().valid                                     # ledger intact under concurrency
    assert all(r.json()["global_crag"]["verdict"] for r, _ in res)       # global CRAG ran for every request


def test_pool_full_requests_wait_in_gate(tmp_path, app_for):
    llm = SlowLLM(delay=0.2)
    eng = _engine(tmp_path, llm, organizer_pool_size=2)
    app = app_for(eng)
    prompts = [f"Send me a quotation for {300 + i} hampers" for i in range(4)]
    res, _, load = asyncio.run(_fire(app, prompts))
    lanes = sorted(r.headers["x-edge-lane"] for r, _ in res)
    assert lanes == ["slow", "slow", "standard", "standard"]
    assert set(load["organizer_pool"]["handled"]) == {"sub-organizer-1", "sub-organizer-2"}


def test_same_conversation_is_serialised(tmp_path):
    eng = _engine(tmp_path, SlowLLM(delay=0.1))
    ts = [threading.Thread(target=eng.pool.members[i].handle,
                           args=(f"Send me a quotation for {10 + i} hampers", "same-session", "u")) for i in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    hist = eng.memory.history("same-session")
    assert len(hist) == 6 and [m.role for m in hist] == ["user", "assistant"] * 3   # never interleaved
