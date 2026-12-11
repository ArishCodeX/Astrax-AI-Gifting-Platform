"""Pyramid Verse Part 2 tests: the AD Verse (Claritus 2.0, Mini Zenith, Flourish) - 10 infrastructure agents.
Focus: MiniZenith (agent-level scaling) and StateReconciler (Journe rollback); the other 8 agents get one
test each, plus the API."""
import threading
import time

import pytest
from fastapi.testclient import TestClient

from edge_si.agents.gifting import GiftingAgent
from edge_si.config import EdgeSIConfig
from edge_si.crag.base import CRAGTrace
from edge_si.engine import EdgeSIEngine
from edge_si.fusion import journe
from edge_si.tools.base import Tool, ToolRegistry
from edge_si.traffic.zenith import Replica

HAMPER = "Build 300 eco gift hampers under 1500 rupees"
HAMPER2 = "Build 120 eco gift hampers under 1200 rupees"


def _engine(tmp_path, **kw):
    cfg = EdgeSIConfig()
    cfg.data_dir, cfg.llm_provider = tmp_path, "mock"
    for k, v in kw.items():
        setattr(cfg, k, v)
    return EdgeSIEngine(cfg)


def _ad_blocks(eng, action=None):
    bs = eng.ledger.blocks(kind="ad_verse", limit=10_000)
    return [b for b in bs if action is None or b.payload["action"] == action]


class _Blocker:
    """Holds an agent's lock from another thread (a long-running request on that agent)."""

    def __init__(self, eng, lane="gifting_agent"):
        self.eng, self.lane = eng, lane
        self.held, self.release = threading.Event(), threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        with self.eng.agent_locks.hold(self.lane, "blocker", "test"):
            self.held.set()
            self.release.wait(10)

    def __enter__(self):
        self.t.start()
        assert self.held.wait(5)
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.t.join(5)


def _lock_step(out):
    return next(s for s in out.trace if s["step"] == "agent_lock")


# ======================================================================= MiniZenith
def test_mini_zenith_spawns_duplicate_after_slow_lock_wait(tmp_path):
    eng = _engine(tmp_path)
    with _Blocker(eng) as b:
        threading.Timer(0.7, b.release.set).start()
        out = eng.organizer.handle(HAMPER, session_id="s1")
    step = _lock_step(out)
    assert step["waited_ms"] > 500 and step["lane"] == "gifting_agent"
    spawned = _ad_blocks(eng, "mini_zenith_spawned")
    assert len(spawned) == 1 and spawned[0].verdict == "SCALE_UP"
    assert spawned[0].payload["duplicate"] == "gifting_agent@mz1" and "MiniZenith spawned" in spawned[0].payload["summary"]
    dup = eng.ad.mini_zenith.dups["gifting_agent"]["gifting_agent@mz1"]["agent"]
    orig = eng.runtime.get("gifting_agent")
    assert dup is not orig and dup.tools is not orig.tools and dup.id == orig.id      # isolated copy, same agent
    assert len(eng.pool.members) == eng.cfg.organizer_pool_size                         # global pool untouched


def test_busy_agent_traffic_goes_to_the_duplicate_without_waiting(tmp_path):
    eng = _engine(tmp_path)
    eng.ad.mini_zenith.spawn("gifting_agent", "test")
    with _Blocker(eng):                                  # the original gifting agent is busy
        t0 = time.perf_counter()
        out = eng.organizer.handle(HAMPER2, session_id="s2")
        took = time.perf_counter() - t0
    step = _lock_step(out)
    assert step["lane"] == "gifting_agent@mz1" and step["waited_ms"] < 100 and took < 5
    assert out.result and out.result["agent_id"] == "gifting_agent" and "could not be authorised" not in out.answer
    assert out.result["data"]["hamper"]["quantity"] == 120                   # a real answer from the duplicate
    assert eng.ad.mini_zenith.stats["routed_to_duplicate"] == 1
    # with the original free again, traffic goes back to it
    assert _lock_step(eng.organizer.handle(HAMPER, session_id="s3"))["lane"] == "gifting_agent"


