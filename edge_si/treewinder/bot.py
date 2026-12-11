"""
Treewinder bot.

Notebook: "Plot twist: every agent has its own CRAG, but maintaining becomes
difficult. So there is a Treewinder bot which has access to every CRAG system
of every agent and provides a ledger to the organizer bot."

What it does:
  1. record_request(): after every request, writes the route, the Organizer's
     decision, every per-agent CRAG evaluation and the global CRAG verdict into
     the hash-chained Ledger, and returns a receipt (block hashes + chain head)
     the client can keep as proof.
  2. Keeps a rolling health window per agent (pass rate, corrections, top
     failure reasons) rebuilt from the ledger on startup.
  3. report() / agent_health(): the ledger summary the Organizer consults
     before trusting an agent ("provides a ledger to the organizer bot").
"""
from __future__ import annotations

import re
import threading
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from typing import Any, Deque, Dict, List, Optional

from .ledger import Block, Ledger

_NORMALISE_RE = re.compile(r"\[.*?\]|\(.*?\)|[₹$]?\d[\d,.]*\s*\w*")


def reason_key(reason: str) -> str:
    """Group similar failure reasons: strip ids, numbers and parentheticals."""
    return re.sub(r"\s+", " ", _NORMALISE_RE.sub("…", reason.split(":")[0] if ":" in reason else reason)).strip()[:80]


@dataclass
class RunRecord:
    ts: float
    verdict: str
    corrections: int
    reasons: List[str]


