"""Phase 3: tag filtering ("locally made", "handmade", "no plastic") enforced by the OR-Tools solver,
the Gifting Agent's CRAG grader and the business layer, plus the richer hamper JSON."""
import pytest
from fastapi.testclient import TestClient

from edge_si.config import EdgeSIConfig
from edge_si.data.products import DEFAULT_PRODUCTS
from edge_si.engine import EdgeSIEngine
from edge_si.tools.hamper_optimizer import optimize_hamper
from edge_si.tools.parsing import parse_tag_constraints

CATALOGUE = [p.to_dict() for p in DEFAULT_PRODUCTS]
PLASTIC = {p.id for p in DEFAULT_PRODUCTS if "plastic" in p.tags}
LOCAL = {p.id for p in DEFAULT_PRODUCTS if "local" in p.tags}


@pytest.fixture
def api(tmp_path, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app

    cfg = EdgeSIConfig()
    cfg.data_dir, cfg.llm_provider = tmp_path, "mock"
    eng = EdgeSIEngine(cfg)
    monkeypatch.setattr(engine_mod, "_engine", eng)
    return TestClient(app), eng


def _ids(items, key="product_id"):
    return {i[key] for i in items}


# ------------------------------------------------------------------ parsing
@pytest.mark.parametrize("text, require, exclude", [
    ("Preferences: eco-friendly, locally made. Notes: No plastic", ["local"], ["plastic"]),
    ("handcrafted gifts, plastic-free please", ["handmade"], ["plastic"]),
    ("Made in India, without plastic, hand-made", ["local", "handmade"], ["plastic"]),
    ("200 hampers under ₹1500 each", [], []),
    ("our local office in Pune", [], []),               # "local" alone is not "locally made"
])
def test_parse_tag_constraints(text, require, exclude):
    assert parse_tag_constraints(text) == (require, exclude)


def test_catalogue_has_enough_tagged_products():
    assert {"P013", "P018", "N001", "N004"} <= PLASTIC
    assert len(LOCAL - PLASTIC) >= 6


# ------------------------------------------------------------------ solver
def test_solver_exclude_tags_plastic_gives_zero_plastic_items():
    control = optimize_hamper(CATALOGUE, max_budget=5000, quantity=10)
    assert _ids(control["selected"], "id") & PLASTIC, "control: the unconstrained optimum uses plastic items"
    r = optimize_hamper(CATALOGUE, max_budget=5000, quantity=10, exclude_tags=["plastic"])
    assert r["status"] == "optimal" and not _ids(r["selected"], "id") & PLASTIC
    assert r["exclude_tags"] == ["plastic"] and r["require_tags"] == []


def test_solver_require_tags_and_infeasible_message():
    r = optimize_hamper(CATALOGUE, max_budget=3000, require_tags=["LOCAL", "handmade"])
    assert r["selected"] and all({"local", "handmade"} <= set(i["tags"]) for i in r["selected"])
    bad = optimize_hamper(CATALOGUE, max_budget=200, require_tags=["local", "handmade"])
    assert bad["status"] == "infeasible" and "match the tags" in bad["message"]
    assert optimize_hamper(CATALOGUE, max_budget=999, require_tags=["unicorn"])["status"] == "infeasible"


def test_hamper_json_is_complete_for_the_ui():
    r = optimize_hamper(CATALOGUE, max_budget=1500, exclude_tags=["plastic"])
    assert r["total_plastic_saved_g"] == pytest.approx(sum(i["plastic_saved_g"] for i in r["selected"]))
    assert all({"category", "tags", "image_url"} <= set(i) for i in r["selected"])


def test_sandbox_accepts_tag_args_and_new_product_fields(api):
    _, eng = api
    r = eng.sandbox.run("optimize_hamper", {"products": CATALOGUE, "max_budget": 4000,
                                            "exclude_tags": ["plastic"], "require_tags": ["eco"]})
    assert r["selected"] and not _ids(r["selected"], "id") & PLASTIC


def test_tool_endpoint_exclude_tags(api):
    c, _ = api
    base = {"max_budget": 5000, "quantity": 10, "eco_only": False}
    assert _ids(c.post("/v1/tools/optimize-hamper", json=base).json()["selected"], "id") & PLASTIC
    r = c.post("/v1/tools/optimize-hamper", json={**base, "exclude_tags": ["plastic"]}).json()
    assert r["selected"] and not _ids(r["selected"], "id") & PLASTIC


def test_product_model_has_storefront_fields():
    d = DEFAULT_PRODUCTS[0].to_dict()
    assert {"image_url", "description", "maker"} <= set(d)


# ------------------------------------------------------------------ AI pipeline via the business layer
BRIEF = {"occasion": "Diwali", "recipients_count": 50, "budget_per_gift": 3000, "preferences": ["eco_friendly"]}


def test_request_with_no_plastic_gets_zero_plastic_items_from_the_ai(api):
    c, _ = api
    rich = {**BRIEF, "budget_per_gift": 5000}          # big enough that the optimum reaches for plastic items
    control = c.post("/v1/requests", json=rich).json()["current_proposal"]
    assert _ids(control["items"]) & PLASTIC, "control: without the rule the AI picks plastic items"
    d = c.post("/v1/requests", json={**rich, "occasion": "Year-end", "preferences": ["eco_friendly", "plastic_free"],
                                     "notes": "No plastic"}).json()
    p = d["current_proposal"]
    assert d["status"] == "ready" and p["items"]
    assert not _ids(p["items"]) & PLASTIC
    assert not any("plastic" in i["tags"] for i in p["items"])
    assert "no plastic" in d["messages"][1]["content"]           # the AI says which rules it applied


def test_request_locally_made_gets_only_local_items(api):
    c, _ = api
    d = c.post("/v1/requests", json={**BRIEF, "budget_per_gift": 1500,
                                     "preferences": ["eco-friendly", "locally made"]}).json()
    items = d["current_proposal"]["items"]
    assert items and all("local" in i["tags"] for i in items)


def test_request_handmade_gets_only_handmade_items(api):
    c, _ = api
    d = c.post("/v1/requests", json={**BRIEF, "budget_per_gift": 2000, "preferences": ["handmade"]}).json()
    items = d["current_proposal"]["items"]
    assert items and all("handmade" in i["tags"] for i in items)


def test_impossible_tag_rules_escalate_to_the_team(api):
    c, eng = api
    d = c.post("/v1/requests", json={**BRIEF, "budget_per_gift": 150,
                                     "preferences": ["locally_made", "handmade"]}).json()
    assert d["status"] == "with_team" and d["current_proposal"] is None
    assert eng.human_si.get(d["human_si_ticket_id"]).status == "OPEN"


def test_follow_up_keeps_the_tag_rules(api):
    c, _ = api
    d = c.post("/v1/requests", json={**BRIEF, "budget_per_gift": 2000,
                                     "preferences": ["locally_made", "plastic_free"]}).json()
    r = c.post(f"/v1/requests/{d['id']}/messages", json={"text": "Can you keep it under ₹1200 per gift?"}).json()
    p = r["current_proposal"]
    assert p["id"] != d["current_proposal"]["id"] and p["per_gift"] <= 1200
    assert all("local" in i["tags"] and "plastic" not in i["tags"] for i in p["items"])


def test_swap_cannot_break_the_tag_rules(api):
    c, eng = api
    d = c.post("/v1/requests", json={**BRIEF, "preferences": ["eco_friendly", "plastic_free"]}).json()
    p = d["current_proposal"]
    first = p["items"][0]["product_id"]
    r = c.post(f"/v1/requests/{d['id']}/proposals/{p['id']}/swap", json={"remove": first, "add": "P018"})
    assert r.status_code == 409 and any("P018" in w for w in r.json()["detail"]["warnings"])
    assert eng.business.counts()["proposals"] == 1
