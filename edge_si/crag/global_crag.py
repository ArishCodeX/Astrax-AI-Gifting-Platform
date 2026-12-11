"""
Global CRAG - the Organizer's own last check before anything reaches the user.

Per-agent CRAG (Part 3) checks *inside* each agent's specialty. Global CRAG
checks the final answer against system-wide rules, for EVERY agent, including
LLM-only agents that have no tools of their own:

  checks (FAIL)                                    corrective action
  ───────────────────────────────────────────────  ─────────────────────────────────────────────
  agent_crag_passed  agent's own CRAG ended PASS    flag for human review (Human SI, Part 8)
  grounded_figures   every number in the answer     re-run the agent once with a strict
                     comes from tool data, the      "only use given figures" instruction;
                     user's request or the catalog  if still ungrounded, add a clear warning
  no_pii_leak        no emails / phone numbers /    redact them from the answer
                     Aadhaar / PAN-like ids leaked
                     by a non-PII agent

  warnings (never block)
  ───────────────────────────────────────────────
  relevance          answer is about the request
  agent_health       Treewinder says the agent is degraded
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

from ..core.embedder import Embedder, cosine
from .base import Grade

_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.,])[0-9][0-9,]*(?:\.[0-9]+)?")
PII_PATTERNS = {
    "email": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "phone": re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)"),
    "aadhaar": re.compile(r"(?<!\d)\d{4}\s\d{4}\s\d{4}(?!\d)"),
    "pan": re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b"),
}
GROUNDING_INSTRUCTION = (
    "\n\nIMPORTANT: Only state numbers (prices, quantities, totals, percentages) that appear in the request "
    "or in data you were given. If a figure is unknown, say it will be confirmed instead of estimating it."
)
UNGROUNDED_WARNING = "⚠️ Some figures above could not be verified against our catalog and should be confirmed."


def numbers_in(text: str) -> List[float]:
    out = []
    for m in _NUM_RE.findall(text):
        try:
            out.append(float(m.replace(",", "")))
        except ValueError:
            pass
    return out


def _expand(values: Iterable[float]) -> Set[float]:
    """Allowed figures plus the usual unit conversions / roundings an honest summary would make."""
    allowed: Set[float] = set()
    for v in values:
        for x in (v, v / 1000, v * 1000, v / 100, v * 100):
            for d in (0, 1, 2):
                allowed.add(round(x, d))
    return allowed


@dataclass
class GlobalVerdict:
    grade: Grade
    agent_id: Optional[str]
    answer: str
    warnings: List[str] = field(default_factory=list)
    actions: List[str] = field(default_factory=list)
    ungrounded: List[float] = field(default_factory=list)
    reran_agent: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step": "global_crag",
            "agent_id": self.agent_id,
            "verdict": self.grade.verdict,
            "reasons": self.grade.reasons or ["all checks passed"],
            "checks": self.grade.checks,
            "warnings": self.warnings,
            "actions": self.actions or ["return to user"],
            "ungrounded_figures": self.ungrounded,
        }


class GlobalCRAG:
    def __init__(self, embedder: Embedder, reference_text: Callable[[], str] = lambda: "",
                 relevance_threshold: float = 0.03, small_number_limit: float = 12):
        self.embedder = embedder
        self.reference_text = reference_text  # e.g. the product catalog dump: legitimate figures
        self.relevance_threshold = relevance_threshold
        self.small_number_limit = small_number_limit  # list counters like "1." or "3 items" are fine

    # ----------------------------------------------------------------- checks
    def _ungrounded(self, answer: str, sources: List[str]) -> List[float]:
        allowed = _expand(n for s in sources for n in numbers_in(s))
        bad = []
        for n in numbers_in(answer):
            if n <= self.small_number_limit:
                continue
            if round(n, 0) in allowed or round(n, 1) in allowed or round(n, 2) in allowed:
                continue
            bad.append(n)
        return sorted(set(bad))

    @staticmethod
    def find_pii(text: str) -> Dict[str, List[str]]:
        return {k: p.findall(text) for k, p in PII_PATTERNS.items() if p.findall(text)}

    @staticmethod
    def redact(text: str) -> str:
        for k, p in PII_PATTERNS.items():
            text = p.sub(f"[{k} redacted]", text)
        return text

    def grade(self, *, prompt: str, answer: str, agent_id: Optional[str], agent_trace: List[Dict[str, Any]],
              agent_data: Dict[str, Any], history_text: str, sensitivity: str,
              health: Optional[Dict[str, Any]]) -> (Grade, List[str], List[float]):
        checks: Dict[str, bool] = {}
        reasons: List[str] = []
        warnings: List[str] = []

        outputs = [e for e in agent_trace if e.get("stage") == "tool_output"]
        if outputs:
            checks["agent_crag_passed"] = outputs[-1].get("verdict") == "PASS"
            if not checks["agent_crag_passed"]:
                reasons.append(f"{agent_id}'s own CRAG ended in FAIL: {'; '.join(outputs[-1].get('reasons') or [])}")

        sources = [prompt, history_text, json.dumps(agent_data, default=str), self.reference_text()]
        bad = self._ungrounded(answer, sources)
        checks["grounded_figures"] = not bad
        if bad:
            reasons.append(f"figures not found in request, tool data or catalog: {bad[:8]}")

        if sensitivity != "pii":
            leaked = self.find_pii(answer)
            checks["no_pii_leak"] = not leaked
            if leaked:
                reasons.append(f"answer contains personal data: {sorted(leaked)}")

        if not agent_trace and answer.strip():
            rel = cosine(self.embedder.embed(prompt), self.embedder.embed(answer))
            if rel < self.relevance_threshold:
                warnings.append(f"answer may not address the request (relevance {rel:.2f})")
        if health and health.get("status") == "degraded":
            warnings.append(f"Treewinder: {agent_id} is degraded (pass rate {health.get('pass_rate')} "
                            f"over {health.get('runs')} runs)")
        return Grade.from_checks(checks, reasons), warnings, bad

    # --------------------------------------------------------------- evaluate
    def evaluate(self, *, prompt: str, answer: str, agent_id: Optional[str], agent_trace: List[Dict[str, Any]],
                 agent_data: Dict[str, Any], history_text: str = "", sensitivity: str = "standard",
                 health: Optional[Dict[str, Any]] = None,
                 rerun: Optional[Callable[[str], Any]] = None) -> GlobalVerdict:
        """`rerun(extra_instruction)` re-runs the agent and returns (answer, trace, data)."""
        kw = dict(agent_id=agent_id, history_text=history_text, sensitivity=sensitivity, health=health)
        grade, warnings, bad = self.grade(prompt=prompt, answer=answer, agent_trace=agent_trace,
                                          agent_data=agent_data, **kw)
        v = GlobalVerdict(grade, agent_id, answer, warnings, [], bad)
        if grade.passed:
            return v

        # corrective action 1: ungrounded figures -> re-run the agent once with a strict instruction
        if not grade.checks.get("grounded_figures", True) and rerun is not None:
            new_answer, new_trace, new_data = rerun(GROUNDING_INSTRUCTION)
            v.reran_agent = True
            v.actions.append("re-ran agent with grounding instruction")
            grade2, warnings2, bad2 = self.grade(prompt=prompt, answer=new_answer, agent_trace=new_trace,
                                                 agent_data=new_data, **kw)
            v.answer, v.ungrounded, v.warnings = new_answer, bad2, warnings2
            if grade2.passed:
                v.grade = Grade(True, [f"fixed after re-run (was: {'; '.join(grade.reasons)})"], grade2.checks)
                return v
            grade = grade2

        # corrective action 2: still ungrounded -> warn the reader instead of presenting guesses as facts
        if not grade.checks.get("grounded_figures", True):
            v.answer = f"{v.answer}\n\n{UNGROUNDED_WARNING}"
            v.actions.append("appended unverified-figures warning")
        # corrective action 3: PII -> redact
        if not grade.checks.get("no_pii_leak", True):
            v.answer = self.redact(v.answer)
            v.actions.append("redacted personal data")
        # corrective action 4: agent CRAG failed -> needs a human (Human SI layer, Part 8)
        if not grade.checks.get("agent_crag_passed", True):
            v.actions.append("flagged for human review")
        v.grade = grade
        return v
