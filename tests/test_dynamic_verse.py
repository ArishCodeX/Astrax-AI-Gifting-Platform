"""Pyramid Verse Part 3 tests: the Dynamic Routing Verse (AurX, MemX, CerX) - 10 intelligence agents.
Focus: TimeTravelerAgent (Journe rollback by request) and TaskPrioritizer (multi-agent DAG execution);
the other 8 agents get at least one test each, plus the API."""
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from edge_si.config import EdgeSIConfig
from edge_si.dynamic_verse.aurx import IntentClassifier
from edge_si.dynamic_verse.cerx import CycleError, HallucinationChecker, TaskPrioritizer, merge_state
from edge_si.dynamic_verse.memx import SUMMARY_PROMPT, ContextCompressor
from edge_si.engine import EdgeSIEngine
from edge_si.fusion import journe
from edge_si.llm.base import LLMError, LLMMessage, LLMResponse

HAMPER_A = "Build 300 eco gift hampers under 1500 rupees"
HAMPER_B = "Build 120 eco gift hampers under 1200 rupees"
HAMPER_C = "Build 50 eco gift hampers under 900 rupees"


def _engine(tmp_path, **kw):
    cfg = EdgeSIConfig()
    cfg.data_dir, cfg.llm_provider = tmp_path, "mock"
    for k, v in kw.items():
        setattr(cfg, k, v)
    return EdgeSIEngine(cfg)


def _dv_blocks(eng, action=None):
    bs = eng.ledger.blocks(kind="dynamic_verse", limit=10_000)
    return [b for b in bs if action is None or b.payload["action"] == action]


def _steps(out):
    return [s["step"] for s in out.trace]


# ================================================================ TimeTravelerAgent
def test_time_traveler_restores_the_previous_hamper(tmp_path):
    eng = _engine(tmp_path)
    a = eng.organizer.handle(HAMPER_A, session_id="acme")
    hamper_a = journe.recall(eng.memory.state("acme"), "hamper")
    eng.organizer.handle(HAMPER_B, session_id="acme")
    assert journe.recall(eng.memory.state("acme"), "hamper")["quantity"] == 120
    out = eng.organizer.handle("Actually, go back to the previous hamper", session_id="acme")
    state = eng.memory.state("acme")
    assert journe.recall(state, "hamper") == hamper_a and state["last_hamper"] == hamper_a
    assert out.decision["path"] == "time_travel" and "agent" not in _steps(out) and out.result is None
    assert out.answer.startswith("Done. I went back") and "300 hampers" in out.answer
    blk = _dv_blocks(eng, "time_travel")[0]
    assert blk.verdict == "RESTORE" and blk.payload["version"] == 1 and blk.payload["from_request"] == a.request_id
    assert blk.payload["for_request"] == out.request_id and eng.ledger.verify().valid


def test_follow_up_agents_use_the_restored_hamper(tmp_path):
    eng = _engine(tmp_path)
    eng.organizer.handle(HAMPER_A, session_id="s")
    eng.organizer.handle(HAMPER_B, session_id="s")
    eng.organizer.handle("Please revert to the earlier hamper", session_id="s")
    esg = eng.organizer.handle("How much CO2 will that save?", session_id="s")
    assert esg.result["agent_id"] == "esg_agent"
    assert journe.recall(eng.memory.state("s"), "hamper")["quantity"] == 300


def test_going_back_twice_toggles_and_original_and_steps(tmp_path):
    eng = _engine(tmp_path)
    for p in (HAMPER_A, HAMPER_B, HAMPER_C):
        eng.organizer.handle(p, session_id="s")
    qty = lambda: journe.recall(eng.memory.state("s"), "hamper")["quantity"]
    eng.organizer.handle("go back to the previous hamper", session_id="s")
    assert qty() == 120
    eng.organizer.handle("go back to the previous hamper", session_id="s")
    assert qty() == 50                                    # the one we just left: going back is reversible
    eng.organizer.handle("restore the original hamper please", session_id="s")
    assert qty() == 300
    hist = eng.dynamic.time_traveler.history("s")
    assert [h["version"] for h in hist][:3] == [1, 2, 3] and all("state" not in h for h in hist)


