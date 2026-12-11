"""Pyramid Verse tests: Fusion 10-agent swarm + Journe 2.0 shared memory, Zenith auto-scaler + CEO approval."""
import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from edge_si.config import EdgeSIConfig
from edge_si.engine import EdgeSIEngine
from edge_si.fusion import journe
from edge_si.human_si.queue import HumanSIError

NEW = ["shipping_agent", "tax_agent", "inventory_agent", "vendor_agent", "greeting_card_agent", "compliance_agent"]


def _engine(tmp_path, **kw):
    cfg = EdgeSIConfig()
    cfg.data_dir, cfg.llm_provider = tmp_path, "mock"
    for k, v in kw.items():
        setattr(cfg, k, v)
    return EdgeSIEngine(cfg)


# ================================================================ Fusion
def test_catalog_has_ten_agents_each_with_its_own_class(tmp_path):
    eng = _engine(tmp_path)
    ids = [p.id for p in eng.catalog.all()]
    assert len(ids) == 10 and set(NEW) <= set(ids)
    classes = {type(eng.runtime.get(a)).__name__ for a in NEW}
    assert classes == {"ShippingAgent", "TaxAgent", "InventoryAgent", "VendorAgent", "GreetingCardAgent", "ComplianceAgent"}


@pytest.mark.parametrize("prompt,agent", [
    ("How much will it cost to ship these hampers pan-India?", "shipping_agent"),
    ("Give me the CGST and SGST breakdown for this hamper", "tax_agent"),
    ("Do we have enough stock for 1200 hampers?", "inventory_agent"),
    ("Which suppliers can make 500 of these and what is the lead time?", "vendor_agent"),
    ("Write a Diwali card message from Acme", "greeting_card_agent"),
    ("Is this hamper compliant with our gift policy?", "compliance_agent"),
    ("Build 300 eco gift hampers under 1500 rupees", "gifting_agent"),
    ("Give me a quotation with GST for 200 kits", "quotation_agent"),
])
def test_router_sends_each_request_to_its_specialist(tmp_path, prompt, agent):
    assert _engine(tmp_path).router.route(prompt).agent_id == agent


def test_agents_share_journe_memory_across_one_conversation(tmp_path):
    eng = _engine(tmp_path)
    s = "acme-diwali"
    gift = eng.organizer.handle("Build 300 eco gift hampers under 1500 rupees", session_id=s)
    hamper = gift.result["data"]["hamper"]
    ship = eng.organizer.handle("How much will it cost to ship these hampers pan-India?", session_id=s)
    assert ship.result["agent_id"] == "shipping_agent" and ship.crag["final_verdict"] == "PASS"
    sh = ship.result["data"]["shipping"]
    assert sh["zone"] == "national" and sh["quantity"] == 300 and sh["bulk_discount_pct"] == 10
    assert sh["shipped_weight_g"] == hamper["total_weight_g"] + 150          # weight from the hamper, via Journe
    tax = eng.organizer.handle("Give me the CGST and SGST breakdown for this hamper", session_id=s)
    t = tax.result["data"]["tax"]
    assert any(l["id"] == "SHIP" and l["taxable"] == sh["per_hamper"] for l in t["lines"])   # Shipping -> Tax
    assert t["per_hamper"]["cgst"] + t["per_hamper"]["sgst"] == pytest.approx(t["per_hamper"]["gst"])
    food = [l for l in t["lines"] if l["id"] == "P010"]
    assert not food or food[0]["rate_pct"] == 5.0
    inv = eng.organizer.handle("Do we have enough stock for these hampers?", session_id=s)
    assert inv.result["data"]["all_in_stock"] is True
    snap = journe.snapshot(eng.memory.state(s))
    assert {k: v["by"] for k, v in snap["facts"].items()}.items() >= {
        "hamper": "gifting_agent", "shipping": "shipping_agent", "tax": "tax_agent", "inventory": "inventory_agent"}.items()
    assert [e["by"] for e in snap["stack"]] == ["gifting_agent", "shipping_agent", "tax_agent", "inventory_agent"]


def test_inventory_shortfall_suggests_in_stock_eco_substitutes(tmp_path):
    eng = _engine(tmp_path)
    eng.products.get("P003").stock = 100
    out = eng.organizer.handle("Check stock for P003 and P004 for 400 hampers")
    inv = out.result["data"]["inventory"]
    assert inv["shortfalls"] == {"P003": 300}
    subs = inv["substitutes"]["P003"]
    assert subs and all(eng.products.get(x["id"]).category == "drinkware" and x["stock"] >= 400 for x in subs)
    assert "N001" not in [x["id"] for x in subs]                                        # never a non-eco swap


def test_agents_ask_for_a_hamper_and_reject_invented_ids(tmp_path):
    eng = _engine(tmp_path)
    a = eng.organizer.handle("How much will it cost to ship these hampers pan-India?")
    assert a.result["data"]["needs"] == "hamper"
    b = eng.organizer.handle("Check stock for P777 for 50 hampers")
    assert b.result["data"]["needs"] == "valid_ids" and "P777" in b.answer


