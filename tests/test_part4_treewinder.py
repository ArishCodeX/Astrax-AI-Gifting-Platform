"""Part 4 tests: hash-chained ledger, tamper detection, Treewinder health, global CRAG, receipts, API."""
import json

import pytest
from fastapi.testclient import TestClient

from edge_si.agents.base import LLMAgent
from edge_si.config import EdgeSIConfig
from edge_si.core.embedder import HashingEmbedder
from edge_si.crag.global_crag import UNGROUNDED_WARNING, GlobalCRAG, numbers_in
from edge_si.engine import EdgeSIEngine
from edge_si.llm.base import LLMClient, LLMResponse
from edge_si.treewinder.bot import Treewinder, reason_key
from edge_si.treewinder.ledger import GENESIS_HASH, Ledger


# ------------------------------------------------------------------ ledger
def _fill(ledger, n=5):
    for i in range(n):
        ledger.append("crag", f"r{i}", "s", {"i": i, "reasons": ["ok"]}, agent_id="gifting_agent", verdict="PASS")


def test_chain_links_and_survives_restart(tmp_path):
    p = tmp_path / "ledger.jsonl"
    led = Ledger(p, secret="")
    _fill(led)
    blocks = led.all()
    assert blocks[0].prev_hash == GENESIS_HASH
    assert all(b.prev_hash == a.hash for a, b in zip(blocks, blocks[1:]))
    assert led.verify().valid
    again = Ledger(p, secret="")
    assert len(again) == 5 and again.head_hash == led.head_hash and again.verify().valid
    again.append("route", "r9", "s", {"x": 1})
    assert again.verify().valid and again.all()[-1].prev_hash == led.head_hash


@pytest.mark.parametrize("attack", ["edit", "delete", "reorder"])
def test_tampering_on_disk_is_detected(tmp_path, attack):
    p = tmp_path / "ledger.jsonl"
    led = Ledger(p, secret="")
    _fill(led)
    lines = p.read_text().splitlines()
    if attack == "edit":
        row = json.loads(lines[2]); row["verdict"] = "FAIL"; lines[2] = json.dumps(row)
    elif attack == "delete":
        del lines[2]
    else:
        lines[1], lines[2] = lines[2], lines[1]
    p.write_text("\n".join(lines) + "\n")
    v = led.verify()
    assert not v.valid and v.first_bad_index in (1, 2) and v.problem


def test_hmac_signed_ledger_cannot_be_reforged_without_key(tmp_path):
    p = tmp_path / "ledger.jsonl"
    led = Ledger(p, secret="founder-secret")
    _fill(led, 3)
    assert led.verify().valid and led.verify().signed
    # attacker edits a block AND recomputes plain SHA-256 hashes for the whole chain
    import hashlib
    from edge_si.treewinder.ledger import Block, canonical
    rows = [json.loads(l) for l in p.read_text().splitlines()]
    rows[1]["payload"]["i"] = 999
    prev = GENESIS_HASH
    for r in rows:
        r["prev_hash"] = prev
        b = Block(**r)
        r["hash"] = prev = hashlib.sha256(canonical(b.body())).hexdigest()
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert not led.verify().valid
    assert not Ledger(p, secret="wrong-key").verify().valid


# --------------------------------------------------------------- treewinder
def test_treewinder_health_and_degraded_status(tmp_path):
    tw = Treewinder(Ledger(tmp_path / "l.jsonl", secret=""), window=10, min_samples=4)
    for i in range(6):
        verdict = "PASS" if i < 2 else "FAIL"
        trace = [{"step": "crag", "agent_id": "esg_agent", "stage": "tool_output", "attempt": 1,
                  "verdict": verdict, "reasons": [] if verdict == "PASS" else ["total ₹1600 exceeds the requested budget ₹1500"]}]
        tw.record_request(request_id=f"r{i}", session_id="s", route={"agent_id": "esg_agent"},
                          decision={"agent_id": "esg_agent"}, agent_trace=trace, global_crag=None, tokens={})
    h = tw.agent_health("esg_agent")
    assert h["runs"] == 6 and h["pass_rate"] == round(2 / 6, 3) and h["status"] == "degraded"
    assert h["top_failure_reasons"][0]["count"] == 4
    # health is rebuilt from the ledger after a restart
    tw2 = Treewinder(Ledger(tmp_path / "l.jsonl", secret=""), window=10, min_samples=4)
    assert tw2.agent_health("esg_agent")["pass_rate"] == h["pass_rate"]
    assert tw2.report()["ledger"]["valid"]