def test_time_travel_restores_dependent_facts_too(tmp_path):
    eng = _engine(tmp_path)
    eng.organizer.handle(HAMPER_A, session_id="s")
    eng.organizer.handle("How much will it cost to ship these hampers pan-India?", session_id="s")
    ship_a = journe.recall(eng.memory.state("s"), "shipping")
    eng.organizer.handle(HAMPER_B, session_id="s")
    eng.organizer.handle("What would shipping these cost nationally?", session_id="s")
    assert journe.recall(eng.memory.state("s"), "shipping") != ship_a
    out = eng.organizer.handle("undo that, go back 2 steps", session_id="s")
    st = eng.memory.state("s")
    assert journe.recall(st, "shipping") == ship_a and journe.recall(st, "hamper")["quantity"] == 300
    assert "shipping" in out.answer


def test_time_travel_with_nothing_to_restore(tmp_path):
    eng = _engine(tmp_path)
    out = eng.organizer.handle("go back to the previous hamper", session_id="new")
    assert "no earlier version" in out.answer and _dv_blocks(eng, "nothing_to_restore")


# =================================================================== TaskPrioritizer
def test_dag_orders_dependencies_and_groups_levels():
    tp = TaskPrioritizer(SimpleNamespace(write=lambda *a, **k: {"ts": 0, "ledger_block": {}}))
    p = tp.build(["tax_agent", "shipping_agent", "gifting_agent"])
    assert p.order == ["gifting_agent", "shipping_agent", "tax_agent"]
    assert p.levels == [["gifting_agent"], ["shipping_agent"], ["tax_agent"]]
    assert ("gifting_agent", "tax_agent") in p.edges and ("shipping_agent", "tax_agent") in p.edges
    assert p.hard_deps["tax_agent"] == ["gifting_agent"]                    # shipping is a soft dependency
    wide = tp.build(["vendor_agent", "esg_agent", "gifting_agent", "inventory_agent", "greeting_card_agent"])
    assert wide.levels[0] == ["gifting_agent", "greeting_card_agent"]       # independent work starts at once
    assert wide.order.index("inventory_agent") < wide.order.index("vendor_agent")
    assert tp.build(["tax_agent", "shipping_agent"]).order == ["shipping_agent", "tax_agent"]


def test_dag_cycle_is_rejected():
    tp = TaskPrioritizer(SimpleNamespace(write=lambda *a, **k: {}),
                         deps={"a": [("b", True)], "b": [("a", True)]})
    with pytest.raises(CycleError):
        tp.build(["a", "b"])


def test_multi_agent_request_runs_as_a_dag(tmp_path):
    eng = _engine(tmp_path)
    prompt = "Do the taxes, calculate shipping and build 300 eco gift hampers under 1500 rupees"
    out = eng.organizer.handle(prompt, session_id="dag")
    assert out.decision["path"] == "dag" and out.decision["agent_id"] == "task_prioritizer"
    dag = out.result["data"]["dag"]
    assert dag["order"] == ["gifting_agent", "shipping_agent", "tax_agent"]         # not the order they were asked
    assert [n["status"] for n in dag["nodes"]] == ["done", "done", "done"]
    snap = journe.snapshot(eng.memory.state("dag"))
    assert [e["by"] for e in snap["stack"]] == ["gifting_agent", "shipping_agent", "tax_agent"]
    tax = out.result["data"]["tax"]
    assert any(l["id"] == "SHIP" for l in tax["lines"])                    # tax saw the shipping result
    assert tax["quantity"] == 300 and out.result["data"]["shipping"]["quantity"] == 300
    assert "**1. Hamper**" in out.answer and "**3. GST**" in out.answer and "Total payable" in out.answer
    assert f"₹{tax['order']['total']:,.0f}" in out.answer
    assert _dv_blocks(eng, "dag_executed")[0].verdict == "DONE" and _dv_blocks(eng, "results_merged")
    assert [s["agent_id"] for s in out.trace if s["step"] == "agent"] == dag["order"]
    assert not out.cacheable