def test_interstate_supply_uses_igst(tmp_path):
    eng = _engine(tmp_path)
    t = eng.organizer.handle("Break down the taxes on P002 and P009 for 100 hampers shipped to another state")
    p = t.result["data"]["tax"]["per_hamper"]
    assert p["igst"] == p["gst"] and p["cgst"] == 0 and p["gst"] == pytest.approx(650 * 0.18 + 300 * 0.05)


def test_greeting_cards_have_merge_field_and_no_greenwashing(tmp_path):
    eng = _engine(tmp_path)
    out = eng.organizer.handle("Write a Diwali card message from Acme Corp")
    cards = out.result["data"]["cards"]
    assert cards["occasion"] == "diwali" and all("{first_name}" in c and "Acme Corp" in c for c in cards["cards"])
    assert out.crag["final_verdict"] == "PASS"


def test_compliance_block_goes_to_the_ceo_queue(tmp_path):
    eng = _engine(tmp_path)
    out = eng.organizer.handle("Is this eco hamper with P002, N003 and P013 compliant with our gift policy? "
                               "We market it as carbon neutral.", user_id="buyer1")
    c = out.result["data"]["compliance"]
    rules = {f["rule"] for f in c["findings"]}
    assert c["verdict"] == "BLOCKED" and {"eco_claim", "greenwashing"} <= rules
    assert out.crag["final_verdict"] == "PASS"                     # the agent did its job; a person decides
    assert out.needs_human and eng.human_si.get(out.human_si["ticket_id"]).reason == "compliance_review"