def test_reason_key_groups_similar_reasons():
    assert reason_key("total ₹1600 exceeds the requested budget ₹1500") == \
           reason_key("total ₹2100 exceeds the requested budget ₹2000")


# -------------------------------------------------------------- global crag
def _gc():
    return GlobalCRAG(HashingEmbedder(256), reference_text=lambda: "Steel bottle 650 Tote 250")


def test_numbers_in_ignores_subscripts_and_ids():
    assert numbers_in("CO₂ saved 2,265.0 kg for P002") == [2265.0]


def test_global_crag_passes_grounded_answer():
    v = _gc().evaluate(prompt="quote for 200 kits", answer="200 kits: bottle ₹650 + tote ₹250 = ₹900 each",
                       agent_id="quotation_agent", agent_trace=[], agent_data={"total": 900})
    assert v.grade.passed, v.grade.reasons


def test_global_crag_reruns_agent_then_warns_if_still_ungrounded():
    calls = []

    def rerun(extra):
        calls.append(extra)
        return "Total is ₹77,777 for the order", [], {}

    v = _gc().evaluate(prompt="quote for 200 kits", answer="Total is ₹123,456", agent_id="quotation_agent",
                       agent_trace=[], agent_data={}, rerun=rerun)
    assert calls and "Only state numbers" in calls[0]
    assert v.reran_agent and v.grade.verdict == "FAIL" and UNGROUNDED_WARNING in v.answer
    assert 77777.0 in v.ungrounded


def test_global_crag_rerun_fixes_answer():
    v = _gc().evaluate(prompt="quote for 200 kits", answer="Total is ₹123,456", agent_id="quotation_agent",
                       agent_trace=[], agent_data={},
                       rerun=lambda extra: ("Price per kit will be confirmed by our team.", [], {}))
    assert v.grade.passed and "fixed after re-run" in v.grade.reasons[0]


def test_global_crag_redacts_pii_for_non_pii_agents():
    ans = "Contact riya.sharma@acme.com or +91 98765 43210"
    v = _gc().evaluate(prompt="who to contact", answer=ans, agent_id="quotation_agent", agent_trace=[], agent_data={})
    assert "redacted" in v.answer and "@" not in v.answer
    ok = _gc().evaluate(prompt="list emails", answer="riya@acme.com", agent_id="csv_agent", agent_trace=[],
                        agent_data={}, sensitivity="pii")
    assert ok.grade.checks.get("no_pii_leak") is None


def test_global_crag_flags_failed_agent_crag_for_humans():
    trace = [{"step": "crag", "stage": "tool_output", "verdict": "FAIL", "reasons": ["solver: infeasible"]}]
    v = _gc().evaluate(prompt="hamper under 100", answer="I couldn't build a hamper", agent_id="gifting_agent",
                       agent_trace=trace, agent_data={})
    assert v.grade.verdict == "FAIL" and "flagged for human review" in v.actions


# ------------------------------------------------------------- end to end
class HallucinatingLLM(LLMClient):
    """Quotation agent invents a price on the first try, behaves after the grounding instruction."""
    provider = "scripted"

    def __init__(self):
        super().__init__("scripted")
        self.agent_calls = 0

    def chat(self, messages, *, json_mode=False, temperature=None, max_tokens=None):
        if json_mode:
            return LLMResponse(json.dumps({"tool": "none", "args": {}}), "scripted", "s", 5, 5)
        self.agent_calls += 1
        if "Only state numbers" in messages[-1].content:
            return LLMResponse("Quotation for 200 hampers: unit price will be confirmed by our team.", "scripted", "s", 30, 12)
        return LLMResponse("Quotation for 200 hampers: ₹1,843 each, ₹368,600 total incl. GST.", "scripted", "s", 30, 12)