def test_mini_zenith_tick_sees_a_stuck_queue_and_caps_duplicates(tmp_path):
    eng = _engine(tmp_path, mini_zenith_max_dups=1)
    mz = eng.ad.mini_zenith
    with _Blocker(eng) as b:
        waiter = threading.Thread(target=lambda: eng.organizer.handle(HAMPER, session_id="w1"), daemon=True)
        waiter.start()
        time.sleep(0.65)
        assert eng.agent_locks.load("gifting_agent")["oldest_wait_ms"] > 500
        acts = mz.tick()
        assert [a["action"] for a in acts] == ["mini_zenith_spawned"]
        mz._last_spawn.clear()
        assert mz.spawn("gifting_agent", "again") is None                      # max_dups = 1
        b.release.set()
        waiter.join(10)
    assert mz.status()["duplicates"]["gifting_agent"][0]["lane"] == "gifting_agent@mz1"


def test_mini_zenith_does_not_spawn_for_short_waits_or_other_agents(tmp_path):
    eng = _engine(tmp_path)
    assert eng.ad.mini_zenith.observe("gifting_agent", 120.0) is None
    eng.organizer.handle(HAMPER, session_id="a")
    assert not _ad_blocks(eng, "mini_zenith_spawned") and eng.ad.mini_zenith.tick() == []


def test_idle_duplicates_are_retired(tmp_path):
    eng = _engine(tmp_path, mini_zenith_idle_s=0.0)
    eng.ad.mini_zenith.spawn("gifting_agent", "test")
    acts = eng.ad.mini_zenith.tick()
    assert [a["action"] for a in acts] == ["mini_zenith_retired"] and not eng.ad.mini_zenith.dups["gifting_agent"]
    assert _ad_blocks(eng, "mini_zenith_retired")[0].verdict == "SCALE_DOWN"


# ================================================================== StateReconciler
def _failing_registry():
    def boom(**kw):
        raise RuntimeError("carrier API crashed")
    return ToolRegistry([Tool("quote_shipping", "test tool", {"city": {"type": "string", "required": True}}, boom)])


class _Result:
    def __init__(self, passed):
        self.data, self.trace = {"crag_passed": passed}, []


def test_reconciler_rolls_back_half_written_journe_after_tool_crash(tmp_path):
    eng = _engine(tmp_path)
    state = {}
    journe.publish(state, "gifting_agent", "hamper", {"total_price": 1450}, "good hamper")
    txn = eng.ad.reconciler.begin("s1", state, "shipping_agent", "req-1")
    journe.publish(state, "shipping_agent", "shipping", {"partial": True}, "half a quote")
    call = _failing_registry().call("quote_shipping", {"city": "Pune"})
    assert not call.ok
    rec = txn.finish(_Result(passed=False))
    assert rec["action"] == "rollback" and rec["discarded_keys"] == ["shipping"]
    assert journe.keys(state) == ["hamper"] and journe.recall(state, "shipping") is None
    assert journe.recall(state, "hamper") == {"total_price": 1450}
    blk = _ad_blocks(eng, "journe_rolled_back")[0]
    assert blk.verdict == "ROLLBACK" and blk.request_id == "req-1" and "carrier API crashed" in blk.payload["reason"]


def test_reconciler_keeps_state_when_run_recovers_or_tool_never_failed(tmp_path):
    eng = _engine(tmp_path)
    rec = eng.ad.reconciler
    state = {}
    txn = rec.begin("s1", state, "shipping_agent")
    _failing_registry().call("quote_shipping", {"city": "Pune"})        # crashed once...
    journe.publish(state, "shipping_agent", "shipping", {"ok": True})
    assert txn.finish(_Result(passed=True)) is None                      # ...but CRAG corrected it
    txn = rec.begin("s1", state, "tax_agent")
    journe.publish(state, "tax_agent", "tax", {"gst": 18})
    assert txn.finish(_Result(passed=False)) is None                     # failed answer, no tool crash
    assert journe.keys(state) == ["shipping", "tax"] and not _ad_blocks(eng, "journe_rolled_back")
    assert rec.stats["commits"] == 2 and rec.last_good("s1")["journe_keys"] == ["shipping", "tax"]