def test_crag_corrects_a_bad_tool_result(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    from edge_si.fusion import agents as fa
    real, calls = fa.estimate_shipping, []

    def flaky(weight_g, quantity=1, zone="regional"):
        calls.append(weight_g)
        return real(weight_g if len(calls) > 1 else 1, quantity, zone)   # first answer ignores the real weight
    agent = eng.runtime.get("shipping_agent")
    monkeypatch.setattr(type(agent), "tool_spec", lambda self: fa.Tool(
        "estimate_shipping", "x", {"zone": {"type": "string"}, "quantity": {"type": "integer"}},
        fn=lambda zone="regional", quantity=1, weight_g=0: flaky(weight_g, quantity, zone)))
    out = eng.organizer.handle("Ship P002 and P004 for 50 hampers locally")
    crag = [t for t in out.trace if t.get("step") == "crag" and t["stage"] == "tool_output"]
    assert [t["verdict"] for t in crag] == ["FAIL", "PASS"] and out.crag["final_verdict"] == "PASS"


def test_fusion_api(tmp_path, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app
    eng = _engine(tmp_path)
    monkeypatch.setattr(engine_mod, "_engine", eng)
    c = TestClient(app)
    agents = c.get("/v1/fusion/agents").json()
    assert len(agents) == 10 and {a["id"]: a for a in agents}["tax_agent"]["reads"] == ["hamper", "shipping"]
    sid = c.post("/v1/chat", json={"prompt": "Build 300 eco gift hampers under 1500 rupees", "session_id": "s1"}).json()["session_id"]
    assert c.get(f"/v1/fusion/memory/{sid}").json()["facts"]["hamper"]["by"] == "gifting_agent"
    assert c.get("/v1/fusion/memory/nope").status_code == 404


# ================================================================ Zenith
def _heat(eng, n=None):
    """Fill the gate's slow queue (as real waiting requests would)."""
    for i in range(n if n is not None else eng.gate.slow_queue_max):
        eng.gate._queue.append(10_000 + i)


def _cool(eng):
    eng.gate._queue.clear()


def test_zenith_auto_scales_then_asks_the_ceo(tmp_path):
    eng = _engine(tmp_path, zenith_cooldown_s=0)
    z = eng.zenith
    _heat(eng)
    for _ in range(3):
        z.check()
    assert eng.pool.size == 8 and eng.gate.standard_slots == 8
    verdicts = [b.verdict for b in eng.ledger.blocks(kind="zenith", newest_first=False)]
    assert verdicts == ["SCALE_REQUEST", "SCALED_UP"] * 3                 # always logged before acting
    ev = z.check()                                                       # 8 -> needs the CEO
    assert [e["verdict"] for e in ev] == ["SCALE_REQUEST", "AWAITING_CEO"] and ev[0]["needs_human"]
    assert eng.pool.size == 8                                            # nothing provisioned yet
    assert [e["verdict"] for e in z.check()] == ["SCALE_REQUEST"]           # still heated: logged, no new ticket
    tickets = [t for t in eng.human_si.queue() if t["kind"] == "approval"]
    assert len(tickets) == 1 and tickets[0]["priority"] == "high"        # no duplicate tickets while waiting
    res = eng.human_si.resolve(tickets[0]["id"], by="ceo", decision="approve")
    assert res["resolution"]["outcome"]["applied"] and eng.pool.size == 10 and eng.gate.standard_slots == 10
    hb = eng.ledger.blocks(kind="human_si")[0]
    assert hb.verdict == "APPROVED" and hb.payload["action"] == "zenith_scale" and eng.ledger.verify().valid


def test_zenith_replica_needs_approval_and_everything_scales_back_down(tmp_path):
    eng = _engine(tmp_path, zenith_cooldown_s=0, zenith_auto_max=10)
    z = eng.zenith
    _heat(eng)
    for _ in range(5):
        z.check()
    assert eng.pool.size == 10
    ev = z.check()
    assert ev[0]["kind"] == "server_replica" and ev[-1]["verdict"] == "AWAITING_CEO"
    t = [x for x in eng.human_si.queue() if x["kind"] == "approval"][0]
    eng.human_si.resolve(t["id"], by="ceo", decision="approve", note="festival peak")
    assert len(z.replicas) == 1
    _cool(eng)
    downs = [e["verdict"] for _ in range(7) for e in z.check()]
    assert downs == ["REPLICA_DOWN"] + ["SCALED_DOWN"] * 5 and eng.pool.size == 5 and eng.gate.standard_slots == 5
    assert z.check() == []                                               # never below the base size


def test_ceo_can_deny_and_late_approvals_expire(tmp_path):
    eng = _engine(tmp_path, zenith_auto_max=5)
    z = eng.zenith
    _heat(eng)
    z.check()
    t = eng.human_si.pending_approvals("zenith_scale")[0]
    out = eng.human_si.resolve(t.id, by="ceo", decision="deny")
    assert out["resolution"]["decision"] == "denied" and eng.pool.size == 5
    z.check()
    t2 = eng.human_si.pending_approvals("zenith_scale")[0]
    t2.details["requested_at"] = time.time() - 10_000
    out = eng.human_si.resolve(t2.id, by="ceo", decision="approve")
    assert not out["resolution"]["outcome"]["applied"] and eng.pool.size == 5
    assert eng.ledger.blocks(kind="zenith")[0].verdict == "EXPIRED"


def test_approval_tickets_need_a_decision(tmp_path):
    eng = _engine(tmp_path, zenith_auto_max=5)
    _heat(eng)
    eng.zenith.check()
    t = eng.human_si.pending_approvals("zenith_scale")[0]
    with pytest.raises(HumanSIError):
        eng.human_si.resolve(t.id, by="ceo", answer="ok")
    eng.controls.disable_tools("gifting_agent", 60)
    req = eng.organizer.handle("Build 300 eco gift hampers under 1500 rupees").human_si["ticket_id"]
    with pytest.raises(HumanSIError):
        eng.human_si.resolve(req, by="ceo", decision="approve")


def test_shed_requests_also_count_as_heat(tmp_path):
    eng = _engine(tmp_path)
    eng.gate.stats["shed"] += 3
    assert eng.zenith.heat()["heated"]
    assert [e["verdict"] for e in eng.zenith.check()] == ["SCALE_REQUEST", "SCALED_UP"]
    assert not eng.zenith.heat()["heated"]                               # counted once


def test_busy_sub_organizer_retires_after_its_request(tmp_path):
    eng = _engine(tmp_path)
    eng.pool.grow(1)

    async def scenario():
        async with eng.pool.lease() as m1:
            busy = [m1.name]
            for _ in range(5):
                async with eng.pool.lease() as _m:
                    pass
            return busy
    asyncio.run(scenario())
    names = [m.name for m in eng.pool.members]
    assert names[-1] == "sub-organizer-6"
    removed = eng.pool.shrink(1, floor=5)
    assert removed == ["sub-organizer-6"] and eng.pool.size == 5


def test_zenith_api_and_ceo_approval_endpoint(tmp_path, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app
    eng = _engine(tmp_path, zenith_auto_max=5)
    monkeypatch.setattr(engine_mod, "_engine", eng)
    c = TestClient(app)
    st = c.get("/v1/zenith/status").json()
    assert st["pool_size"] == 5 and st["max_pool"] == 10 and not st["heat"]["heated"]
    _heat(eng)
    ev = c.post("/v1/zenith/check").json()["events"]
    tid = ev[-1]["ticket_id"]
    assert c.post("/v1/human_si/resolve", json={"ticket_id": tid, "answer": "x"}).status_code == 400
    r = c.post("/v1/human_si/resolve", json={"ticket_id": tid, "decision": "approve"})
    assert r.status_code == 200 and c.get("/v1/zenith/status").json()["pool_size"] == 10
    assert c.post("/v1/human_si/resolve", json={"ticket_id": tid, "decision": "maybe"}).status_code == 422


def test_boot_report_mentions_swarm_and_zenith(tmp_path):
    rep = _engine(tmp_path).boot_report()
    assert "10-agent" in rep["3 agents + CRAG"] and "Zenith" in rep["6 traffic"] and len(rep) == 8
