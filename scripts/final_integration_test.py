"""
Final full-system integration test: the exact lifecycle the React frontend triggers, end to end, through the
real FastAPI app (auth ON, Cyber Verse, organizer, agents, CRAG, Treewinder ledger, business layer).

    .venv/bin/python scripts/final_integration_test.py            # mock LLM (offline, deterministic)
    .venv/bin/python scripts/final_integration_test.py --provider ollama

Steps
  1. Auth          sign up + log in a buyer, take the JWT
  2. Create        POST /v1/requests with the Diwali brief
  3. Engine        201 Created, request id, proposal id, order_total <= 50 x 1500, budget_used_pct <= 100
  4. Swap          replace the first item with a valid product from GET /v1/products -> new proposal version
  5. Approve+audit approve the new proposal; GET /v1/ledger/receipt/{id} (admin) -> chain_valid; status approved

Runs against a throwaway data directory, so it never touches edge_si_data/. Exit code 0 = all passed.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BUYER = {"username": "test_buyer", "password": "BuyerPass123", "company": "Integration Test Co"}
ADMIN_PASSWORD = "IntegrationAdmin123"
BRIEF = {"occasion": "Diwali", "recipients_count": 50, "budget_per_gift": 1500,
         "preferences": ["eco-friendly", "locally made"], "notes": "No plastic"}


class Step:
    def __init__(self):
        self.n = 0

    def __call__(self, title: str):
        self.n += 1
        print(f"\n[{self.n}] {title}")

    @staticmethod
    def ok(msg: str):
        print(f"    PASS  {msg}")


def check(cond: bool, msg: str, detail: object = None):
    if not cond:
        raise AssertionError(f"{msg}" + (f"\n    got: {detail}" if detail is not None else ""))
    Step.ok(msg)


def build_client(provider: str):
    os.environ["EDGE_SI_ADMIN_PASSWORD"] = ADMIN_PASSWORD
    os.environ.setdefault("EDGE_SI_SANDBOX_MODE", "inline")
    from fastapi.testclient import TestClient

    from edge_si import engine as engine_mod
    from edge_si.config import EdgeSIConfig
    from edge_si.engine import EdgeSIEngine

    cfg = EdgeSIConfig()
    cfg.data_dir = Path(tempfile.mkdtemp(prefix="edge_si_itest_"))
    cfg.llm_provider, cfg.auth_enabled = provider, True
    engine_mod._engine = EdgeSIEngine(cfg)
    from edge_si.api.server import app
    return TestClient(app), engine_mod._engine, cfg.data_dir


def run(provider: str) -> None:
    step = Step()
    c, eng, data_dir = build_client(provider)
    print(f"engine up: LLM={eng.llm.provider}, database={eng.memory.backend()}, data={data_dir}")

    # ---------------------------------------------------------------- 1. auth
    step("Auth: sign up and log in the buyer")
    r = c.post("/v1/auth/signup", json=BUYER)
    check(r.status_code in (201, 409), f"signup answered {r.status_code}", r.text)
    r = c.post("/v1/auth/login", json={"username": BUYER["username"], "password": BUYER["password"]})
    check(r.status_code == 200, "login 200", r.text)
    login = r.json()
    check(login["role"] == "buyer" and login["token_type"] == "bearer" and login["access_token"].count(".") == 2,
          "JWT issued for role buyer")
    buyer = {"Authorization": f"Bearer {login['access_token']}"}
    check(c.get("/v1/auth/me", headers=buyer).json()["username"] == BUYER["username"], "/v1/auth/me knows the buyer")

    # ---------------------------------------------------------------- 2. create
    step("Create request: POST /v1/requests")
    t0 = time.perf_counter()
    r = c.post("/v1/requests", json=BRIEF, headers=buyer)
    ms = (time.perf_counter() - t0) * 1000
    check(r.status_code == 201, f"201 Created in {ms:.0f} ms (a new resource, so 201 rather than 200)", r.text)
    req = r.json()
    request_id = req["id"]
    check(request_id.startswith("gr_") and r.headers.get("Location") == f"/v1/requests/{request_id}",
          f"request id {request_id} + Location header")
    check(req["preferences"] == ["eco_friendly", "locally_made"],
          "UI labels 'eco-friendly' / 'locally made' normalised", req["preferences"])

    # ---------------------------------------------------------------- 3. engine
    step("Verify engine: the AI built a valid hamper")
    check(req["status"] == "ready", "status ready (the AI answered without escalating)", req["status"])
    p1 = req["current_proposal"]
    check(p1 is not None and p1["id"].startswith("pr_"), f"proposal id {p1 and p1['id']}")
    cap = BRIEF["recipients_count"] * BRIEF["budget_per_gift"]
    check(p1["order_total"] <= cap, f"order_total ₹{p1['order_total']:,.0f} <= ₹{cap:,.0f}", p1["order_total"])
    check(p1["budget_used_pct"] <= 100, f"budget_used_pct {p1['budget_used_pct']}% <= 100%", p1["budget_used_pct"])
    check(p1["quantity"] == 50 and p1["per_gift"] <= 1500, f"50 hampers at ₹{p1['per_gift']:,.0f} each")
    check(p1["source"] == "ai" and p1["ledger_request_id"], "proposal traced to its AI run in the ledger")
    check(all("local" in i["tags"] for i in p1["items"]), "'locally made' enforced: every item is tagged local",
          [(i["product_id"], i["tags"]) for i in p1["items"]])
    check(not any("plastic" in i["tags"] for i in p1["items"]), "'No plastic' enforced: zero plastic items")
    check(all(k in i for i in p1["items"] for k in ("category", "tags", "image_url")) and p1["plastic_saved_g"] >= 0,
          "items carry category, tags, image_url; plastic_saved_g reported")
    items = ", ".join(f"{i['product_id']} {i['name']} ₹{i['unit_price']:,.0f}" for i in p1["items"])
    print(f"    hamper: {items}")

    # ---------------------------------------------------------------- 4. swap
    step("Swap item: replace the first product with a valid one from the catalogue")
    first = p1["items"][0]
    in_hamper = {i["product_id"] for i in p1["items"]}
    headroom = BRIEF["budget_per_gift"] - p1["per_gift"]
    products = c.get("/v1/products", headers=buyer)
    check(products.status_code == 200, f"GET /v1/products returned {len(products.json())} products")
    candidates = [p for p in products.json()
                  if p["id"] not in in_hamper and "eco" in p["tags"] and "local" in p["tags"]
                  and "plastic" not in p["tags"] and p["stock"] >= BRIEF["recipients_count"]
                  and p["price"] <= first["unit_price"] + headroom]
    check(bool(candidates), f"{len(candidates)} valid replacements for {first['product_id']} "
                            f"(eco, local, plastic-free, in stock for 50, keeps the gift within ₹1,500)")
    pick = max(candidates, key=lambda p: p["value_score"])
    bad = next(p for p in products.json() if "plastic" in p["tags"] and p["id"] not in in_hamper)
    r = c.post(f"/v1/requests/{request_id}/proposals/{p1['id']}/swap",
               json={"remove": first["product_id"], "add": bad["id"]}, headers=buyer)
    check(r.status_code == 409 and r.json()["detail"]["warnings"],
          f"swapping in a plastic item ({bad['id']}) is refused with warnings (409)", r.text)
    print(f"    swapping {first['product_id']} {first['name']} -> {pick['id']} {pick['name']} (₹{pick['price']:,.0f})")
    r = c.post(f"/v1/requests/{request_id}/proposals/{p1['id']}/swap",
               json={"remove": first["product_id"], "add": pick["id"]}, headers=buyer)
    check(r.status_code == 201, "201 Created: a new proposal version", r.text)
    p2 = r.json()
    ids2 = [i["product_id"] for i in p2["items"]]
    check(p2["id"] != p1["id"] and p2["source"] == "client", f"new version {p2['id']} (source client)")
    check(pick["id"] in ids2 and first["product_id"] not in ids2, "the swap is applied", ids2)
    check(p2["per_gift"] <= 1500 and p2["budget_used_pct"] <= 100 and p2["order_total"] <= cap,
          f"still within budget: ₹{p2['per_gift']:,.0f} per gift, {p2['budget_used_pct']}%")
    versions = c.get(f"/v1/requests/{request_id}/proposals", headers=buyer).json()
    check([v["id"] for v in versions] == [p2["id"], p1["id"]], "both versions kept, newest first")
    stale = c.post(f"/v1/requests/{request_id}/approve", json={"proposal_id": p1["id"]}, headers=buyer)
    check(stale.status_code == 409, "approving the OLD version is refused (409)", stale.text)

    # ---------------------------------------------------------------- 5. approve + audit
    step("Approve and audit")
    r = c.post(f"/v1/requests/{request_id}/approve", json={"proposal_id": p2["id"]}, headers=buyer)
    check(r.status_code == 200, "approve 200", r.text)
    receipt = r.json()["receipt"]
    check(r.json()["status"] == "approved" and len(receipt["block_hash"]) == 64,
          f"ledger block #{receipt['block_index']} {receipt['block_hash'][:16]}…")
    r = c.post("/v1/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    admin = {"Authorization": f"Bearer {r.json()['access_token']}"}
    check(c.get(f"/v1/ledger/receipt/{request_id}", headers=buyer).status_code == 403,
          "the raw ledger receipt is admin-only (buyer gets 403)")
    r = c.get(f"/v1/ledger/receipt/{request_id}", headers=admin)
    check(r.status_code == 200, "GET /v1/ledger/receipt/{request_id} (admin) 200", r.text)
    audit = r.json()
    check(audit["chain_valid"] is True, "chain_valid is true (whole hash chain verified)")
    block = audit["blocks"][-1]
    check(block["kind"] == "human_approval" and block["verdict"] == "APPROVED"
          and block["payload"]["proposal_id"] == p2["id"] and block["payload"]["approved_by"] == BUYER["username"],
          "approval block names the approved version and the approver")
    check(block["hash"] == receipt["block_hash"], "the receipt hash matches the ledger")
    final = c.get(f"/v1/requests/{request_id}", headers=buyer).json()
    check(final["status"] == "approved", "request status is approved")
    check([m["role"] for m in final["messages"]] == ["client", "ai", "system", "system"],
          "message history: brief, AI answer, swap, approval")
    check(eng.ledger.verify().valid, "full ledger verifies after the whole run")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--provider", default="mock", choices=["mock", "ollama", "openai", "gemini"])
    args = ap.parse_args()
    t0 = time.perf_counter()
    try:
        run(args.provider)
    except AssertionError as exc:
        print(f"    FAIL  {exc}")
        print(f"\nINTEGRATION TEST FAILED after {time.perf_counter() - t0:.1f}s")
        return 1
    print(f"\nALL STEPS PASSED in {time.perf_counter() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