class Treewinder:
    def __init__(self, ledger: Ledger, window: int = 50, degraded_below: float = 0.5, min_samples: int = 5):
        self.ledger = ledger
        self.window = window
        self.degraded_below = degraded_below
        self.min_samples = min_samples
        self._runs: Dict[str, Deque[RunRecord]] = defaultdict(lambda: deque(maxlen=self.window))
        self._global: Deque[RunRecord] = deque(maxlen=window)
        self._lock = threading.Lock()
        self._rebuild()

    # ------------------------------------------------------------- recording
    def record_request(self, *, request_id: str, session_id: str, route: Dict[str, Any],
                       decision: Dict[str, Any], agent_trace: List[Dict[str, Any]],
                       global_crag: Optional[Dict[str, Any]], tokens: Dict[str, Any]) -> Dict[str, Any]:
        blocks: List[Block] = []
        L = self.ledger
        blocks.append(L.append("route", request_id, session_id, {
            "agent_id": route.get("agent_id"), "source": route.get("source"),
            "confidence": route.get("confidence"), "cache_entry_id": route.get("cache_entry_id"),
        }, agent_id=route.get("agent_id")))
        blocks.append(L.append("organizer", request_id, session_id, {
            "agent_id": decision.get("agent_id"), "path": decision.get("path"),
            "llm_called": decision.get("llm_called"), "reasoning": decision.get("reasoning"),
        }, agent_id=decision.get("agent_id")))

        crag_entries = [e for e in agent_trace if e.get("step") == "crag"]
        for e in crag_entries:
            blocks.append(L.append("crag", request_id, session_id, {
                "stage": e.get("stage"), "attempt": e.get("attempt"), "reasons": e.get("reasons"),
                "checks": e.get("checks"), "action": e.get("action"), "tool_args": e.get("tool_args"),
            }, agent_id=e.get("agent_id"), verdict=e.get("verdict")))

        if global_crag:
            blocks.append(L.append("global_crag", request_id, session_id, {
                "reasons": global_crag.get("reasons"), "checks": global_crag.get("checks"),
                "warnings": global_crag.get("warnings"), "actions": global_crag.get("actions"),
                "tokens": tokens,
            }, agent_id=global_crag.get("agent_id"), verdict=global_crag.get("verdict")))

        self._observe(crag_entries, global_crag)
        return {
            "request_id": request_id,
            "blocks": [{"index": b.index, "kind": b.kind, "verdict": b.verdict, "hash": b.hash} for b in blocks],
            "chain_head": L.head_hash,
            "signed": L.signed,
        }

    def record_event(self, kind: str, payload: Dict[str, Any], *, request_id: str = "-", session_id: str = "-",
                     agent_id: Optional[str] = None, verdict: Optional[str] = None) -> Block:
        """For other layers (route corrections, Antibot, Human SI overrides in later parts)."""
        return self.ledger.append(kind, request_id, session_id, payload, agent_id, verdict)

    def _observe(self, crag_entries: List[Dict[str, Any]], global_crag: Optional[Dict[str, Any]]) -> None:
        by_agent: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for e in crag_entries:
            by_agent[e.get("agent_id")].append(e)
        now = time.time()
        with self._lock:
            for aid, entries in by_agent.items():
                outputs = [e for e in entries if e.get("stage") == "tool_output"] or entries
                fails = [e for e in entries if e.get("verdict") == "FAIL"]
                reasons = [r for e in fails for r in (e.get("reasons") or [])]
                self._runs[aid].append(RunRecord(now, outputs[-1].get("verdict", "PASS"), len(fails), reasons))
            if global_crag:
                failed = global_crag.get("verdict") == "FAIL"
                self._global.append(RunRecord(now, global_crag.get("verdict", "PASS"), 0,
                                              list(global_crag.get("reasons") or []) if failed else []))

    def _rebuild(self) -> None:
        """Rebuild health windows from the ledger after a restart."""
        per_request: Dict[str, List[Block]] = defaultdict(list)
        for b in self.ledger.all()[-self.window * 20:]:
            if b.kind in ("crag", "global_crag"):
                per_request[b.request_id].append(b)
        for blocks in per_request.values():
            entries = [{"agent_id": b.agent_id, "verdict": b.verdict, "stage": b.payload.get("stage"),
                        "reasons": b.payload.get("reasons")} for b in blocks if b.kind == "crag"]
            g = next(({"verdict": b.verdict, "reasons": b.payload.get("reasons")} for b in blocks
                      if b.kind == "global_crag"), None)
            self._observe(entries, g)

    # --------------------------------------------------------------- reports
    def runs(self, agent_id: str, since: float = 0.0) -> List[RunRecord]:
        return [r for r in list(self._runs.get(agent_id, [])) if r.ts >= since]

    def known_agents(self) -> List[str]:
        return sorted(self._runs)

    def agent_health(self, agent_id: str, since: float = 0.0) -> Dict[str, Any]:
        runs = self.runs(agent_id, since)
        n = len(runs)
        if n == 0:
            return {"agent_id": agent_id, "runs": 0, "status": "no_data"}
        passed = sum(r.verdict == "PASS" for r in runs)
        rate = passed / n
        top = Counter(reason_key(x) for r in runs for x in r.reasons).most_common(3)
        status = "degraded" if (n >= self.min_samples and rate < self.degraded_below) else "healthy"
        return {
            "agent_id": agent_id,
            "runs": n,
            "pass_rate": round(rate, 3),
            "first_try_pass_rate": round(sum(r.corrections == 0 for r in runs) / n, 3),
            "avg_corrections": round(sum(r.corrections for r in runs) / n, 2),
            "top_failure_reasons": [{"reason": k, "count": c} for k, c in top],
            "status": status,
        }

    def report(self) -> Dict[str, Any]:
        """The ledger summary handed to the Organizer (and shown on the dashboard)."""
        agents = {aid: self.agent_health(aid) for aid in sorted(self._runs)}
        g = list(self._global)
        verify = self.ledger.verify()
        return {
            "agents": agents,
            "global_crag": {
                "runs": len(g),
                "pass_rate": round(sum(r.verdict == "PASS" for r in g) / len(g), 3) if g else None,
                "top_failure_reasons": [{"reason": k, "count": c} for k, c in
                                        Counter(reason_key(x) for r in g for x in r.reasons).most_common(3)],
            },
            "ledger": {"blocks": verify.blocks, "valid": verify.valid, "head_hash": verify.head_hash,
                       "signed": verify.signed, "first_bad_index": verify.first_bad_index,
                       "problem": verify.problem},
        }
