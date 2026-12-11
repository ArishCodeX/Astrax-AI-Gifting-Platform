"""
DevOpsAgent - the self-fixing bot (notebook page 2: "DevOps bots: automatic
CI/CD pipeline and self fixing agents").

Every `interval_s` (and on demand) it reads the Treewinder health of every
agent. Only failures the AGENT caused count; failures caused by the request
itself (e.g. "no hamper fits a ₹100 budget") are not the agent's fault and
are ignored. If an agent's pass rate drops below `threshold` over at least
`min_samples` runs, the DevOpsAgent escalates through a playbook:

  level 1  PROMPT HARDENING   add rules targeted at the top failure reasons to the
                              agent's system prompt (e.g. "never exceed the budget")
  level 2  SAFE MODE          switch on hard guardrails from the first attempt
                              (Gifting: eco-only, budget clamped, no forced items)
  level 3  TOOL LOCKOUT       disable the agent's tools for `lockout_s`; requests
                              get a safe answer and are flagged for human review

CIRCUIT BREAKER: if EVERY run failed and every failure is a tool crash / timeout
(the tool itself is down), prompt tweaks and safe mode cannot help, so it skips
straight to level 3 and sends requests to the Human SI queue at once.

After each fix it only judges runs that happened AFTER the fix, so old
failures don't trigger a second fix. When the agent is healthy again
(>= `recover_threshold`) it is marked recovered and a tool lockout is lifted.
Every action is a "devops" block in the Treewinder ledger.
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from ..treewinder.bot import Treewinder, reason_key
from .controls import AgentControls

USER_FAULT_PATTERNS = [
    re.compile(p, re.I) for p in (
        r"fits a budget", r"no products to choose from", r"cheapest \d+ items cost",
        r"needs (budget|hamper)", r"none of the items has ESG data",
    )
]

# the tool itself is broken (not the LLM's arguments): crashes, sandbox kills, timeouts
OUTAGE_PATTERNS = [
    re.compile(p, re.I) for p in (
        r"crash", r"failed in sandbox", r"was killed", r"exceeded [\d.]+s", r"timed? ?out",
        r"worker (died|restarted)",
    )
]

# failure reason -> prompt rule that targets it
REASON_RULES = [
    (re.compile(r"budget", re.I), "Always pass the user's exact per-item budget as max_budget and never exceed it."),
    (re.compile(r"eco", re.I), "Always set eco_only=true; never include products without the 'eco' tag."),
    (re.compile(r"hallucinat|not in catalog|unknown product", re.I),
     "Only use product ids that appear in the catalog; never invent ids."),
    (re.compile(r"figures not found|ungrounded", re.I),
     "Only state numbers that come from tool results or the user's request."),
    (re.compile(r"stock", re.I), "Prefer products with enough stock for the full order quantity."),
    (re.compile(r"solver|error|failed", re.I), "Use only the documented tool arguments with valid values."),
]
GENERIC_RULE = "Double-check every tool argument against the user's request before calling a tool."


def is_user_fault(reason: str) -> bool:
    return any(p.search(reason) for p in USER_FAULT_PATTERNS)


def is_outage(reason: str) -> bool:
    return any(p.search(reason) for p in OUTAGE_PATTERNS)


@dataclass
class AgentFixState:
    level: int = 0
    fixed_at: float = 0.0
    status: str = "healthy"         # healthy | fixing | locked_out | recovered
    actions: List[Dict[str, Any]] = field(default_factory=list)


class DevOpsAgent:
    LEVELS = {1: "prompt_hardening", 2: "safe_mode", 3: "tool_lockout"}

    def __init__(self, treewinder: Treewinder, controls: AgentControls, threshold: float = 0.5,
                 recover_threshold: float = 0.8, min_samples: int = 5, lockout_s: float = 600,
                 interval_s: float = 30.0, circuit_breaker: bool = True):
        self.treewinder = treewinder
        self.controls = controls
        self.threshold = threshold
        self.recover_threshold = recover_threshold
        self.min_samples = min_samples
        self.lockout_s = lockout_s
        self.interval_s = interval_s
        self.circuit_breaker = circuit_breaker
        self.state: Dict[str, AgentFixState] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.checks = 0
        self.last_check: Optional[float] = None
        self.listeners: List[Any] = []   # AD Verse RollbackAgent: called with every action

    # ------------------------------------------------------------- health
    def fault_health(self, agent_id: str, since: float = 0.0) -> Dict[str, Any]:
        runs = self.treewinder.runs(agent_id, since)
        agent_faults = [r for r in runs if r.verdict == "FAIL" and any(not is_user_fault(x) for x in r.reasons)]
        user_faults = [r for r in runs if r.verdict == "FAIL" and r not in agent_faults]
        n = len(runs)
        reasons: Dict[str, int] = {}
        for r in agent_faults:
            for x in r.reasons:
                if not is_user_fault(x):
                    reasons[reason_key(x)] = reasons.get(reason_key(x), 0) + 1
        return {
            "runs": n,
            "agent_faults": len(agent_faults),
            "user_faults": len(user_faults),
            "pass_rate": round(1 - len(agent_faults) / n, 3) if n else None,
            "top_reasons": sorted(reasons.items(), key=lambda kv: -kv[1])[:3],
            "raw_reasons": [x for r in agent_faults for x in r.reasons if not is_user_fault(x)],
        }

    # ------------------------------------------------------------- playbook
    def _apply(self, agent_id: str, level: int, health: Dict[str, Any]) -> Dict[str, Any]:
        detail: Dict[str, Any] = {}
        if level == 1:
            rules = []
            for pattern, rule in REASON_RULES:
                if any(pattern.search(x) for x in health["raw_reasons"]) and rule not in rules:
                    rules.append(rule)
            rules = rules or [GENERIC_RULE]
            added = [r for r in rules if self.controls.add_prompt_patch(agent_id, r)]
            detail = {"prompt_rules_added": added}
        elif level == 2:
            self.controls.set_safe_mode(agent_id, True)
            detail = {"safe_mode": True}
        elif level == 3:
            until = self.controls.disable_tools(agent_id, self.lockout_s)
            detail = {"tools_disabled_until": until, "lockout_s": self.lockout_s}
        return detail

    def _log(self, agent_id: str, action: str, verdict: str, **payload: Any) -> Dict[str, Any]:
        entry = {"action": action, "agent_id": agent_id, "ts": time.time(), **payload}
        blk = self.treewinder.record_event("devops", entry, agent_id=agent_id, verdict=verdict)
        entry["ledger_block"] = {"index": blk.index, "hash": blk.hash}
        for fn in list(self.listeners):
            try:
                fn(entry)
            except Exception as exc:  # a listener must never break the playbook
                print(f"[edge_si] devops listener failed: {exc}")
        return entry

    # ---------------------------------------------------------------- check
    def check(self) -> List[Dict[str, Any]]:
        """One monitoring pass. Returns the actions taken."""
        actions: List[Dict[str, Any]] = []
        with self._lock:
            self.checks += 1
            self.last_check = time.time()
            for agent_id in self.treewinder.known_agents():
                st = self.state.setdefault(agent_id, AgentFixState())
                health = self.fault_health(agent_id, since=st.fixed_at)
                if health["runs"] < self.min_samples:
                    continue
                public = {k: v for k, v in health.items() if k != "raw_reasons"}
                if health["pass_rate"] < self.threshold:
                    if st.level >= 3:
                        if not self.controls.tools_disabled(agent_id):   # lockout expired, still failing
                            self._apply(agent_id, 3, health)
                            st.fixed_at = time.time()
                            a = self._log(agent_id, "tool_lockout_extended", "FIX", level=3, health=public)
                            st.actions.append(a)
                            actions.append(a)
                        continue
                    outage = (self.circuit_breaker and health["pass_rate"] == 0 and health["raw_reasons"]
                              and all(is_outage(x) for x in health["raw_reasons"]))
                    st.level = 3 if outage else st.level + 1
                    detail = self._apply(agent_id, st.level, health)
                    if outage:
                        detail["circuit_breaker"] = "every run crashed in the tool; prompt fixes can't help"
                    st.fixed_at = time.time()
                    st.status = "locked_out" if st.level == 3 else "fixing"
                    a = self._log(agent_id, self.LEVELS[st.level], "FIX", level=st.level, health=public,
                                  detail=detail, reason=f"agent-caused pass rate {health['pass_rate']:.0%} "
                                                        f"< {self.threshold:.0%} over {health['runs']} runs")
                    st.actions.append(a)
                    actions.append(a)
                elif st.level > 0 and health["pass_rate"] >= self.recover_threshold and st.status != "recovered":
                    if self.controls.tools_disabled(agent_id):
                        self.controls.enable_tools(agent_id)
                    st.status = "recovered"
                    a = self._log(agent_id, "recovered", "RECOVERED", level=st.level, health=public,
                                  detail={"kept": self.controls.snapshot().get(agent_id, {})})
                    st.actions.append(a)
                    actions.append(a)
        return actions

    def reset(self, agent_id: str) -> Dict[str, Any]:
        with self._lock:
            self.controls.reset(agent_id)
            self.state[agent_id] = AgentFixState(fixed_at=time.time())
            return self._log(agent_id, "manual_reset", "RESET")

    # ------------------------------------------------------------ background
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()

        def loop():
            while not self._stop.wait(self.interval_s):
                try:
                    self.check()
                except Exception as exc:  # the monitor must never die
                    print(f"[edge_si] devops check failed: {exc}")

        self._thread = threading.Thread(target=loop, name="devops-agent", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> Dict[str, Any]:
        agents = {}
        for agent_id in self.treewinder.known_agents():
            st = self.state.get(agent_id, AgentFixState())
            h = self.fault_health(agent_id, since=st.fixed_at)
            agents[agent_id] = {
                "status": st.status, "level": st.level, "level_name": self.LEVELS.get(st.level, "none"),
                "health_since_last_fix": {k: v for k, v in h.items() if k != "raw_reasons"},
                "controls": self.controls.snapshot().get(agent_id, {}),
                "actions": len(st.actions),
            }
        return {
            "monitor_running": bool(self._thread and self._thread.is_alive()),
            "interval_s": self.interval_s, "checks": self.checks, "last_check": self.last_check,
            "threshold": self.threshold, "recover_threshold": self.recover_threshold,
            "min_samples": self.min_samples, "agents": agents,
        }
