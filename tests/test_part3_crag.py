"""Part 3 tests: OR-Tools hamper tool, ESG tool, per-agent CRAG loops, trace for Treewinder."""
import json

from fastapi.testclient import TestClient

from edge_si.agents.catalog import AgentCatalog
from edge_si.agents.esg import ESGAgent
from edge_si.agents.gifting import GiftingAgent
from edge_si.config import EdgeSIConfig
from edge_si.core.embedder import HashingEmbedder
from edge_si.data.products import DEFAULT_PRODUCTS, ProductStore
from edge_si.engine import EdgeSIEngine
from edge_si.llm.base import LLMClient, LLMResponse
from edge_si.llm.providers import MockLLM
from edge_si.llm.token_minimizer import TokenMinimizer
from edge_si.tools.esg_calculator import calculate_esg
from edge_si.tools.hamper_optimizer import optimize_hamper
from edge_si.tools.parsing import parse_budget_inr, parse_quantity

PRODUCTS = [p.to_dict() for p in DEFAULT_PRODUCTS]


# ------------------------------------------------------------------ tools
def test_knapsack_respects_budget_and_is_optimal():
    small = [
        {"id": "a", "price": 60, "value_score": 10, "carbon_saved_g": 0, "category": "x"},
        {"id": "b", "price": 50, "value_score": 6, "carbon_saved_g": 0, "category": "y"},
        {"id": "c", "price": 50, "value_score": 6, "carbon_saved_g": 0, "category": "z"},
    ]
    r = optimize_hamper(small, max_budget=100, min_items=1, max_items=3, w_carbon=0)
    # greedy-by-value would pick 'a' (10); the optimum is b + c (12)
    assert r["status"] == "optimal" and {i["id"] for i in r["selected"]} == {"b", "c"}
    assert r["total_price"] <= 100


def test_knapsack_infeasible_explains_min_budget():
    r = optimize_hamper(PRODUCTS, max_budget=100)
    assert r["status"] == "infeasible" and r["min_feasible_budget"] > 100


def test_knapsack_stock_and_category_limits():
    r = optimize_hamper(PRODUCTS, max_budget=10_000, quantity=5000, max_items=6)
    assert r["status"] == "optimal" and r["selected"] == []  or r["status"] == "infeasible"
    r = optimize_hamper(PRODUCTS, max_budget=10_000, max_items=6, max_per_category=1)
    cats = [i["category"] for i in r["selected"]]
    assert len(cats) == len(set(cats))


def test_esg_calculator_totals():
    items = [p for p in PRODUCTS if p["id"] in ("P002", "P004")]
    r = calculate_esg(items, quantity=100)
    assert r["per_hamper"] == {"carbon_saved_g": 6300.0, "plastic_saved_g": 1700.0}
    assert r["total"] == {"carbon_saved_kg": 630.0, "plastic_saved_kg": 170.0}
    assert r["formula_version"].startswith("esg-")


def test_parsing():
    assert parse_budget_inr("500 kits for $50 each") == 4200.0
    assert parse_budget_inr("hampers under 1500 rupees") == 1500.0
    assert parse_budget_inr("₹2,000 per kit") == 2000.0
    assert parse_quantity("I need 500 eco-friendly welcome kits") == 500


# ------------------------------------------------------------------- CRAG
class BadArgsLLM(LLMClient):
    """Simulates an LLM that hallucinates tool args: wrong budget + forces a non-eco premium item."""
    provider = "scripted"

    def __init__(self, first_args, fix_args=None):
        super().__init__("scripted")
        self.first_args, self.fix_args, self.tool_calls = first_args, fix_args or {}, 0

    def chat(self, messages, *, json_mode=False, temperature=None, max_tokens=None):
        if json_mode and "Reply with a tool call" in messages[0].content:
            self.tool_calls += 1
            args = self.first_args if self.tool_calls == 1 else self.fix_args
            return LLMResponse(json.dumps({"tool": "optimize_hamper", "args": args}), "scripted", "s", 40, 15)
        return LLMResponse("ok", "scripted", "s", 10, 2)


def _gifting(llm):
    store = ProductStore(embedder=HashingEmbedder(256))
    prof = AgentCatalog().get("gifting_agent")
    return GiftingAgent(prof, llm, TokenMinimizer(HashingEmbedder(256)), store=store)


