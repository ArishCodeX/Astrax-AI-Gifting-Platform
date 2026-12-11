"""
Zenith demo: watch the auto-scaler react to real traffic heat, ask the CEO, and scale back down.

    python scripts/zenith_demo.py

Runs in-process with the offline mock model. 40 long-running requests hit a gate with 5 slots and a
12-place slow queue, so traffic gets heated; Zenith grows the pool on its own up to 8, asks the CEO
(Human SI) for 9-10, the CEO approves, then the traffic ends and Zenith shrinks back to 5.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


async def main() -> int:
    data = Path(tempfile.mkdtemp(prefix="edge_si_zenith_"))
    os.environ.update({"EDGE_SI_SANDBOX_MODE": "inline", "EDGE_SI_ADMIN_PASSWORD": "ZenithDemo123"})
    from edge_si.config import EdgeSIConfig
    from edge_si.engine import EdgeSIEngine
    from edge_si.traffic.gate import Overloaded

    cfg = EdgeSIConfig()
    cfg.data_dir, cfg.llm_provider = data, "mock"
    cfg.gate_slow_queue_max, cfg.zenith_cooldown_s = 12, 0.3
    eng = EdgeSIEngine(cfg)
    z, gate, pool = eng.zenith, eng.gate, eng.pool
    served = {"ok": 0, "shed": 0}

    async def request(i: int):
        try:
            async with gate.slot():
                async with pool.lease():
                    await asyncio.sleep(1.2)       # a slow model call
            served["ok"] += 1
        except Overloaded:
            served["shed"] += 1

    def show(tag: str):
        h = z.heat()
        print(f"  {tag:<28} pool={pool.size:>2}  slots={gate.standard_slots:>2}  active={h['active']:>2}  "
              f"queued={h['queued']:>2}/{h['slow_queue_max']}  heated={h['heated']}")

    print("\n=== Traffic spike: 40 requests at once")
    tasks = [asyncio.create_task(request(i)) for i in range(40)]
    await asyncio.sleep(0.05)
    show("spike")
    for i in range(4):
        for e in z.check():
            print(f"    zenith: {e['verdict']:<14} {e.get('kind', ''):<15} pool now {e['pool_size']}"
                  + (f"  -> CEO ticket {e['ticket_id']}" if e.get("ticket_id") else ""))
        show(f"after check {i + 1}")
        await asyncio.sleep(0.05)

    print("\n=== CEO opens the Human SI queue and approves")
    for t in eng.human_si.pending_approvals("zenith_scale"):
        print(f"    ticket {t.id}: {t.prompt}")
        res = eng.human_si.resolve(t.id, by="ceo", decision="approve", note="festival peak")
        print(f"    approved -> {res['resolution']['outcome']}")
    show("after approval")

    await asyncio.gather(*tasks)
    print(f"\n=== Spike over: {served['ok']} served, {served['shed']} shed")
    for i in range(8):
        await asyncio.sleep(cfg.zenith_cooldown_s + 0.05)
        for e in z.check():
            print(f"    zenith: {e['verdict']:<14} removed {e.get('removed')}  pool now {pool.size}")
    show("calm")
    kinds = [b.verdict for b in eng.ledger.blocks(kind="zenith", newest_first=False, limit=1000)]
    print(f"\nLedger: {len(kinds)} zenith blocks {sorted(set(kinds))}, chain valid={eng.ledger.verify().valid}")
    shutil.rmtree(data, ignore_errors=True)
    return 0 if pool.size == cfg.organizer_pool_size and "AWAITING_CEO" in kinds else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
