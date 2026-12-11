"""
Edge SI - entry point. Boots the complete architecture (Parts 1-8 + the Pyramid Verse) behind one FastAPI server.

    python main.py                       # http://127.0.0.1:8000/docs
    python main.py --provider mock       # no Ollama needed (offline demo model)
    python main.py --host 0.0.0.0 --port 8080 --reload
    python main.py --check               # boot all 3 verses, print the Pyramid's health, stop (no server)
    python run_server.py                 # same as `python main.py` (PyCharm: right-click -> Run)

What starts, in order (edge_si/engine.py builds it, the server's lifespan starts the background parts):
  1 cached vector layer + semantic router      5 security: JWT roles, Antibot, sandboxed tools
  2 model layer + token minimizer + Organizer  6 tri-traffic: cache, traffic gate, sub-organizer pool
  3 agents with OR-Tools / ESG tools + CRAG    7 DevOpsAgent self-fixing monitor (background thread)
  4 Treewinder ledger + global CRAG            8 Human SI (CEO) override queue

Pyramid Verse (started by engine.start_verses(), stopped by engine.stop_verses()):
  Cyber Triangle Verse (base, 10 security agents)   AD Verse (left, 10 infrastructure agents)
  Dynamic Routing Verse (right, 10 intelligence agents)   Pyramid Apex: Human SI over all 30
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run the Edge SI backend")
    p.add_argument("--host", default=os.getenv("EDGE_SI_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.getenv("EDGE_SI_PORT", "8000")))
    p.add_argument("--reload", action="store_true", help="restart on code changes (development)")
    p.add_argument("--provider", choices=["ollama", "openai", "gemini", "mock"],
                   help="LLM provider for this run (default: EDGE_SI_LLM_PROVIDER or ollama)")
    p.add_argument("--model", help="model name for the chosen provider, e.g. qwen2.5")
    p.add_argument("--no-devops", action="store_true", help="don't start the self-fixing monitor")
    p.add_argument("--log-level", default="info")
    p.add_argument("--check", action="store_true",
                   help="boot the engine and all 3 verses, print the Pyramid Apex health, then stop (no server)")
    return p.parse_args(argv)


def apply_overrides(args: argparse.Namespace) -> None:
    """CLI flags become EDGE_SI_* env vars, so the engine (and reload workers) see the same settings."""
    if args.provider:
        os.environ["EDGE_SI_LLM_PROVIDER"] = args.provider
    if args.model:
        key = {"ollama": "OLLAMA_MODEL", "openai": "OPENAI_MODEL", "gemini": "GEMINI_MODEL"}.get(
            args.provider or os.getenv("EDGE_SI_LLM_PROVIDER", "ollama"))
        if key:
            os.environ[f"EDGE_SI_{key}"] = args.model
    if args.no_devops:
        os.environ["EDGE_SI_DEVOPS_ENABLED"] = "false"


def boot_check(engine=None, settle_s: float = 0.5) -> dict:
    """Start every verse, look at all 30 agents through the Pyramid Apex, stop everything again.
    ok = every verse that is switched on is up and none of its agents is critical or stopped."""
    import time

    if engine is None:
        from edge_si.engine import get_engine
        engine = get_engine()
    started = engine.start_verses()
    try:
        deadline = time.time() + max(settle_s, 0.0) + 5.0
        if started["ad"]:
            engine.ad.tick()                                  # one AD pass so the loop agents have reported
        while time.time() < deadline:
            st = engine.apex.status()
            if not any(a["health"] == "stopped" for a in st["agents"]):
                break
            time.sleep(0.1)
        bad = [f"{a['id']} ({a['health']}: {a['health_reasons'][0]})" for a in st["agents"]
               if a["health"] in ("critical", "stopped")]
        report = {"ok": not bad, "problems": bad, "started": started, "boot_report": engine.boot_report(),
                  "apex": engine.apex.boot_line(), "pyramid": st["pyramid"],
                  "verses": {v: {"health": x["health"], "agents": x["agents"]} for v, x in st["verses"].items()}}
    finally:
        engine.stop_verses()
    return report


def main(argv=None) -> None:
    args = parse_args(argv)
    apply_overrides(args)
    sys.path.insert(0, str(ROOT))
    os.chdir(ROOT)  # the data folder (edge_si_data/) is always next to this file

    if args.check:
        rep = boot_check()
        for layer, line in rep["boot_report"].items():
            print(f"[edge_si]   part {layer:<14} {line}")
        print(f"[edge_si]   {rep['apex']}")
        for v, x in rep["verses"].items():
            print(f"[edge_si]   {v:<8} {x['agents']} agents, {x['health']}")
        print(f"[edge_si] boot check {'PASSED' if rep['ok'] else 'FAILED: ' + '; '.join(rep['problems'])}")
        sys.exit(0 if rep["ok"] else 1)

    import uvicorn

    print(f"[edge_si] starting on http://{args.host}:{args.port}  (API docs: /docs)")
    uvicorn.run("edge_si.api.server:app", host=args.host, port=args.port, reload=args.reload,
                reload_dirs=[str(ROOT / "edge_si")] if args.reload else None, log_level=args.log_level)


if __name__ == "__main__":
    main()
