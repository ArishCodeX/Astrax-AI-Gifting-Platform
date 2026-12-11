"""
CRAG building blocks shared by every agent.

Notebook: "Separate CRAG for each agent, like each agent has its own way and
designed CRAG to stop hallucination calling even at the tool level."

Each agent writes its OWN grader (what "correct" means differs per agent), but
they all report in the same shape, so the Treewinder bot (Part 4) can read
every agent's CRAG history from one place:

    {"step": "crag", "agent_id", "stage", "attempt", "verdict": "PASS"|"FAIL",
     "reasons": [...], "action": "<corrective action taken or 'return'>"}
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List


@dataclass
class Grade:
    passed: bool
    reasons: List[str] = field(default_factory=list)
    checks: Dict[str, bool] = field(default_factory=dict)

    @property
    def verdict(self) -> str:
        return "PASS" if self.passed else "FAIL"

    @classmethod
    def from_checks(cls, checks: Dict[str, bool], reasons: List[str]) -> "Grade":
        return cls(all(checks.values()), reasons, checks)


class CRAGTrace:
    """Collects CRAG evaluations for one agent run."""

    def __init__(self, agent_id: str):
        self.agent_id = agent_id
        self.entries: List[Dict[str, Any]] = []

    def record(self, stage: str, attempt: int, grade: Grade, action: str, **extra: Any) -> None:
        self.entries.append({
            "step": "crag",
            "agent_id": self.agent_id,
            "stage": stage,
            "attempt": attempt,
            "verdict": grade.verdict,
            "reasons": list(grade.reasons) or ["all checks passed"],
            "checks": dict(grade.checks),
            "action": action,
            "ts": time.time(),
            **extra,
        })

    @property
    def corrections(self) -> int:
        return sum(1 for e in self.entries if e["verdict"] == "FAIL")