def test_dag_skips_dependants_when_a_hard_dependency_fails(tmp_path):
    eng = _engine(tmp_path)
    out = eng.organizer.handle("Build 300 eco gift hampers under 40 rupees, then calculate shipping and the taxes",
                               session_id="cheap")
    nodes = {n["agent_id"]: n for n in out.result["data"]["dag"]["nodes"]}
    assert nodes["gifting_agent"]["status"] == "failed"
    assert nodes["shipping_agent"]["status"] == "skipped" and nodes["tax_agent"]["blocked_by"] == ["gifting_agent"]
    assert "Skipped" in out.answer and _dv_blocks(eng, "dag_executed")[0].verdict == "PARTIAL"
    assert [s["agent_id"] for s in out.trace if s["step"] == "agent"] == ["gifting_agent"]


def test_single_intent_prompts_do_not_become_dags(tmp_path):
    eng = _engine(tmp_path)
    for p in (HAMPER_A, "Break down the taxes on P002 and P009 for 100 hampers shipped to another state"):
        assert eng.organizer.handle(p).decision["path"] != "dag"


# ======================================================================= the others
class _FakeLLM:
    """Scripted LLM: answers in order (the last one repeats); an Exception in the script is raised."""
    def __init__(self, *replies, provider="ollama", raw=None):
        self.replies, self.provider, self.model, self.raw, self.calls = list(replies), provider, "fake", raw, []

    def chat(self, messages, **kw):
        self.calls.append(messages)
        r = self.replies[min(len(self.calls), len(self.replies)) - 1]
        if isinstance(r, Exception):
            raise r
        return LLMResponse(r, self.provider, self.model, raw=dict(self.raw or {}))


def test_intent_classifier_tier1_embedding_routes_instantly(tmp_path):
    eng = _engine(tmp_path)
    ic = eng.dynamic.intents
    spy = _FakeLLM('{"agent_id": "tax_agent", "confidence": 0.9}')
    ic.llm_getter = lambda: spy
    it = ic.classify("Generate an ESG impact certificate for order 1042")
    assert it.tier == "embedding" and it.primary == "esg_agent" and it.score >= 0.75 and not it.multi_task
    assert ic.resolve(it) is it and not spy.calls                             # tier 1: no LLM call at all
    assert IntentClassifier.intent_text("Build 300 hampers under ₹1,500 for P009") == "Build hampers under for P009"


def test_intent_classifier_tier2_llm_only_in_the_ambiguous_band(tmp_path):
    eng = _engine(tmp_path)
    ic = eng.dynamic.intents
    llm = _FakeLLM('{"agent_id": "shipping_agent", "confidence": 0.82, "reasoning": "freight cost"}')
    ic.llm_getter = lambda: llm
    it = ic.classify("calculate shipping")
    assert 0.5 <= it.score < 0.75 and it.tier == "pending" and not llm.calls  # lazy: nothing spent yet
    it = ic.resolve(it)
    assert it.tier == "llm" and it.primary == "shipping_agent" and len(llm.calls) == 1
    assert "JSON" in llm.calls[0][0].content and "shipping_agent" in llm.calls[0][0].content
    ic.resolve(ic.classify("calculate shipping"))
    assert len(llm.calls) == 1                                                # cached
    bad = _FakeLLM('{"agent_id": "pizza_agent", "confidence": 0.99}')
    ic.llm_getter = lambda: bad
    assert ic.resolve(ic.classify("check stock")).tier == "none"               # invented agent is refused
    weak = ic.classify("hello there, lovely weather today")
    assert weak.score < 0.5 and weak.tier == "none" and weak.primary is None   # below 0.5: no route, no LLM


def test_intent_classifier_detects_multi_task_prompts(tmp_path):
    eng = _engine(tmp_path)
    ic = eng.dynamic.intents
    it = ic.classify("Check stock, find vendors and write greeting cards for Diwali")
    assert it.agents == ["inventory_agent", "vendor_agent", "greeting_card_agent"] and it.multi_task
    it = ic.classify("Do the taxes, calculate shipping and build 300 eco gift hampers under 1500 rupees")
    assert set(it.agents) == {"tax_agent", "shipping_agent", "gifting_agent"} and it.multi_task
    assert {s["tier"] for s in it.segments} <= {"embedding", "llm"}
    assert not ic.classify("ship these hampers to Pune").multi_task
    assert not ic.classify("Break down the taxes on P002, N003 and P013").multi_task