def test_reconciler_rolls_back_when_the_agent_raises_mid_run(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    good = eng.organizer.handle(HAMPER, session_id="acme")
    state = eng.memory.state("acme")
    hamper = journe.recall(state, "hamper")
    assert hamper["quantity"] == 300

    def crash(self, task, history, state):
        journe.publish(state, self.id, "hamper", {"selected": [], "half": True}, "half-built")
        raise RuntimeError("OR-Tools worker died")
    monkeypatch.setattr(GiftingAgent, "_run", crash)
    with pytest.raises(RuntimeError, match="worker died"):
        eng.organizer.handle(HAMPER2, session_id="acme")
    assert journe.recall(state, "hamper") == hamper and state["last_hamper"] == hamper
    blk = _ad_blocks(eng, "journe_rolled_back")[0]
    assert blk.session_id == "acme" and "RuntimeError" in blk.payload["reason"]
    assert good.request_id != blk.request_id


def test_reconciler_through_the_pipeline_with_a_crashing_sandbox_tool(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    eng.organizer.handle(HAMPER, session_id="acme")
    state = eng.memory.state("acme")
    before = journe.recall(state, "hamper")
    from edge_si.security import sandbox as sb

    def broken(**kw):
        raise RuntimeError("solver crashed")
    monkeypatch.setitem(sb.SANDBOX_FUNCTIONS, "optimize_hamper", (sb.HamperArgs, broken))

    def half_then_tool(self, task, history, state):
        journe.publish(state, self.id, "hamper", {"draft": True}, "draft before solving")
        self._candidates = self.store.all()
        call = self.tools.call("optimize_hamper", {"max_budget": 1200, "quantity": 120})
        assert not call.ok
        return self._result("solver failed", CRAGTrace(self.id), {"crag_passed": False})
    monkeypatch.setattr(GiftingAgent, "_run", half_then_tool)
    out = eng.organizer.handle(HAMPER2, session_id="acme")
    step = next(s for s in out.trace if s["step"] == "state_reconciler")
    assert step["action"] == "rollback" and "solver crashed" in step["reason"]
    assert journe.recall(state, "hamper") == before


# ============================================================ the other 8 agents
def test_memory_allocator_caps_journe_at_50_keys(tmp_path):
    eng = _engine(tmp_path)
    state = eng.memory.state("big")
    for i in range(60):
        journe.publish(state, "vendor_agent", f"vendor_{i:02d}", i)
        state["journe"]["facts"][f"vendor_{i:02d}"]["ts"] = 1000 + i
    acts = eng.ad.memory_allocator.tick()
    assert len(acts) == 1 and len(state["journe"]["facts"]) == 50
    assert "vendor_00" not in state["journe"]["facts"] and "vendor_59" in state["journe"]["facts"]
    assert _ad_blocks(eng, "journe_trimmed")[0].payload["evicted"][:2] == ["vendor_00", "vendor_01"]


def test_cpu_governor_throttles_and_restores(tmp_path):
    eng = _engine(tmp_path)
    readings = iter([90.0, 80.0, 60.0])
    gov = eng.ad.cpu_governor
    gov.cpu_reader = lambda: next(readings)
    budget, out_tokens = eng.minimizer.budget, eng.llm.max_tokens
    assert [a["action"] for a in gov.tick()] == ["llm_throttled"]
    assert eng.minimizer.budget == budget // 2 and eng.llm.max_tokens == out_tokens // 2 and eng.minimizer.keep_last_turns == 1
    assert gov.tick() == []                                                  # 80%: still hot, no flapping
    assert [a["action"] for a in gov.tick()] == ["llm_restored"]
    assert eng.minimizer.budget == budget and eng.llm.max_tokens == out_tokens
    assert "Throttled LLM" in _ad_blocks(eng, "llm_throttled")[0].payload["summary"]


def test_cache_optimizer_prunes_old_and_never_hit_entries(tmp_path):
    eng = _engine(tmp_path)
    for p in ["eco hampers for 50 staff", "carbon saved by jute bags", "gift ideas under 900 rupees"]:
        eng.router.route(p)
    es = eng.cache.entries()
    es[0].created_at -= 7200                       # 2 h old
    es[1].created_at -= 900                        # 15 min, never hit
    es[2].hits = 3
    es[2].created_at -= 900                        # 15 min, but used
    act = eng.ad.cache_optimizer.prune()
    assert act["pruned"] == 2 and act["too_old"] == 1 and act["zero_hits"] == 1 and len(eng.cache) == 1
    assert _ad_blocks(eng, "cache_pruned")[0].payload["summary"].startswith("Pruned 2 cache entries")
    assert eng.ad.cache_optimizer.prune() is None                    # nothing left to prune -> no block


def test_db_sharder_mock_1000_products(tmp_path):
    eng = _engine(tmp_path)
    sh = eng.ad.db_sharder
    sim = sh.simulate(n_products=1000, n_categories=10)
    assert sim["shards"] == 10 and sum(sim["shard_sizes"]) == 1000 and sim["rows_per_query_sharded"] < 200
    cat = eng.products.all()[0].category
    res = sh.search("bamboo", category=cat)
    assert len(res["shards_scanned"]) == 1 and all(r["category"] == cat for r in res["results"])
    assert res["rows_scanned"] < len(eng.products)
    assert _ad_blocks(eng, "shard_simulation")


def test_replica_manager_removes_hung_replica(tmp_path):
    eng = _engine(tmp_path, replica_heartbeat_timeout_s=0.0)
    eng.zenith.replicas["r1"] = Replica("r1", "http://edge-si-replica-1:8000", time.time(), "ceo")
    rm = eng.ad.replicas
    assert rm.tick() == [] and "r1" in rm.last_beat
    assert rm.simulate_hang("r1")
    acts = rm.tick()
    assert [a["action"] for a in acts] == ["replica_removed"] and "r1" not in eng.zenith.replicas


def test_flourish_restarts_dead_monitor_and_replaces_hung_sub_organizer(tmp_path):
    eng = _engine(tmp_path, flourish_hung_s=1.0)

    class Svc:
        def __init__(self):
            self._stop, self.started = threading.Event(), 0
            self._thread = threading.Thread(target=lambda: None)
            self._thread.start()
            self._thread.join()                     # died without being stopped

        def start(self):
            self.started += 1
            self._thread = threading.Thread(target=self._stop.wait, daemon=True)
            self._thread.start()
    svc = Svc()
    fl = eng.ad.flourish
    fl.services = {"fake_monitor": svc}
    name = eng.pool.members[0].name
    eng.pool._free.remove(eng.pool.members[0])
    eng.pool._busy[name] = time.time() - 30         # stuck for 30 s
    acts = fl.tick()
    svc._stop.set()
    kinds = [a["action"] for a in acts]
    assert "service_restarted" in kinds and svc.started == 1
    assert "sub_organizer_replaced" in kinds and name not in [m.name for m in eng.pool.members]
    assert eng.pool.size == eng.cfg.organizer_pool_size


def test_rollback_agent_reverts_failed_prompt_hardening(tmp_path):
    eng = _engine(tmp_path)
    eng.controls.add_prompt_patch("gifting_agent", "old rule")
    eng.controls.add_prompt_patch("gifting_agent", "NEVER mention budgets")
    old = eng.router.route("eco gift ideas for a team of 40")         # cached before the hardening: kept
    eng.cache.update_metadata(old.cache_entry_id, agent_id="gifting_agent")
    rb = eng.ad.rollback
    rb.on_devops({"agent_id": "gifting_agent", "action": "prompt_hardening",
                  "detail": {"prompt_rules_added": ["NEVER mention budgets"]}})
    r = eng.router.route("hampers under 700 rupees")                    # cached under the bad prompt
    eng.cache.update_metadata(r.cache_entry_id, agent_id="gifting_agent")
    assert rb.status()["pending_hardening"] == ["gifting_agent"]
    rb.on_devops({"agent_id": "gifting_agent", "action": "safe_mode"})     # hardening didn't work
    assert eng.controls.prompt_patches("gifting_agent") == ["old rule"]
    assert eng.cache.get(r.cache_entry_id) is None and eng.cache.get(old.cache_entry_id) is not None
    blk = _ad_blocks(eng, "prompt_rolled_back")[0]
    assert blk.verdict == "ROLLBACK" and blk.payload["removed_rules"] == ["NEVER mention budgets"]


def test_devops_listener_is_wired(tmp_path):
    eng = _engine(tmp_path)
    assert eng.ad.rollback.on_devops in eng.devops.listeners


def test_claritus_core_tracks_state_and_health_changes(tmp_path):
    eng = _engine(tmp_path)
    snap = eng.ad.claritus.snapshot()
    assert snap["pool_size"] == eng.cfg.organizer_pool_size and snap["active_requests"] == 0
    assert {"treewinder", "cyber_verse", "devops", "human_si", "zenith", "sandbox", "ad_verse"} <= set(snap["verses"])
    assert eng.ad.claritus.tick() == []                    # first pass is the baseline
    eng.ad.cpu_governor.cpu_reader = lambda: 99.0
    eng.ad.cpu_governor.tick()
    acts = eng.ad.claritus.tick()
    assert acts and acts[0]["verdict"] == "DEGRADED" and "ad_verse healthy -> degraded" in acts[0]["summary"]


def test_ad_disabled_leaves_pipeline_unhooked(tmp_path):
    eng = _engine(tmp_path, ad_enabled=False)
    assert eng.organizer.ad_verse is None
    out = eng.organizer.handle(HAMPER)
    assert _lock_step(out)["lane"] == "gifting_agent" and not _ad_blocks(eng)


# =============================================================================== API
def test_ad_verse_api(tmp_path, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app
    eng = _engine(tmp_path)
    monkeypatch.setattr(engine_mod, "_engine", eng)
    c = TestClient(app)
    st = c.get("/v1/ad_verse/status").json()
    assert len(st["agents"]) == 10 and {a["group"] for a in st["agents"].values()} == {"Claritus 2.0", "Mini Zenith", "Flourish"}
    assert c.get("/v1/ad_verse/claritus").json()["pool_size"] == eng.pool.size
    assert c.post("/v1/chat", json={"prompt": HAMPER, "session_id": "api1"}).status_code == 200
    assert c.get("/v1/ad_verse/checkpoints/api1").json()["journe_keys"] == ["hamper"]
    assert c.get("/v1/ad_verse/checkpoints/nope").status_code == 404
    assert c.get("/v1/ad_verse/shards", params={"simulate": True}).json()["products"] == 1000
    assert c.post("/v1/ad_verse/rollback/gifting_agent").json()["action"] == "prompt_rolled_back"
    assert c.post("/v1/ad_verse/tick", params={"prune_cache": True}).status_code == 200
    acts = c.get("/v1/ad_verse/actions").json()
    assert acts and all(b["kind"] == "ad_verse" for b in acts) and eng.ledger.verify().valid
    dep = {"deployment_id": "dep-9", "tenant": "acme", "step": "health_check", "status": "FAILED", "detail": {}}
    assert c.post("/v1/devops/deployments", json=dep).status_code == 201
    assert _ad_blocks(eng)[0].verdict == "ROLLBACK"
