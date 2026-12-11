"""
Edge SI - final end-to-end demo (all 8 parts in one story).

    python scripts/e2e_demo.py            # ~5 s, no Ollama needed, writes to a temp folder
    python scripts/e2e_demo.py --keep     # keep the data folder (ledger) to inspect afterwards

The story, through the real HTTP API with real JWT logins (in-process, so the demo
can break the OR-Tools tool on purpose and nothing on your machine is touched):

  1. the admin (CEO) and a buyer log in
  2. a bad release breaks the OR-Tools hamper solver
  3. the buyer asks for a hamper 5 times; every run fails the Gifting agent's CRAG checks
  4. the DevOpsAgent sees a 0% pass rate where every failure is a tool crash, and locks the
     Gifting agent's tools out (circuit breaker -> level 3), logged as a "devops" ledger block
  5. the buyer asks again; the locked-out agent answers safely with needs_human=true and the
     request lands in the Human SI queue
  6. the CEO opens GET /v1/human_si/queue, builds the hamper by hand with POST /v1/human_si/resolve;
     it is over ₹50,000, so it waits (four-eyes) until a second admin approves it with
     POST /v1/human_si/confirm, and the override is written to the ledger as a "human_si" block
  7. the buyer sees the CEO's hamper; the fix is deployed, DevOps resets the agent, and the next
     request is answered by the agent again; the whole ledger still verifies

Exit code 0 only if every step behaved as described (so CI can run it).
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADMIN_PW = "CeoDemoPass123"


def configure(data_dir: Path) -> None:
    """Must run before edge_si is imported: settings are read from the environment once."""
    os.environ.update({
        "EDGE_SI_DATA_DIR": str(data_dir),
        "EDGE_SI_LLM_PROVIDER": "mock",          # deterministic offline model
        "EDGE_SI_AUTH_ENABLED": "true",
        "EDGE_SI_ADMIN_PASSWORD": ADMIN_PW,
        "EDGE_SI_SANDBOX_MODE": "inline",        # so the demo can swap in a broken solver
        "EDGE_SI_DEVOPS_ENABLED": "false",       # we trigger DevOps checks explicitly, step by step
        "EDGE_SI_DEVOPS_MIN_SAMPLES": "5",
        "EDGE_SI_RATE_LIMIT_PER_MINUTE": "1000",
    })
    os.environ.pop("EDGE_SI_JWT_SECRET", None)
    os.environ.pop("EDGE_SI_LEDGER_KEY", None)
    sys.path.insert(0, str(ROOT))


class Demo:
    def __init__(self, quiet: bool = False):
        self.quiet = quiet
        self.step_no = 0

    def step(self, title: str) -> None:
        self.step_no += 1
        if not self.quiet:
            print(f"\n=== {self.step_no}. {title}")

    def say(self, msg: str) -> None:
        if not self.quiet:
            print(f"    {msg}")

    @staticmethod
    def check(cond: bool, msg: str) -> None:
        if not cond:
            raise AssertionError(f"E2E check failed: {msg}")


def run(quiet: bool = False) -> dict:
    from fastapi.testclient import TestClient

    from edge_si.api.server import app
    from edge_si.engine import get_engine
    from edge_si.security import sandbox as sb

    d = Demo(quiet)
    with TestClient(app) as c:   # runs the real lifespan (boot report, sandbox, devops wiring)
        eng = get_engine()

        d.step("CEO (admin) and buyer log in")
        admin = {"Authorization": "Bearer " + c.post("/v1/auth/login", json={"username": "admin", "password": ADMIN_PW}).json()["access_token"]}
        r = c.post("/v1/auth/signup", json={"username": "priya_buyer", "password": "BuyerPass123", "company": "Acme Corp"})
        d.check(r.status_code == 201, f"signup {r.status_code} {r.text}")
        buyer = {"Authorization": "Bearer " + c.post("/v1/auth/login", json={"username": "priya_buyer", "password": "BuyerPass123"}).json()["access_token"]}
        d.check(c.get("/v1/human_si/queue", headers=buyer).status_code == 403, "buyers must not see the CEO queue")
        r = c.post("/v1/auth/users", headers=admin, json={"username": "cfo", "password": "CfoPass12345", "role": "admin"})
        d.check(r.status_code == 201, f"second admin {r.status_code} {r.text}")
        cfo = {"Authorization": "Bearer " + c.post("/v1/auth/login", json={"username": "cfo", "password": "CfoPass12345"}).json()["access_token"]}
        d.say("admin + buyer have JWTs; a buyer is refused the CEO queue (403); a second admin (CFO) exists")

        d.step("A bad release breaks the OR-Tools hamper solver")
        healthy_solver = sb.SANDBOX_FUNCTIONS["optimize_hamper"]

        def broken_solver(**_kw):
            raise RuntimeError("solver crashed (bad release 2.3.1)")
        sb.SANDBOX_FUNCTIONS["optimize_hamper"] = (healthy_solver[0], broken_solver)
        d.say("optimize_hamper now raises RuntimeError")

        d.step("Buyer asks for a hamper 5 times; the Gifting agent fails every time")
        for i in range(5):
            prompt = f"Build {300 + i * 10} eco-friendly Diwali gift hampers under 1500 rupees each"
            r = c.post("/v1/chat", json={"prompt": prompt}, headers=buyer).json()
            d.check(r["decision"]["agent_id"] == "gifting_agent", f"routed to {r['decision']['agent_id']}")
            d.check(r["crag"]["final_verdict"] == "FAIL", "the broken solver should fail CRAG")
            d.say(f"#{i + 1} {prompt[:48]}... -> CRAG {r['crag']['final_verdict']} after "
                  f"{r['crag']['corrections']} corrections, needs_human={r['needs_human']}")
        health = eng.devops.fault_health("gifting_agent")
        d.say(f"Treewinder: gifting_agent pass rate {health['pass_rate']:.0%} over {health['runs']} runs")

        d.step("DevOpsAgent checks health and locks the Gifting agent out")
        acts = c.post("/v1/devops/check", headers=admin).json()["actions"]
        d.check(len(acts) == 1 and acts[0]["action"] == "tool_lockout", f"expected a tool lockout, got {acts}")
        d.check(acts[0]["detail"].get("circuit_breaker") is not None, "should be the circuit breaker path")
        d.check(eng.controls.tools_disabled("gifting_agent"), "tools should be disabled")
        d.say(f"action={acts[0]['action']} level={acts[0]['level']} ({acts[0]['reason']})")
        d.say(f"circuit breaker: {acts[0]['detail']['circuit_breaker']}")
        d.say(f"ledger devops block #{acts[0]['ledger_block']['index']}")

        d.step("Buyer asks again: safe answer + the request lands in the Human SI queue")
        prompt = "We need 400 eco-friendly welcome hampers for new joiners, budget 1500 rupees per hamper"
        r = c.post("/v1/chat", json={"prompt": prompt}, headers=buyer).json()
        d.check(r["needs_human"] and r["human_si"] and r["human_si"]["reason"] == "tool_lockout", f"{r['human_si']}")
        ticket_id, session_id = r["human_si"]["ticket_id"], r["session_id"]
        d.say(f"agent says: {r['answer'][:150]}...")
        d.say(f"ticket {ticket_id} priority={r['human_si']['priority']} reason={r['human_si']['reason']}")

        d.step("CEO opens the Human SI queue")
        q = c.get("/v1/human_si/queue", headers=admin).json()
        d.check(q["tickets"][0]["id"] == ticket_id, "the lockout ticket should be first (high priority)")
        d.say(f"{q['stats']['open']} open tickets ({q['stats']['open_by_reason']}); first: {ticket_id}")

        d.step("CEO builds the hamper by hand (override)")
        bad = c.post("/v1/human_si/resolve", headers=admin, json={"ticket_id": ticket_id, "product_ids": ["P002", "P003", "P005"]})
        d.check(bad.status_code == 409, "an over-budget hamper must need an explicit override")
        d.say(f"first try over budget -> 409: {bad.json()['detail']['warnings'][0]}")
        res = c.post("/v1/human_si/resolve", headers=admin, json={
            "ticket_id": ticket_id, "product_ids": ["P002", "P004", "P006", "P007"],
            "answer": "Sorry for the wait, I've put this one together myself.",
            "note": "solver down after release 2.3.1; built by hand"}).json()
        d.check(res["status"] == "PENDING_APPROVAL", f"over ₹50,000 needs a second admin: {res['status']}")
        d.say(f"four-eyes: ₹{res['pending']['value']:,.0f} > ₹50,000 -> PENDING_APPROVAL")
        own = c.post("/v1/human_si/confirm", headers=admin, json={"ticket_id": ticket_id, "decision": "approve"})
        d.check(own.status_code == 403, "nobody approves their own override")
        res = c.post("/v1/human_si/confirm", headers=cfo, json={"ticket_id": ticket_id, "decision": "approve",
                                                                "note": "checked the solver incident"}).json()
        d.say("the CEO's self-approval -> 403; the CFO approves")
        h = res["resolution"]["hamper"]
        d.check(res["status"] == "RESOLVED" and h["unit_price"] <= 1500 and h["all_eco"], f"{res}")
        d.say(f"hamper: {[i['name'] for i in h['items']]}")
        d.say(f"₹{h['unit_price']:,.0f} x {h['quantity']} = ₹{h['order_total']:,.0f}; "
              f"saves {h['esg']['total']['carbon_saved_kg']} kg CO2e")
        d.say(f"ledger human_si block #{res['resolution']['ledger_block']['index']} (HUMAN_OVERRIDE)")

        d.step("Buyer sees the CEO's answer")
        t = c.get(f"/v1/human_si/tickets/{ticket_id}", headers=buyer).json()
        d.check(t["status"] == "RESOLVED" and "ai_answer" not in t and "note" not in t["resolution"], "buyer view")
        d.check("Human SI" in c.get(f"/v1/sessions/{session_id}", headers=buyer).text, "answer in the conversation")
        d.say(f"ticket {t['status']}: {t['resolution']['answer'][:110]}...")

        d.step("Fix deployed: DevOps resets the agent and it answers on its own again")
        sb.SANDBOX_FUNCTIONS["optimize_hamper"] = healthy_solver
        c.post("/v1/devops/reset/gifting_agent", headers=admin)
        r = c.post("/v1/chat", json={"prompt": "Build 250 eco gift hampers under 1500 rupees"}, headers=buyer).json()
        d.check(r["crag"]["final_verdict"] == "PASS" and not r["needs_human"], f"agent should be healthy: {r['crag']}")
        d.say(f"CRAG {r['crag']['final_verdict']}, needs_human={r['needs_human']}")

        d.step("Treewinder ledger: everything is on the tamper-evident chain")
        v = c.get("/v1/ledger/verify", headers=admin).json()
        kinds: dict = {}
        for b in eng.ledger.all():
            kinds[b.kind] = kinds.get(b.kind, 0) + 1
        d.check(v["valid"] and kinds.get("devops") and kinds.get("human_si"), f"{v} {kinds}")
        d.say(f"chain valid={v['valid']} blocks={v['blocks'] if 'blocks' in v else len(eng.ledger)} by kind={kinds}")
        d.say("E2E PASSED")
        return {"ticket_id": ticket_id, "kinds": kinds, "valid": v["valid"]}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Edge SI end-to-end demo")
    p.add_argument("--keep", action="store_true", help="keep the temp data folder")
    p.add_argument("--quiet", action="store_true")
    args = p.parse_args(argv)
    data_dir = Path(tempfile.mkdtemp(prefix="edge_si_e2e_"))
    configure(data_dir)
    try:
        run(args.quiet)
        return 0
    except AssertionError as exc:
        print(f"\n{exc}")
        return 1
    finally:
        if args.keep:
            print(f"\nledger kept in {data_dir}")
        else:
            shutil.rmtree(data_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