def test_semantic_router_v2_asks_instead_of_guessing(tmp_path):
    eng = _engine(tmp_path)
    rv2 = eng.dynamic.router_v2
    c = lambda a, t: SimpleNamespace(agent_id=a, total=t)
    route = SimpleNamespace(source="hybrid", candidates=[c("vendor_agent", 0.21), c("inventory_agent", 0.20)])
    dec = SimpleNamespace(agent_id="vendor_agent", path="organizer_llm")
    none = SimpleNamespace(agents=[])
    q = rv2.clarify("sort out the boxes", route, dec, none, [])
    assert q and "vendor" in q.lower() and q.endswith("?")
    assert _dv_blocks(eng, "clarifying_question")[0].verdict == "CLARIFY"
    assert rv2.clarify("x", route, dec, none, [LLMMessage("user", "hi")]) is None            # has context
    clear = SimpleNamespace(source="hybrid", candidates=[c("vendor_agent", 0.30), c("inventory_agent", 0.10)])
    assert rv2.clarify("x", clear, dec, none, []) is None                                   # not a tie


def test_fallback_router_backup_then_human_si(tmp_path):
    eng = _engine(tmp_path)
    fb = eng.dynamic.fallback
    for _ in range(3):
        fb.record("quotation_agent", failed=True)
    assert fb.redirect("quotation_agent")["to"] == "gifting_agent"
    for _ in range(3):
        fb.record("gifting_agent", failed=True)
    assert fb.redirect("gifting_agent")["to"] == "human_si"
    assert fb.redirect("quotation_agent")["to"] == "human_si"               # its backup is tripped too
    fb.record("gifting_agent", failed=False)
    assert fb.redirect("gifting_agent") is None
    assert [b.payload["action"] for b in _dv_blocks(eng)][:2] == ["agent_restored", "rerouted"]


