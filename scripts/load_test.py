"""
Live demo: hammer the running Edge SI server and watch the tri-traffic system cope.

    python scripts/load_test.py --admin-password <pw>            # server on http://127.0.0.1:8000
    python scripts/load_test.py --admin-password <pw> --distinct 40

Scenario 1 - "thundering herd": N users send the SAME prompt at the same instant.
             Expect 1 standard request, the rest coalesced / fast (the LLM is hit once).
Scenario 2 - "storm": M DIFFERENT prompts at once.
             Expect standard + slow lanes, maybe some 503 shed, and the server stays up.
Scenario 3 - "agent locks": 5 requests at once - 2 Gifting, 2 ESG, 1 Quotation.
             Different agents run in parallel on different sub-organizers; the 2nd request
             for the same agent waits for that agent's lock. Prints a timeline.
Then prints /v1/system/load.

    python scripts/load_test.py --admin-password <pw> --only-locks     # just scenario 3
"""
from __future__ import annotations

import argparse
import asyncio
import random
import time
from collections import Counter

import httpx


async def login(c: httpx.AsyncClient, user: str, pw: str) -> str:
    r = await c.post("/v1/auth/login", json={"username": user, "password": pw})
    r.raise_for_status()
    return r.json()["access_token"]


async def make_buyers(c: httpx.AsyncClient, n: int) -> list:
    tokens = []
    for i in range(n):
        user, pw = f"loadtest_{i}", "LoadTest123"
        await c.post("/v1/auth/signup", json={"username": user, "password": pw, "company": "Load Test"})
        tokens.append(await login(c, user, pw))
    return tokens


async def fire(c: httpx.AsyncClient, prompts: list, tokens: list) -> list:
    async def one(i, p):
        t0 = time.perf_counter()
        r = await c.post("/v1/chat", json={"prompt": p},
                         headers={"Authorization": f"Bearer {tokens[i % len(tokens)]}"})
        return r.status_code, r.headers.get("x-edge-lane", "?"), (time.perf_counter() - t0) * 1000
    return await asyncio.gather(*[one(i, p) for i, p in enumerate(prompts)])


def report(title: str, results: list) -> None:
    lanes = Counter(l for _, l, _ in results)
    codes = Counter(s for s, _, _ in results)
    ms = sorted(m for _, _, m in results)
    print(f"\n=== {title} ({len(results)} requests) ===")
    print(f"  lanes : {dict(lanes)}")
    print(f"  status: {dict(codes)}")
    print(f"  latency ms: min {ms[0]:.0f} | median {ms[len(ms) // 2]:.0f} | max {ms[-1]:.0f}")


async def agent_lock_demo(c: httpx.AsyncClient, tokens: list, nonce: int) -> None:
    reqs = [
        ("Gifting #1", f"Build {nonce}1 eco gift hampers under 1500 rupees"),
        ("Gifting #2", f"Build {nonce}2 eco gift hampers under 2500 rupees"),
        ("ESG #1", f"ESG impact certificate for P002, P004 and P006 for {nonce}3 hampers"),
        ("ESG #2", f"ESG impact certificate for P003 and P012 for {nonce}4 hampers"),
        ("Quotation", f"Send me a quotation for {nonce}5 hampers with GST"),
    ]
    t_start = time.perf_counter()

    async def one(i, label, prompt):
        r = await c.post("/v1/chat", json={"prompt": prompt},
                         headers={"Authorization": f"Bearer {tokens[i % len(tokens)]}"})
        end = (time.perf_counter() - t_start) * 1000
        d = r.json() if r.status_code == 200 else {}
        agent = (d.get("result") or {}).get("agent_id", f"HTTP {r.status_code}")
        return label, agent, d.get("sub_organizer", "-"), r.headers.get("x-edge-lane", "?"), \
            d.get("agent_lock_wait_ms", 0.0), end

    rows = await asyncio.gather(*[one(i, l, p) for i, (l, p) in enumerate(reqs)])
    print("\n=== Scenario 3: per-agent locks (5 requests sent at the same instant) ===")
    print(f"  {'request':<11} {'agent':<16} {'sub-organizer':<16} {'lane':<9} {'lock wait':>10} {'finished at':>12}")
    for label, agent, so, lane, wait, end in sorted(rows, key=lambda r: r[5]):
        note = "  <- waited for the same agent" if wait >= 1 else ""
        print(f"  {label:<11} {agent:<16} {so:<16} {lane:<9} {wait:>8.1f}ms {end:>10.1f}ms{note}")


async def main(a) -> None:
    async with httpx.AsyncClient(base_url=a.url, timeout=120) as c:
        admin = await login(c, "admin", a.admin_password)
        tokens = await make_buyers(c, a.users)
        nonce = random.randint(10, 99)  # fresh numbers so the run starts with a cold cache
        await agent_lock_demo(c, tokens, nonce)
        if a.only_locks:
            return await print_load(c, admin)
        same = [f"I need {nonce}0 eco-friendly welcome kits for $50 each"] * a.same
        report("Scenario 1: same prompt, same instant", await fire(c, same, tokens))
        distinct = [f"Send me a quotation for {nonce * 100 + i} hampers with GST" for i in range(a.distinct)]
        report("Scenario 2: different prompts, same instant", await fire(c, distinct, tokens))
        await print_load(c, admin)


async def print_load(c: httpx.AsyncClient, admin: str) -> None:
    load = (await c.get("/v1/system/load", headers={"Authorization": f"Bearer {admin}"})).json()
    print("\n=== /v1/system/load ===")
    for k in ("status", "active_requests", "queued_requests", "organizer_pool_active", "organizer_pool_queued",
              "cache_hit_rate", "avg_latency_ms"):
        print(f"  {k}: {load[k]}")
    print("  agent_lock_wait_times:")
    for agent, w in load["agent_lock_wait_times"].items():
        print(f"    {agent:<16} avg {w['avg_wait_ms']:>7.1f}ms  max {w['max_wait_ms']:>7.1f}ms  "
              f"waited {w['had_to_wait']}/{w['acquisitions']}")
    print(f"  pool handled: {load['organizer_pool']['handled']}")
    print(f"  gate: {load['gate']}")
    print(f"  llm : {load['llm']}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://127.0.0.1:8000")
    p.add_argument("--admin-password", required=True)
    p.add_argument("--users", type=int, default=10, help="buyer accounts to spread requests over")
    p.add_argument("--same", type=int, default=20)
    p.add_argument("--distinct", type=int, default=30)
    p.add_argument("--only-locks", action="store_true", help="run only the agent-lock demo (scenario 3)")
    asyncio.run(main(p.parse_args()))
