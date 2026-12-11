"""Part 8 tests: Human SI (CEO) override queue, DevOps circuit breaker, main.py wiring, end-to-end demo."""
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from edge_si.config import EdgeSIConfig
from edge_si.devops.agent import DevOpsAgent, is_outage
from edge_si.devops.controls import AgentControls
from edge_si.engine import EdgeSIEngine
from edge_si.human_si.queue import HumanSIError
from edge_si.treewinder.bot import Treewinder
from edge_si.treewinder.ledger import Ledger

ROOT = Path(__file__).resolve().parent.parent
HAMPER = "Build 300 eco gift hampers under 1500 rupees"


def _engine(tmp_path, **kw):
    cfg = EdgeSIConfig()
    cfg.data_dir, cfg.llm_provider = tmp_path, "mock"
    for k, v in kw.items():
        setattr(cfg, k, v)
    return EdgeSIEngine(cfg)


def _locked_out_ticket(eng, prompt=HAMPER):
    eng.controls.disable_tools("gifting_agent", 60)
    out = eng.organizer.handle(prompt, user_id="buyer1")
    assert out.needs_human and out.human_si
    return out, eng.human_si.get(out.human_si["ticket_id"])


# ------------------------------------------------------------- queue
def test_lockout_request_lands_in_queue_and_ledger(tmp_path):
    eng = _engine(tmp_path)
    out, t = _locked_out_ticket(eng)
    assert t.reason == "tool_lockout" and t.priority == "high" and t.status == "OPEN"
    assert t.user_id == "buyer1" and t.prompt == HAMPER
    assert t.id in out.answer and any(s["step"] == "human_si" for s in out.trace)
    blk = eng.ledger.blocks(kind="human_si")[0]
    assert blk.verdict == "QUEUED" and blk.payload["ticket"]["id"] == t.id and blk.request_id == out.request_id
    assert eng.human_si.stats()["high_priority_open"] == 1


def test_healthy_answers_do_not_create_tickets(tmp_path):
    eng = _engine(tmp_path)
    out = eng.organizer.handle(HAMPER)
    assert not out.needs_human and out.human_si is None and eng.human_si.stats()["open"] == 0