def test_fallback_router_sends_a_broken_agent_to_human_si(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    from edge_si.security import sandbox as sb

    def broken(**kw):
        raise RuntimeError("solver crashed")
    monkeypatch.setitem(sb.SANDBOX_FUNCTIONS, "optimize_hamper", (sb.HamperArgs, broken))
    outs = [eng.organizer.handle(f"Build {300 + i} eco gift hampers under 1500 rupees") for i in range(4)]
    assert "fallback_router" not in _steps(outs[2]) and "fallback_router" in _steps(outs[3])
    assert outs[3].needs_human and outs[3].human_si and outs[3].result["agent_id"] == "gifting_agent"
    assert _dv_blocks(eng, "agent_tripped")[0].payload["target_agent"] == "gifting_agent"
    # user-caused failures (budget too low) never trip it
    eng.dynamic.fallback.reset("gifting_agent")
    monkeypatch.undo()
    for _ in range(4):
        eng.organizer.handle("Build 300 eco gift hampers under 40 rupees")
    assert eng.dynamic.fallback.redirect("gifting_agent") is None


def test_context_compressor_summarises_instead_of_dropping(tmp_path):
    eng = _engine(tmp_path)
    m = eng.minimizer
    hist = []
    for i in range(10):
        hist += [LLMMessage("user", f"Turn {i}: we need {100 + i} hampers, budget ₹{1000 + 50 * i} each, with jute bags."),
                 LLMMessage("assistant", f"Noted turn {i}. I picked {3 + i % 3} items for ₹{900 + 40 * i} per hamper.")]
    res = m.compress("You are an agent.", hist, "what was the budget again?", budget=220)
    summary = [x for x in res.messages if x.content.startswith("Summary of the earlier conversation")]
    assert summary and res.summarized > 0 and "₹" in summary[0].content
    assert res.stats()["summarized_messages"] == res.summarized and res.compressed_tokens <= 220 + 10
    m.compress("You are an agent.", hist, "what was the budget again?", budget=220)
    assert eng.dynamic.compressor.stats["cache_hits"] == 1                 # same history: no second summary
    assert _dv_blocks(eng, "history_summarised")[0].payload["method"] == "extractive"


def test_state_syncer_binds_duplicate_to_the_same_journe(tmp_path):
    eng = _engine(tmp_path)
    eng.organizer.handle(HAMPER_A, session_id="sync")
    eng.ad.mini_zenith.spawn("shipping_agent", "test")
    dup = eng.ad.mini_zenith.dups["shipping_agent"]["shipping_agent@mz1"]["agent"]
    assert dup.communicator is eng.dynamic.communicator
    held, release = threading.Event(), threading.Event()

    def blocker():
        with eng.agent_locks.hold("shipping_agent", "b", "t"):
            held.set()
            release.wait(10)
    threading.Thread(target=blocker, daemon=True).start()
    held.wait(5)
    try:
        out = eng.organizer.handle("How much will it cost to ship these hampers pan-India?", session_id="sync")
    finally:
        release.set()
    step = next(s for s in out.trace if s["step"] == "state_syncer")
    assert step["duplicate"] == "shipping_agent@mz1" and step["same_state_object"] and "hamper" in step["journe_keys"]
    assert out.result["data"]["shipping"]["quantity"] == 300                 # the duplicate read the hamper
    assert {"duplicate_synced", "duplicate_bound"} <= {b.payload["action"] for b in _dv_blocks(eng)}


class _FakeCrossEncoder:
    """Stands in for cross-encoder/nli-MiniLM2-L6-H768: labels [contradiction, entailment, neutral]."""
    def __init__(self, contradict=()):
        self.contradict, self.pairs = contradict, []

    def predict(self, pairs, apply_softmax=True):
        self.pairs += pairs
        return [[0.9, 0.05, 0.05] if any(w in h.lower() for w in self.contradict) else [0.02, 0.95, 0.03]
                for _, h in pairs]


def test_hallucination_checker_nli_flags_contradictions(tmp_path):
    eng = _engine(tmp_path)
    ce = _FakeCrossEncoder(contradict=("diwali",))
    hc = HallucinationChecker(eng.dynamic.log, model_name="cross-encoder/nli-MiniLM2-L6-H768", cross_encoder=ce)
    data = {"esg": {"total": {"carbon_saved_kg": 1596.0, "plastic_avoided_g": 9000}}}
    off = SimpleNamespace(agent_id="esg_agent", output="Wishing you a sparkling Diwali with your family!", data=data)
    r = hc.check("How much CO2 do these hampers save?", "", off)
    assert r["verdict"] == "UNSUPPORTED" and r["backend"].startswith("nli:")
    assert r["unsupported_claims"][0]["nli"] == "contradiction"
    good = SimpleNamespace(agent_id="esg_agent", output="This order saves 1596 kg of CO2e.", data=data)
    r = hc.check("How much CO2 do these hampers save?", "", good)
    assert r["verdict"] == "SUPPORTED" and r["entailed"] == 1
    premise, claim = ce.pairs[-1]
    assert "carbon saved kg" in premise and "1596" in premise and "How much CO2" in premise and claim.startswith("This")


def test_hallucination_checker_maths_catches_ungrounded_numbers(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)             # model can't load here
    hc = HallucinationChecker(eng.dynamic.log)
    assert hc.model() is None and _dv_blocks(eng, "nli_unavailable")[0].verdict == "DEGRADED"
    data = {"hamper": {"total_price": 1500, "quantity": 300}}
    ok = SimpleNamespace(agent_id="gifting_agent", output="300 hampers at ₹1,500 each come to ₹450,000.", data=data)
    assert hc.check("Build 300 hampers", "", ok)["verdict"] == "SUPPORTED"     # 300 x 1500 is derivable
    bad = SimpleNamespace(agent_id="gifting_agent", output="300 hampers at ₹1,500 each come to ₹612,345.", data=data)
    r = hc.check("Build 300 hampers", "", bad)
    assert r["verdict"] == "UNSUPPORTED" and 612345 in r["unsupported_claims"][0]["ungrounded"]
    # a contradicting NLI model is trusted even when every number is grounded
    hc2 = HallucinationChecker(eng.dynamic.log, cross_encoder=_FakeCrossEncoder(contradict=("450,000",)))
    assert hc2.check("Build 300 hampers", "", ok)["verdict"] == "UNSUPPORTED"


def test_hallucination_checker_runs_before_global_crag_and_sends_to_human_si(tmp_path):
    eng = _engine(tmp_path)
    out = eng.organizer.handle(HAMPER_A)
    step = next(s for s in out.trace if s["step"] == "hallucination_checker")
    assert step["verdict"] == "SUPPORTED" and _steps(out).index("hallucination_checker") < _steps(out).index("global_crag")
    eng.dynamic.hallucination._model = _FakeCrossEncoder(contradict=("hamper", "₹"))
    out = eng.organizer.handle(HAMPER_B)
    step = next(s for s in out.trace if s["step"] == "hallucination_checker")
    assert step["verdict"] == "UNSUPPORTED" and out.needs_human


def test_cross_agent_communicator_tax_asks_shipping_live(tmp_path):
    eng = _engine(tmp_path)
    eng.organizer.handle(HAMPER_A, session_id="x")
    state = eng.memory.state("x")
    tax = eng.runtime.get("tax_agent")
    with eng.mesh.grant("test", "tax_agent"):
        r = tax.run("GST for these hampers including shipping charges", [], state)
    assert any(l["id"] == "SHIP" for l in r.data["tax"]["lines"])
    assert journe.recall(state, "shipping") is None                         # bypassed Journe
    blk = _dv_blocks(eng, "cross_agent_call")[0]
    assert blk.payload["caller"] == "tax_agent" and blk.payload["target"] == "shipping_agent" and blk.verdict == "CALL"
    with pytest.raises(ValueError):
        eng.dynamic.communicator.ask("tax_agent", "tax_agent", "x")


def test_dynamic_disabled_leaves_pipeline_as_before(tmp_path):
    eng = _engine(tmp_path, dynamic_enabled=False)
    out = eng.organizer.handle("Do the taxes, calculate shipping and build 300 eco gift hampers under 1500 rupees")
    assert out.decision["path"] != "dag" and not _dv_blocks(eng) and eng.minimizer.summarizer is None


# ============================================================================== API
def test_dynamic_verse_api(tmp_path, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app
    eng = _engine(tmp_path)
    monkeypatch.setattr(engine_mod, "_engine", eng)
    c = TestClient(app)
    st = c.get("/v1/dynamic_verse/status").json()
    assert len(st["agents"]) == 10 and {a["group"] for a in st["agents"].values()} == {"AurX", "MemX", "CerX"}
    plan = c.post("/v1/dynamic_verse/plan", json={"prompt": "calculate shipping and build 200 hampers under 1000"}).json()
    assert plan["runs_as_dag"] and plan["plan"]["order"] == ["gifting_agent", "shipping_agent"]
    r = c.post("/v1/chat", json={"prompt": HAMPER_A, "session_id": "api"})
    assert r.status_code == 200
    c.post("/v1/chat", json={"prompt": HAMPER_B, "session_id": "api"})
    r = c.post("/v1/chat", json={"prompt": "go back to the previous hamper", "session_id": "api"}).json()
    assert r["decision"]["path"] == "time_travel"
    assert len(c.get("/v1/dynamic_verse/versions/api").json()) == 3
    ask = c.post("/v1/dynamic_verse/ask", json={"caller": "tax_agent", "target": "shipping_agent",
                                                 "task": "ship nationally", "session_id": "api"}).json()
    assert ask["ok"] and ask["data"]["shipping"]["zone"] == "national"
    assert c.post("/v1/dynamic_verse/ask", json={"caller": "tax_agent", "target": "tax_agent", "task": "x"}).status_code == 422
    acts = c.get("/v1/dynamic_verse/actions").json()
    assert acts and all(b["kind"] == "dynamic_verse" for b in acts) and eng.ledger.verify().valid


# ============================================================ parallel DAG (CerX)
PARALLEL_PROMPT = "Build 300 eco gift hampers under 1500 rupees and write Diwali greeting card messages"


def _slow(monkeypatch, eng, agents, delay):
    """Wrap each agent's run() with a fixed delay and record when it started / ended and on which thread."""
    spans = {}
    for aid in agents:
        agent = eng.runtime.get(aid)
        orig = agent.run

        def run(task, history=None, state=None, _orig=orig, _aid=aid):
            st = time.perf_counter()
            time.sleep(delay)
            r = _orig(task, history, state)
            spans.setdefault(_aid, []).append((st, time.perf_counter(), threading.current_thread().name))
            return r
        monkeypatch.setattr(agent, "run", run)
    return spans


def test_parallel_dag_nodes_execute_at_the_same_time(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    delay = 0.6
    spans = _slow(monkeypatch, eng, ["gifting_agent", "greeting_card_agent"], delay)
    t = time.perf_counter()
    out = eng.organizer.handle(PARALLEL_PROMPT, session_id="par")
    wall = time.perf_counter() - t
    dag = out.result["data"]["dag"]
    assert dag["levels"] == [["gifting_agent", "greeting_card_agent"]]          # one level: independent nodes
    (g_st, g_en, g_th), = spans["gifting_agent"]
    (c_st, c_en, c_th), = spans["greeting_card_agent"]
    assert max(g_st, c_st) < min(g_en, c_en)                                    # the two runs overlap in time
    assert g_th != c_th and g_th.startswith("dag-l0") and c_th.startswith("dag-l0")
    assert wall < 2 * delay                                                     # sequential would need >= 1.2 s
    lvl = dag["execution"][0]
    assert lvl["parallel"] and lvl["wall_ms"] < 0.75 * lvl["sum_ms"]
    assert [n["status"] for n in dag["nodes"]] == ["done", "done"]
    facts = journe.snapshot(eng.memory.state("par"))["facts"]                   # both writes merged back
    assert {"hamper", "cards"} <= set(facts) and eng.memory.state("par")["last_hamper"]
    assert "**1. Hamper**" in out.answer and "**2. Greeting cards**" in out.answer
    assert any(s["step"] == "dag_parallel_level" for s in out.trace)
    assert _dv_blocks(eng, "dag_executed")[0].payload["parallel_levels"][0]["agents"] == dag["levels"][0]


def test_parallel_dag_can_be_switched_off(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    eng.dynamic.dag_max_parallel = 1
    delay = 0.3
    spans = _slow(monkeypatch, eng, ["gifting_agent", "greeting_card_agent"], delay)
    t = time.perf_counter()
    out = eng.organizer.handle(PARALLEL_PROMPT, session_id="seq")
    assert time.perf_counter() - t >= 2 * delay
    (g_st, g_en, _), = spans["gifting_agent"]
    (c_st, c_en, _), = spans["greeting_card_agent"]
    assert g_en <= c_st                                                         # strictly one after the other
    assert not out.result["data"]["dag"]["execution"][0]["parallel"]


def test_parallel_level_after_a_dependency_sees_the_merged_hamper(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    spans = _slow(monkeypatch, eng, ["shipping_agent", "esg_agent"], 0.4)
    out = eng.organizer.handle("Build 300 eco gift hampers under 1500 rupees, then work out the ESG impact "
                               "and calculate shipping", session_id="lvl")
    dag = out.result["data"]["dag"]
    assert dag["levels"] == [["gifting_agent"], ["shipping_agent", "esg_agent"]]
    assert [n["status"] for n in dag["nodes"]] == ["done", "done", "done"]
    (s_st, s_en, _), = spans["shipping_agent"]
    (e_st, e_en, _), = spans["esg_agent"]
    assert max(s_st, e_st) < min(s_en, e_en)
    hamper_total = out.result["data"]["hamper"]["total_price"]
    assert out.result["data"]["shipping"]["quantity"] == 300 and hamper_total <= 1500
    snap = journe.snapshot(eng.memory.state("lvl"))
    assert {"hamper", "shipping", "esg"} <= set(snap["facts"]) and snap["stack"][0]["by"] == "gifting_agent"
    assert [e["ts"] for e in snap["stack"]] == sorted(e["ts"] for e in snap["stack"])


def test_merge_state_under_a_lock_loses_no_writes():
    main = {}
    journe.publish(main, "gifting_agent", "hamper", {"total_price": 1000}, "hamper")
    base = __import__("copy").deepcopy(main)
    branches = []
    for i in range(8):
        b = __import__("copy").deepcopy(base)
        journe.publish(b, f"agent_{i}", f"key_{i}", i, f"write {i}")
        branches.append(b)
    lock = threading.Lock()

    def merge(b):
        with lock:
            merge_state(main, base, b)
    threads = [threading.Thread(target=merge, args=(b,)) for b in branches]
    [t.start() for t in threads]
    [t.join() for t in threads]
    facts = main["journe"]["facts"]
    assert {f"key_{i}" for i in range(8)} <= set(facts) and facts["hamper"]["value"] == {"total_price": 1000}
    assert len(main["journe"]["stack"]) == 9
    newer = __import__("copy").deepcopy(base)
    journe.publish(main, "gifting_agent", "hamper", {"total_price": 1200}, "rebuilt")
    assert merge_state(main, base, newer) == []                                 # untouched fact can't overwrite


# ======================================================== abstractive compressor (MemX)
HISTORY = [LLMMessage("user", "We need 300 hampers with P009 and N003, budget ₹1,500 each."),
           LLMMessage("assistant", "Done: 300 hampers at ₹1,490 each, total ₹447,000. Shipping next?"),
           LLMMessage("user", "Yes, ship to Pune. Swap P009 for P013 if it is cheaper.")]
GOOD = ("The buyer wants 300 hampers with P009 and N003 on a ₹1,500 budget, built at ₹1,490 each for ₹447,000 "
        "in total. They asked to ship to Pune and to swap P009 for P013 if cheaper.")


def _compressor(tmp_path, llm):
    eng = _engine(tmp_path)
    comp = eng.dynamic.compressor
    comp.llm_getter = lambda: llm
    return eng, comp


def test_compressor_abstractive_two_sentences(tmp_path):
    llm = _FakeLLM(GOOD)
    eng, comp = _compressor(tmp_path, llm)
    text = comp.summarize(HISTORY)
    assert text == GOOD and len(ContextCompressor.sentences(text)) == 2 and len(llm.calls) == 1
    assert llm.calls[0][0].content == SUMMARY_PROMPT == ("Summarize the following conversation history into exactly "
                                                         "2 dense sentences, keeping all budget numbers and product IDs.")
    blk = _dv_blocks(eng, "history_summarised")[0].payload
    assert blk["method"] == "abstractive" and not blk["retried"] and not blk["forced"]
    assert comp.last_method == "abstractive" and comp.stats["abstractive"] == 1


def test_compressor_retries_then_forces_exactly_two_sentences(tmp_path):
    three = "The buyer wants 300 hampers. They chose P009 and N003. Total is ₹447,000."
    llm = _FakeLLM(three)                                                       # ignores the rules twice
    eng, comp = _compressor(tmp_path, llm)
    text = comp.summarize(HISTORY)
    assert len(llm.calls) == 2 and "P013" in llm.calls[1][-1].content            # retry lists what was missing
    assert len(ContextCompressor.sentences(text)) == 2
    assert not ContextCompressor.missing(text, ContextCompressor.required_facts(
        "\n".join(m.content for m in HISTORY)))                                 # every ID / budget kept
    assert _dv_blocks(eng, "history_summarised")[0].payload["forced"]
    fixed = _FakeLLM("The buyer wants 300 hampers with P009 and N003.", GOOD)    # the retry fixes it
    eng, comp = _compressor(tmp_path / "b", fixed)
    assert comp.summarize(HISTORY) == GOOD and len(fixed.calls) == 2


def test_compressor_falls_back_to_extractive_only_when_the_llm_fails(tmp_path):
    for llm in (_FakeLLM(LLMError("ollama is down")),
                _FakeLLM(GOOD, raw={"fallback_reason": "connection refused"}),   # ResilientLLM's mock answered
                _FakeLLM(GOOD, provider="mock")):
        eng, comp = _compressor(tmp_path / llm.provider / str(id(llm)), llm)
        text = comp.summarize(HISTORY)
        assert text.startswith("User asked:") and comp.last_method == "extractive"
        assert _dv_blocks(eng, "history_summarised")[0].payload["method"] == "extractive"
