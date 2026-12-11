"""
Journe 2.0 - the shared dynamic memory stack of the Fusion swarm.

Every agent runs on its own (separate run, separate CRAG, separate lock), but
they all read and write one memory stack per conversation, so work flows
between them without the agents calling each other:

    Gifting  --publishes--> hamper ----> Inventory, Shipping, Tax, Compliance, ESG read it
    Shipping --publishes--> shipping --> Tax adds the freight line
    Tax      --publishes--> tax -------> Quotation / CEO can see the full price

The stack lives inside the session state (SessionMemory.state), so it follows
the session's owner checks, locks and limits. Each fact records who wrote it
and when; the stack keeps the last 50 writes as a timeline.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

MAX_STACK = 50
# facts written before Journe existed (Parts 3-4) are still readable under their new names
LEGACY_KEYS = {"hamper": "last_hamper", "esg": "last_esg"}


def _board(state: Dict[str, Any]) -> Dict[str, Any]:
    return state.setdefault("journe", {"facts": {}, "stack": []})


def publish(state: Dict[str, Any], agent_id: str, key: str, value: Any, summary: str = "") -> None:
    b = _board(state)
    now = time.time()
    b["facts"][key] = {"value": value, "by": agent_id, "ts": now}
    b["stack"].append({"key": key, "by": agent_id, "ts": now, "summary": summary[:160]})
    del b["stack"][:-MAX_STACK]
    if key in LEGACY_KEYS:
        state[LEGACY_KEYS[key]] = value


def recall(state: Dict[str, Any], key: str) -> Optional[Any]:
    fact = _board(state)["facts"].get(key)
    if fact is not None:
        return fact["value"]
    legacy = LEGACY_KEYS.get(key)
    return state.get(legacy) if legacy else None


def snapshot(state: Dict[str, Any]) -> Dict[str, Any]:
    """What the stack holds right now: one line per fact (who wrote it, when) + the write timeline."""
    b = _board(state)
    facts: Dict[str, Any] = {k: {"by": f["by"], "ts": f["ts"]} for k, f in b["facts"].items()}
    for key, legacy in LEGACY_KEYS.items():
        if key not in facts and state.get(legacy):
            facts[key] = {"by": "legacy", "ts": None}
    return {"facts": facts, "stack": list(b["stack"])}


def keys(state: Dict[str, Any]) -> List[str]:
    return sorted(snapshot(state)["facts"])