def _engine(tmp_path, llm=None):
    cfg = EdgeSIConfig()
    cfg.data_dir, cfg.llm_provider = tmp_path, "mock"
    return EdgeSIEngine(cfg, llm=llm)


def test_end_to_end_global_crag_and_receipt(tmp_path):
    llm = HallucinatingLLM()
    eng = _engine(tmp_path, llm)
    out = eng.organizer.handle("Send me a quotation for 200 hampers with GST", session_id="q")
    assert out.result["agent_id"] == "quotation_agent"
    assert out.global_crag["verdict"] == "PASS" and "fixed after re-run" in out.global_crag["reasons"][0]
    assert "1,843" not in out.answer and llm.agent_calls == 2
    kinds = [b["kind"] for b in out.ledger["blocks"]]
    assert kinds == ["route", "organizer", "global_crag"] and out.ledger["chain_head"] == eng.ledger.head_hash


def test_end_to_end_gifting_receipt_contains_every_crag(tmp_path):
    eng = _engine(tmp_path)
    out = eng.organizer.handle("I need 500 eco-friendly welcome kits for $50 each", session_id="g")
    kinds = [b["kind"] for b in out.ledger["blocks"]]
    assert kinds.count("crag") == len([t for t in out.trace if t["step"] == "crag"]) >= 2
    assert kinds[-1] == "global_crag" and out.global_crag["verdict"] == "PASS" and not out.needs_human
    assert eng.treewinder.agent_health("gifting_agent")["runs"] == 1


def test_ledger_api(tmp_path, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app

    eng = _engine(tmp_path)
    monkeypatch.setattr(engine_mod, "_engine", eng)
    c = TestClient(app)
    r = c.post("/v1/chat", json={"prompt": "Build 300 Diwali hampers under 1500 rupees", "session_id": "api"}).json()
    rid = r["ledger"]["request_id"]
    receipt = c.get(f"/v1/ledger/receipt/{rid}").json()
    assert receipt["chain_valid"] and [b["kind"] for b in receipt["blocks"]][0] == "route"
    assert c.get("/v1/ledger/verify").json()["valid"]
    assert c.get("/v1/ledger", params={"kind": "crag", "agent_id": "gifting_agent"}).json()
    rep = c.get("/v1/treewinder/report").json()
    assert rep["agents"]["gifting_agent"]["runs"] == 1 and rep["ledger"]["valid"]
    assert c.get("/v1/ledger/receipt/nope").status_code == 404
    # tamper with the file -> the API reports it
    p = tmp_path / "treewinder_ledger.jsonl"
    lines = p.read_text().splitlines()
    row = json.loads(lines[0]); row["payload"]["source"] = "forged"; lines[0] = json.dumps(row)
    p.write_text("\n".join(lines) + "\n")
    v = c.get("/v1/ledger/verify").json()
    assert not v["valid"] and v["first_bad_index"] == 0


def test_follow_up_reuses_session_budget_and_failed_crag_needs_human(tmp_path):
    eng = _engine(tmp_path)
    eng.organizer.handle("Build 300 Diwali gift hampers under 1500 rupees", session_id="f")
    out = eng.organizer.handle("swap the bottle for steel", session_id="f")
    assert out.result["agent_id"] == "gifting_agent" and out.result["data"]["hamper"]["budget"] == 1500
    bad = eng.organizer.handle("hamper under 100 rupees", session_id="h")
    assert bad.global_crag["verdict"] == "FAIL" and bad.needs_human
    assert eng.treewinder.report()["global_crag"]["pass_rate"] < 1