def test_crag_failure_ticket_has_reasons(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    from edge_si.security import sandbox as sb

    def broken(**kw):
        raise RuntimeError("solver crashed")
    monkeypatch.setitem(sb.SANDBOX_FUNCTIONS, "optimize_hamper", (sb.HamperArgs, broken))
    out = eng.organizer.handle(HAMPER)
    t = eng.human_si.get(out.human_si["ticket_id"])
    assert t.reason == "agent_crag_failed" and t.priority == "normal" and t.reason_detail


# ------------------------------------------------------------ resolve
def test_resolve_with_hand_built_hamper(tmp_path):
    eng = _engine(tmp_path)
    out, t = _locked_out_ticket(eng)
    res = eng.human_si.resolve(t.id, by="ceo", product_ids=["p002", "P004", "P006"], note="solver down")
    # P0 four-eyes: ₹3.36 lakh > ₹50,000, so a second admin must approve before the buyer sees it
    assert res["status"] == "PENDING_APPROVAL" and res["pending"]["proposed_by"] == "ceo"
    res = eng.human_si.confirm(t.id, by="cfo", decision="approve")
    h = res["resolution"]["hamper"]
    assert res["status"] == "RESOLVED" and h["quantity"] == 300 and h["unit_price"] == 650 + 250 + 220
    assert h["order_total"] == h["unit_price"] * 300 and h["all_eco"] and h["esg"]["total"]["carbon_saved_kg"] > 0
    blk = eng.ledger.blocks(kind="human_si")[0]
    assert blk.verdict == "HUMAN_OVERRIDE" and blk.agent_id == "human_si" and blk.payload["by"] == "ceo"
    assert blk.payload["approved_by"] == "cfo"
    assert blk.payload["ticket_id"] == t.id and blk.request_id == out.request_id and eng.ledger.verify().valid
    # the buyer's conversation gets the human answer
    assert "Human SI" in eng.memory.history(out.session_id)[-1].content


def test_resolve_guards(tmp_path):
    eng = _engine(tmp_path)
    _, t = _locked_out_ticket(eng)
    with pytest.raises(HumanSIError) as e:
        eng.human_si.resolve(t.id, by="ceo")                                   # nothing given
    assert e.value.status == 400
    with pytest.raises(HumanSIError) as e:
        eng.human_si.resolve(t.id, by="ceo", product_ids=["P999"])             # invented product
    assert e.value.status == 422
    with pytest.raises(HumanSIError) as e:
        eng.human_si.resolve(t.id, by="ceo", product_ids=["P002", "P003", "P005"])   # ₹1620 > ₹1500
    assert e.value.status == 409 and "budget" in e.value.details["warnings"][0]
    assert eng.human_si.get(t.id).status == "OPEN"                              # nothing changed
    res = eng.human_si.resolve(t.id, by="ceo", product_ids=["P002", "P003", "P005"], acknowledge_warnings=True)
    assert res["status"] == "PENDING_APPROVAL" and res["pending"]["overrode_warnings"]   # P0 four-eyes
    res = eng.human_si.confirm(t.id, by="cfo", decision="approve")
    assert res["resolution"]["overrode_warnings"]
    with pytest.raises(HumanSIError) as e:
        eng.human_si.resolve(t.id, by="ceo2", answer="again")                   # already resolved
    assert e.value.status == 409
    with pytest.raises(HumanSIError) as e:
        eng.human_si.resolve("HSI-00000000", by="ceo", answer="x")
    assert e.value.status == 404


def test_queue_survives_restart(tmp_path):
    eng = _engine(tmp_path)
    _, t1 = _locked_out_ticket(eng, "Build 300 eco gift hampers under 1500 rupees")
    _, t2 = _locked_out_ticket(eng, "Build 500 eco gift hampers under 1200 rupees")
    eng.human_si.resolve(t1.id, by="ceo", answer="Handled by phone.")
    eng.sandbox.close()
    eng2 = _engine(tmp_path)
    assert eng2.human_si.get(t1.id).status == "RESOLVED"
    assert eng2.human_si.get(t1.id).resolution["answer"] == "Handled by phone."
    assert [x["id"] for x in eng2.human_si.queue()] == [t2.id]


# ------------------------------------------------------------- API
@pytest.fixture
def api(tmp_path, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app

    eng = _engine(tmp_path, auth_enabled=True)
    monkeypatch.setattr(engine_mod, "_engine", eng)
    c = TestClient(app)
    for u in ("buyer1", "buyer2"):
        assert c.post("/v1/auth/signup", json={"username": u, "password": "Buyer12345"}).status_code == 201
    tok = lambda u, p: {"Authorization": "Bearer " + c.post("/v1/auth/login", json={"username": u, "password": p}).json()["access_token"]}
    return c, eng, tok("admin", "AdminPass123"), tok("buyer1", "Buyer12345"), tok("buyer2", "Buyer12345")


def test_human_si_api_flow(api):
    c, eng, admin, buyer, other = api
    eng.controls.disable_tools("gifting_agent", 60)
    r = c.post("/v1/chat", json={"prompt": HAMPER}, headers=buyer).json()
    tid = r["human_si"]["ticket_id"]
    assert c.get("/v1/human_si/queue", headers=buyer).status_code == 403
    assert c.post("/v1/human_si/resolve", headers=buyer, json={"ticket_id": tid, "answer": "x"}).status_code == 403
    q = c.get("/v1/human_si/queue", headers=admin).json()
    assert q["stats"]["open"] == 1 and q["tickets"][0]["id"] == tid
    bad = c.post("/v1/human_si/resolve", headers=admin, json={"ticket_id": tid, "product_ids": ["P002", "P003", "P005"]})
    assert bad.status_code == 409 and bad.json()["detail"]["warnings"]
    assert c.post("/v1/human_si/resolve", headers=admin, json={"ticket_id": tid, "answer": "x", "evil": 1}).status_code == 422
    ok = c.post("/v1/human_si/resolve", headers=admin, json={"ticket_id": tid, "product_ids": ["P002", "P004"],
                                                              "answer": "Here you go.", "note": "internal"})
    assert ok.status_code == 200 and ok.json()["status"] == "PENDING_APPROVAL"     # P0 four-eyes (> ₹50,000)
    assert c.post("/v1/auth/users", headers=admin, json={"username": "cfo", "password": "CfoPass12345",
                                                         "role": "admin"}).status_code == 201
    cfo = {"Authorization": "Bearer " + c.post("/v1/auth/login", json={"username": "cfo", "password": "CfoPass12345"}).json()["access_token"]}
    ok = c.post("/v1/human_si/confirm", headers=cfo, json={"ticket_id": tid, "decision": "approve"})
    assert ok.status_code == 200 and ok.json()["resolution"]["by"] == "admin"
    mine = c.get(f"/v1/human_si/tickets/{tid}", headers=buyer).json()
    assert mine["status"] == "RESOLVED" and "Here you go." in mine["resolution"]["answer"]
    assert "note" not in mine["resolution"] and "ai_answer" not in mine
    assert c.get(f"/v1/human_si/tickets/{tid}", headers=other).status_code == 404   # not their ticket
    assert c.get("/v1/human_si/queue", params={"status": "RESOLVED"}, headers=admin).json()["tickets"][0]["id"] == tid
    assert c.get("/v1/ledger", params={"kind": "human_si"}, headers=admin).json()


# ------------------------------------------------------- circuit breaker
def _record(tw, agent, reason, n):
    for _ in range(n):
        trace = [{"step": "crag", "agent_id": agent, "stage": "tool_output", "verdict": "FAIL", "reasons": [reason]}]
        tw.record_request(request_id=f"r{time.time_ns()}", session_id="s", route={}, decision={},
                          agent_trace=trace, global_crag=None, tokens={})


def test_circuit_breaker_only_for_total_tool_outage(tmp_path):
    assert is_outage("tool 'optimize_hamper' exceeded 15.0s and was killed")
    assert not is_outage("total ₹1600 exceeds the requested budget ₹1500")
    tw = Treewinder(Ledger(tmp_path / "l.jsonl", secret=""))
    dev = DevOpsAgent(tw, AgentControls(), min_samples=5)
    _record(tw, "gifting_agent", "solver: tool 'optimize_hamper' failed in sandbox: RuntimeError: boom", 5)
    _record(tw, "esg_agent", "total ₹1600 exceeds the requested budget ₹1500", 5)
    acts = {a["agent_id"]: a["action"] for a in dev.check()}
    assert acts == {"gifting_agent": "tool_lockout", "esg_agent": "prompt_hardening"}
    off = DevOpsAgent(Treewinder(Ledger(tmp_path / "l2.jsonl", secret="")), AgentControls(), min_samples=5,
                      circuit_breaker=False)
    _record(off.treewinder, "gifting_agent", "solver crashed", 5)
    assert [a["action"] for a in off.check()] == ["prompt_hardening"]


# ------------------------------------------------------ wiring + E2E
def test_engine_boot_report_covers_all_8_parts(tmp_path):
    rep = _engine(tmp_path).boot_report()
    assert len(rep) == 8 and rep["8 human SI"].endswith("open tickets") and "valid" in rep["4 treewinder"]


def test_main_cli_overrides(monkeypatch):
    sys.path.insert(0, str(ROOT))
    import main
    monkeypatch.delenv("EDGE_SI_LLM_PROVIDER", raising=False)
    args = main.parse_args(["--provider", "ollama", "--model", "qwen2.5", "--no-devops", "--port", "9000"])
    main.apply_overrides(args)
    import os
    assert os.environ["EDGE_SI_LLM_PROVIDER"] == "ollama" and os.environ["EDGE_SI_OLLAMA_MODEL"] == "qwen2.5"
    assert os.environ["EDGE_SI_DEVOPS_ENABLED"] == "false" and args.port == 9000
    for k in ("EDGE_SI_LLM_PROVIDER", "EDGE_SI_OLLAMA_MODEL", "EDGE_SI_DEVOPS_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    assert "from main import main" in (ROOT / "run_server.py").read_text()


def test_e2e_demo_script_passes():
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "e2e_demo.py"), "--quiet"],
                       capture_output=True, text=True, timeout=300, cwd=ROOT)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