def test_gifting_crag_catches_non_eco_and_over_budget_then_corrects():
    llm = BadArgsLLM({"max_budget": 5000, "eco_only": False, "must_include": ["N003"]},
                     fix_args={"max_budget": 5000})  # the LLM's "fix" is still wrong on budget
    res = _gifting(llm).run("Build 200 hampers under 1500 rupees")
    crag = [t for t in res.trace if t["stage"] == "tool_output"]
    assert crag[0]["verdict"] == "FAIL"
    joined = " ".join(crag[0]["reasons"])
    assert "eco" in joined and "exceeds the requested budget" in joined
    assert "corrective action" in crag[0]["action"] and "N003" in crag[0]["action"]
    assert crag[-1]["verdict"] == "PASS" and llm.tool_calls == 2  # LLM was re-prompted once
    hamper = res.data["hamper"]
    assert hamper["total_price"] <= 1500 and all("eco" in i["tags"] for i in hamper["selected"])
    assert res.data["crag_passed"] and res.data["crag_corrections"] == 1


def test_gifting_crag_relaxes_infeasible_constraints():
    res = _gifting(BadArgsLLM({"max_budget": 450, "min_items": 4})).run("4 item hamper under 450 rupees")
    verdicts = [t["verdict"] for t in res.trace if t["stage"] == "tool_output"]
    assert verdicts[0] == "FAIL" and verdicts[-1] == "PASS"
    assert res.data["hamper"]["total_price"] <= 450


def test_gifting_gives_up_cleanly():
    res = _gifting(BadArgsLLM({"max_budget": 100})).run("hamper under 100 rupees")
    assert res.data["crag_passed"] is False and len([t for t in res.trace if t["stage"] == "tool_output"]) == 3
    assert "couldn't build" in res.output


def test_gifting_asks_for_budget():
    res = _gifting(MockLLM()).run("make me a nice hamper")
    assert res.data.get("needs") == "budget"


def test_esg_agent_uses_session_hamper_and_flags_hallucinated_ids():
    store = ProductStore()
    agent = ESGAgent(AgentCatalog().get("esg_agent"), MockLLM(), TokenMinimizer(HashingEmbedder(128)), store=store)
    state = {"last_hamper": {"selected": [{"id": "P002"}, {"id": "P004"}], "quantity": 10}}
    r = agent.run("How much carbon will this save?", [], state)
    assert r.data["crag_passed"] and r.data["esg"]["total"]["carbon_saved_kg"] == 63.0
    r2 = agent.run("ESG report for P002 and P999", [], {})
    retrieval = r2.trace[0]
    assert retrieval["verdict"] == "FAIL" and "P999" in retrieval["reasons"][0]
    assert r2.data["esg"]["items"] == [{"id": "P002", "name": store.get("P002").name,
                                        "carbon_saved_g": 4200.0, "plastic_saved_g": 1100.0}]


def test_esg_agent_rejects_items_without_esg_data():
    agent = ESGAgent(AgentCatalog().get("esg_agent"), MockLLM(), TokenMinimizer(HashingEmbedder(128)), store=ProductStore())
    r = agent.run("ESG for N001 and N003", [], {})
    assert r.data["crag_passed"] is False and "none of the items has ESG data" in r.output


# --------------------------------------------------------- end to end + trace
def _engine(tmp_path):
    cfg = EdgeSIConfig()
    cfg.data_dir, cfg.llm_provider = tmp_path, "mock"
    return EdgeSIEngine(cfg)


def test_end_to_end_trace_ready_for_treewinder(tmp_path):
    eng = _engine(tmp_path)
    a = eng.organizer.handle("I need 500 eco-friendly welcome kits for $50 each", session_id="t")
    b = eng.organizer.handle("How much CO2 and plastic will that save?", session_id="t")
    for out, agent in ((a, "gifting_agent"), (b, "esg_agent")):
        crag = [t for t in out.trace if t["step"] == "crag"]
        assert crag and all(t["agent_id"] == agent and t["verdict"] in ("PASS", "FAIL") and t["reasons"] for t in crag)
        assert out.crag["final_verdict"] == "PASS"
    assert b.result["data"]["esg"]["quantity"] == 500


def test_tool_api(tmp_path, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app

    monkeypatch.setattr(engine_mod, "_engine", _engine(tmp_path))
    c = TestClient(app)
    assert len(c.get("/v1/products").json()) == len(DEFAULT_PRODUCTS)
    h = c.post("/v1/tools/optimize-hamper", json={"max_budget": 2000, "quantity": 100}).json()
    assert h["status"] == "optimal" and h["total_price"] <= 2000
    e = c.post("/v1/tools/esg", json={"product_ids": [i["id"] for i in h["selected"]], "quantity": 100}).json()
    assert e["total"]["carbon_saved_kg"] > 0
    assert c.post("/v1/tools/esg", json={"product_ids": ["P999"]}).status_code == 400
