"""Pyramid Verse Part 4 tests: the Pyramid Apex - 30-agent mega-dashboard, Human SI escalations attributed to
the verse + agent that raised them, the Mega-Mermaid diagram, and booting all 3 verses cleanly."""
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from edge_si.apex import escalation
from edge_si.apex.mermaid import pyramid_mermaid
from edge_si.apex.registry import AGENTS, GROUPS, VERSES
from edge_si.config import EdgeSIConfig
from edge_si.cyber_verse.base import CyberRequest
from edge_si.engine import EdgeSIEngine
from edge_si.human_si.queue import HumanSI

ROOT = Path(__file__).resolve().parent.parent
HAMPER = "Build 300 eco gift hampers under 1500 rupees"


def _engine(tmp_path, **kw):
    cfg = EdgeSIConfig()
    cfg.data_dir, cfg.llm_provider = tmp_path, "mock"
    for k, v in kw.items():
        setattr(cfg, k, v)
    return EdgeSIEngine(cfg)


def _client(eng, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app
    monkeypatch.setattr(engine_mod, "_engine", eng)
    return TestClient(app)


class _Contradicts:
    """Stand-in NLI cross-encoder that contradicts every claim."""
    def predict(self, pairs, apply_softmax=True):
        return [[0.95, 0.03, 0.02] for _ in pairs]


# ===================================================================== the 30 agents
def test_registry_matches_the_three_live_verses(tmp_path):
    eng = _engine(tmp_path)
    assert len(AGENTS) == 30 and len({a.id for a in AGENTS}) == 30
    live = {"cyber": eng.cyber.agents, "ad": eng.ad.agents, "dynamic": eng.dynamic.agents}
    for verse, agents in live.items():
        mine = [a for a in AGENTS if a.verse == verse]
        assert {a.id for a in mine} == set(agents) and len(mine) == 10
        for a in mine:
            inst = agents[a.id]
            assert getattr(inst, "triangle", None) == a.group or getattr(inst, "group", None) == a.group, a.id
        assert {a.group for a in mine} == set(GROUPS[verse])


def test_apex_status_endpoint_covers_all_30_agents(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    eng.organizer.handle(HAMPER)
    c = _client(eng, monkeypatch)
    st = c.get("/v1/apex/status").json()
    assert st["pyramid"]["agents"] == 30 and st["pyramid"]["verses"] == 3
    assert {v: x["position"] for v, x in st["verses"].items()} == {"cyber": "base", "ad": "left", "dynamic": "right"}
    assert all(x["agents"] == 10 for x in st["verses"].values())
    assert st["apex"]["position"] == "apex" and "open_by_verse" in st["apex"]["stats"]
    ids = [a["id"] for a in st["agents"]]
    assert sorted(ids) == sorted(a.id for a in AGENTS)
    for a in st["agents"]:
        assert a["health"] in ("healthy", "degraded", "critical", "stopped", "disabled") and a["health_reasons"]
        assert isinstance(a["metrics"], dict) and {"mode", "active", "active_count"} <= set(a["threads"])
    hc = next(a for a in st["agents"] if a["id"] == "hallucination_checker")
    assert hc["metrics"]["verdicts"]["SUPPORTED"] >= 1                     # live metrics, not a template
    assert st["core"]["ledger"]["chain_valid"] and len(st["core"]["swarm"]) == 10
    one = c.get("/v1/apex/agents/task_prioritizer").json()
    assert one["verse"] == "dynamic" and one["group"] == "CerX"
    assert c.get("/v1/apex/agents/pizza_agent").status_code == 404


def test_apex_status_is_admin_only(tmp_path, monkeypatch):
    eng = _engine(tmp_path, auth_enabled=True)
    c = _client(eng, monkeypatch)
    assert c.get("/v1/apex/status").status_code == 401


def test_active_threads_are_measured_live(tmp_path):
    """A thread parked inside one of the agent's own methods shows up as active; when it leaves, it is gone."""
    eng = _engine(tmp_path)
    tp = eng.dynamic.prioritizer
    inside, release = threading.Event(), threading.Event()

    def park(self):
        inside.set()
        release.wait(5)
    tp.park = park.__get__(tp)
    th = threading.Thread(target=tp.park, name="dag-l0_probe")
    th.start()
    inside.wait(2)
    try:
        a = eng.apex.agent("task_prioritizer")
        assert a["threads"]["active"] == ["dag-l0_probe"] and a["threads"]["active_count"] == 1
        st = eng.apex.status()
        assert st["verses"]["dynamic"]["active_threads"] == 1 and st["pyramid"]["active_threads"] == 1
    finally:
        release.set()
        th.join()
    assert eng.apex.agent("task_prioritizer")["threads"]["active_count"] == 0


def test_health_rules(tmp_path):
    eng = _engine(tmp_path)
    health = lambda aid: eng.apex.agent(aid)
    assert health("fallback_router")["health"] == "healthy"
    for _ in range(3):
        eng.dynamic.fallback.record("quotation_agent", failed=True)
    a = health("fallback_router")
    assert a["health"] == "degraded" and "quotation_agent" in a["health_reasons"][0]
    gov = eng.ad.cpu_governor
    gov.cpu_reader = lambda: 97.0
    gov.tick()                                                             # really throttles the LLM
    assert health("cpuv_governor")["health"] in ("degraded", "stopped")
    assert any("throttled" in r for r in health("cpuv_governor")["health_reasons"])
    eng.ad.log.write("cache_optimizer", "agent_error", "cache_optimizer failed: boom", "ERROR")
    assert health("cache_optimizer")["health"] == "critical"
    assert health("claritus_core")["health"] == "stopped"                 # AD loop not started in tests
    eng.ad.start()
    try:
        assert health("claritus_core")["health"] == "healthy"
        assert health("claritus_core")["threads"]["background"] == {"name": "ad-verse", "alive": True}
    finally:
        eng.ad.stop()


def test_a_switched_off_verse_shows_as_disabled(tmp_path):
    eng = _engine(tmp_path, dynamic_enabled=False)
    st = eng.apex.status()
    assert st["verses"]["dynamic"]["health"] == "disabled" and not st["verses"]["dynamic"]["enabled"]
    assert all(a["health"] == "disabled" for a in st["agents"] if a["verse"] == "dynamic")
    assert "20/30" in eng.apex.boot_line()


# ======================================================= Human SI: which verse, which agent
def _ticket(eng, out):
    assert out.needs_human and out.human_si
    return eng.human_si.get(out.human_si["ticket_id"])


def test_hallucination_flag_is_a_dynamic_verse_escalation(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    eng.dynamic.hallucination._model = _Contradicts()
    out = eng.organizer.handle(HAMPER, user_id="buyer1")
    t = _ticket(eng, out)
    assert (t.verse, t.trigger, t.detected_by, t.failed_agent) == \
        ("dynamic", "hallucination_flag", "hallucination_checker", "gifting_agent")
    assert t.escalation["layer"] == "CerX" and t.escalation["path"] == \
        ["gifting_agent", "hallucination_checker", "dynamic_verse", "human_si"]
    assert out.human_si["verse"] == "dynamic" and out.human_si["failed_agent"] == "gifting_agent"
    assert eng.ledger.blocks(kind="human_si")[0].payload["ticket"]["verse"] == "dynamic"
    c = _client(eng, monkeypatch)
    rows = c.get("/v1/apex/escalations", params={"verse": "dynamic"}).json()["tickets"]
    assert [r["id"] for r in rows] == [t.id]
    assert c.get("/v1/apex/escalations", params={"verse": "cyber"}).json()["tickets"] == []
    assert c.get("/v1/human_si/queue", params={"verse": "dynamic"}).json()["tickets"][0]["detected_by"] == \
        "hallucination_checker"
    assert c.get("/v1/apex/escalations", params={"verse": "moon"}).status_code == 422
    st = c.get("/v1/apex/status").json()
    assert next(a for a in st["agents"] if a["id"] == "hallucination_checker")["escalations_open"] == 1
    assert st["verses"]["dynamic"]["escalations_open"] == 1


def test_crag_failure_is_attributed_to_the_failing_agent(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    from edge_si.security import sandbox as sb

    def broken(**kw):
        raise RuntimeError("solver crashed")
    monkeypatch.setitem(sb.SANDBOX_FUNCTIONS, "optimize_hamper", (sb.HamperArgs, broken))
    t = _ticket(eng, eng.organizer.handle(HAMPER))
    assert t.reason == "agent_crag_failed"                                # Part 8 reason is unchanged
    assert (t.verse, t.trigger, t.detected_by, t.failed_agent) == \
        ("dynamic", "agent_crag_failed", "agent_crag", "gifting_agent")
    assert t.escalation["evidence"]


def test_tool_lockout_is_an_ad_verse_escalation(tmp_path):
    eng = _engine(tmp_path)
    eng.controls.disable_tools("gifting_agent", 60)
    t = _ticket(eng, eng.organizer.handle(HAMPER))
    assert t.reason == "tool_lockout" and t.priority == "high"
    assert (t.verse, t.trigger, t.detected_by, t.failed_agent) == ("ad", "tool_lockout", "devops_agent", "gifting_agent")


def test_zenith_scaling_approval_is_an_ad_verse_escalation(tmp_path):
    eng = _engine(tmp_path, zenith_auto_max=5)
    for i in range(eng.gate.slow_queue_max):
        eng.gate._queue.append(10_000 + i)
    ev = eng.zenith.check()
    t = eng.human_si.get(ev[-1]["ticket_id"])
    assert t.kind == "approval"
    assert (t.verse, t.trigger, t.detected_by, t.failed_agent) == ("ad", "zenith_scaling", "zenith", "organizer_pool")
    assert t.escalation["layer"] == "Mini Zenith" and any("slow queue" in e for e in t.escalation["evidence"])
    assert eng.human_si.stats()["open_by_verse"] == {"cyber": 0, "ad": 1, "dynamic": 0}


def test_dlp_withheld_answer_is_a_cyber_verse_escalation(tmp_path):
    eng = _engine(tmp_path)
    sysprompt = eng.runtime.get("gifting_agent").system_prompt()
    v = eng.cyber.inspect(CyberRequest(user_id="buyer1", role="buyer", ip="10.0.0.5", prompt=HAMPER))
    resp = {"answer": "Sure. " + sysprompt, "request_id": "req-leak", "session_id": "s1",
            "result": {"agent_id": "gifting_agent", "output": sysprompt}}
    out = eng.cyber.egress(v, resp)
    assert out["cyber_verse"]["egress"]["dlp"] == "BLOCK" and sysprompt not in out["answer"]
    t = eng.human_si.get(out["human_si"]["ticket_id"])
    assert (t.verse, t.trigger, t.detected_by, t.failed_agent) == ("cyber", "dlp_withheld", "dlp", "gifting_agent")
    assert t.reason == "dlp_withheld" and sysprompt not in t.ai_answer and t.id in out["answer"]
    assert out["needs_human"]


def test_compliance_review_is_a_cyber_verse_escalation(tmp_path):
    eng = _engine(tmp_path)
    out = eng.organizer.handle("Is this eco hamper with P002, N003 and P013 compliant with our gift policy? "
                               "We market it as carbon neutral.", user_id="buyer1")
    t = _ticket(eng, out)
    assert t.reason == "compliance_review" and (t.verse, t.trigger) == ("cyber", "compliance_review")


def test_attribution_survives_a_restart_and_old_tickets_get_one(tmp_path):
    eng = _engine(tmp_path)
    eng.controls.disable_tools("gifting_agent", 60)
    t = _ticket(eng, eng.organizer.handle(HAMPER))
    eng.treewinder.record_event("human_si", {"event": "queued", "ticket": {
        "id": "HSI-0000beef", "request_id": "old-1", "session_id": "s", "user_id": "u", "agent_id": "esg_agent",
        "prompt": "p", "reason": "flagged_for_review", "reason_detail": ["low grounding"], "ai_answer": "",
        "priority": "normal", "created_at": time.time()}}, request_id="old-1", agent_id="esg_agent", verdict="QUEUED")
    again = HumanSI(eng.treewinder, eng.products, eng.memory)               # rebuilt from the ledger
    assert (again.get(t.id).verse, again.get(t.id).failed_agent) == ("ad", "gifting_agent")
    old = again.get("HSI-0000beef")                                        # queued before the apex existed
    assert (old.verse, old.trigger, old.detected_by, old.failed_agent) == \
        ("dynamic", "global_crag_flag", "global_crag", "esg_agent")


def test_every_trigger_maps_to_one_of_the_three_verses():
    assert {t["verse"] for t in escalation.TRIGGERS.values()} == {"cyber", "ad", "dynamic"}
    e = escalation.make("hallucination_flag", "tax_agent", ["x"])
    assert e["verse_name"] == "Dynamic Routing Verse" and escalation.path(e)[-1] == "human_si"


# =================================================================== Mega-Mermaid
def test_mega_mermaid_diagram(tmp_path, monkeypatch):
    d = pyramid_mermaid()
    assert d.startswith("flowchart TD")
    for sub in ("subgraph APEX", "subgraph CORE", "subgraph AD", "subgraph DYN", "subgraph CYBER"):
        assert sub in d
    for a in AGENTS:
        assert f"a_{a.id}[" in d, a.id
    for g in sum(GROUPS.values(), []):
        assert g.split()[0] in d
    for trig in escalation.TRIGGERS:
        assert trig.replace("_", " ") in d
    assert d.index("subgraph APEX") < d.index("subgraph CORE") < d.index("subgraph CYBER")   # apex, core, base
    assert d.index("subgraph AD[") < d.index("subgraph DYN[")                                # left, right
    assert (ROOT / "docs" / "pyramid_verse.mmd").read_text(encoding="utf-8") == d            # docs copy in sync
    eng = _engine(tmp_path)
    assert _client(eng, monkeypatch).get("/v1/apex/diagram").json()["diagram"] == d


# =================================================================== boot
def test_boot_check_starts_and_stops_all_three_verses(tmp_path):
    sys.path.insert(0, str(ROOT))
    import main
    eng = _engine(tmp_path)
    rep = main.boot_check(eng, settle_s=0.1)
    assert rep["ok"], rep["problems"]
    assert rep["started"] == {"cyber": True, "ad": True, "dynamic": True}
    assert rep["pyramid"]["agents"] == 30 and "30/30" in rep["apex"]
    assert all(v["agents"] == 10 for v in rep["verses"].values())
    time.sleep(0.2)
    assert not eng.ad.running                                              # stopped again afterwards
    assert main.parse_args(["--check"]).check
