"""
CerX - execution intelligence.

    HallucinationChecker     NLI cross-encoder + maths check before global CRAG: is every claim entailed by
                             the user's prompt + the tool's JSON output?
    TaskPrioritizer          "build a hamper, calculate shipping and do the taxes" -> a DAG, run in dependency order;
                             independent nodes of a level run in parallel on deep copies of Journe, merged under a lock
    CrossAgentCommunicator   one agent asks another directly (real time, on a scratch copy, nothing written to Journe)
    ResultSynthesizer        several agents' outputs merged into one formatted answer with an order summary
"""
from __future__ import annotations

import copy
import re
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from ..ad_verse.base import ActionLog, ADAgent
from ..tools.base import TOOL_FAILURES

# ======================================================== 7. HallucinationChecker
_NUM_RE = re.compile(r"(?<![A-Za-z])\d[\d,]*(?:\.\d+)?")
_BOOKKEEPING = {"crag_corrections", "context_free", "crag_passed", "needs", "needs_human"}
DEFAULT_NLI_LABELS = ["contradiction", "entailment", "neutral"]   # cross-encoder/nli-* label order


def _numbers(text: str) -> List[float]:
    out = []
    for m in _NUM_RE.findall(text or ""):
        try:
            out.append(float(m.replace(",", "")))
        except ValueError:
            pass
    return out


def flatten_facts(obj: Any, prefix: str = "", out: Optional[List[str]] = None, limit: int = 400) -> List[str]:
    """Tool JSON -> short natural-language facts the NLI model can read ("selected 2 price: 650")."""
    out = [] if out is None else out
    if len(out) >= limit:
        return out
    if isinstance(obj, dict):
        name = obj.get("name") if isinstance(obj.get("name"), str) else None
        for k, v in obj.items():
            if k in _BOOKKEEPING:
                continue
            flatten_facts(v, f"{prefix} {name or ''} {k}".strip() if name and k != "name" else f"{prefix} {k}".strip(),
                          out, limit)
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:40]):
            flatten_facts(v, prefix, out, limit)
    elif isinstance(obj, (int, float, str, bool)) and str(obj).strip():
        out.append(f"{prefix.replace('_', ' ')}: {obj}")
    return out


class HallucinationChecker(ADAgent):
    """
    Natural Language Inference before global CRAG.

      premise     the tool's JSON output (flattened into facts) + the user's prompt
      hypotheses  each claim (sentence) of the agent's answer
      NLI         a sentence-transformers CrossEncoder (default cross-encoder/nli-MiniLM2-L6-H768) scores every
                  (premise, claim) pair: contradiction / entailment / neutral
      maths       every figure in a claim must be IN the premise or DERIVABLE from it (a*b, a+b, a-b, a/b,
                  a/b*100, unit conversions, rounding) - "₹450,000 for 300 hampers" is entailed by 1500 x 300

    A claim is supported if the NLI model entails it, or it is neutral and all its figures are derivable.
    UNSUPPORTED (-> Human SI, before global CRAG) if any claim is contradicted, or a figure can't be derived.
    Without the model installed the maths check still runs, and the status says "maths only".
    """
    name, group = "hallucination_checker", "CerX"

    def __init__(self, log: ActionLog, embedder=None, model_name: str = "cross-encoder/nli-MiniLM2-L6-H768",
                 enabled: bool = True, cross_encoder=None, contradiction_threshold: float = 0.6,
                 entailment_threshold: float = 0.5, small_number_limit: float = 12, max_claims: int = 12):
        super().__init__(log)
        self.embedder, self.model_name, self.enabled = embedder, model_name, enabled
        self.contradiction_threshold, self.entailment_threshold = contradiction_threshold, entailment_threshold
        self.small_number_limit, self.max_claims = small_number_limit, max_claims
        self._model = cross_encoder
        self._labels: Optional[List[str]] = None
        self._load_error: Optional[str] = None
        self._load_lock = threading.Lock()
        self.counts = {"SUPPORTED": 0, "UNSUPPORTED": 0, "SKIPPED": 0}

    # ------------------------------------------------------------- model
    def model(self):
        if self._model is not None or not self.enabled or self._load_error:
            return self._model
        with self._load_lock:
            if self._model is None and not self._load_error:
                try:
                    from sentence_transformers import CrossEncoder  # type: ignore
                    self._model = CrossEncoder(self.model_name)
                except Exception as exc:  # not installed / no network: keep the maths check
                    self._load_error = f"{type(exc).__name__}: {exc}"[:200]
                    self.act("nli_unavailable", f"NLI model {self.model_name} could not load; running the maths "
                             f"check only ({self._load_error})", "DEGRADED")
        return self._model

    def labels(self) -> List[str]:
        if self._labels is None:
            cfg = getattr(self._model, "config", None) or getattr(getattr(self._model, "model", None), "config", None)
            id2label = getattr(cfg, "id2label", None)
            if isinstance(id2label, dict) and len(id2label) == 3:
                self._labels = [str(id2label[i]).lower() for i in sorted(id2label)]
            else:
                self._labels = list(DEFAULT_NLI_LABELS)
        return self._labels

    # ------------------------------------------------------------- maths
    def _derivable(self, premise_nums: List[float]) -> Tuple[set, List[float]]:
        base = sorted({round(n, 4) for n in premise_nums})[:80]
        exact = set()
        for v in base:
            for x in (v, v / 1000, v * 1000, v / 100, v * 100):
                for d in (0, 1, 2):
                    exact.add(round(x, d))
        derived = []
        for i, a in enumerate(base):
            for b in base[i:]:
                derived += [a * b, a + b, abs(a - b)]
                if b:
                    derived += [a / b, a / b * 100]
                if a:
                    derived += [b / a, b / a * 100]
        return exact, derived

    def _grounded(self, n: float, exact: set, derived: List[float]) -> bool:
        if n <= self.small_number_limit or round(n, 2) in exact or round(n) in exact:
            return True
        tol = max(0.011, abs(n) * 0.005)
        return any(abs(n - d) <= tol for d in derived)

    @staticmethod
    def claims(answer: str) -> List[str]:
        parts = re.split(r"(?<=[.!?])\s+|\n+", answer)
        return [p.strip(" -•*\t") for p in parts if len(p.strip().split()) >= 3]

    def _premise_for(self, claim: str, facts: List[str], prompt: str, k: int = 10) -> str:
        cw = set(re.findall(r"[a-z]+|\d[\d,.]*", claim.lower()))
        ranked = sorted(facts, key=lambda f: -len(cw & set(re.findall(r"[a-z]+|\d[\d,.]*", f.lower()))))
        return ("User request: " + prompt.strip() + " Tool output: " + "; ".join(ranked[:k]) + ".")[:1800]

    # ------------------------------------------------------------- check
    def check(self, prompt: str, task: str, result, intents=None, request_id: str = "-",
              session_id: str = "-") -> Dict[str, Any]:
        data = getattr(result, "data", {}) or {}
        answer = getattr(result, "output", "") or ""
        if data.get("needs") or not answer.strip():
            self.counts["SKIPPED"] += 1
            return {"verdict": "SKIPPED", "reason": "agent asked the user for information"}
        tool_json = {k: v for k, v in data.items() if k not in _BOOKKEEPING}
        facts = flatten_facts(tool_json)
        exact, derived = self._derivable(_numbers(" ".join(facts)) + _numbers(prompt) + _numbers(task))
        claims = self.claims(answer)[: self.max_claims]
        model = self.model()
        probs = None
        if model is not None and claims:
            pairs = [(self._premise_for(c, facts, prompt), c) for c in claims]
            try:
                with self._load_lock:   # one inference at a time (parallel DAG nodes share the model)
                    raw = model.predict(pairs, apply_softmax=True)
                probs = [list(map(float, r)) for r in raw]
            except TypeError:  # older CrossEncoder without apply_softmax
                with self._load_lock:
                    raw = np.asarray(model.predict(pairs), dtype=float)
                e = np.exp(raw - raw.max(axis=1, keepdims=True))
                probs = (e / e.sum(axis=1, keepdims=True)).tolist()
        lab = self.labels() if probs is not None else DEFAULT_NLI_LABELS
        ci, ei = lab.index("contradiction"), lab.index("entailment")
        results, bad = [], []
        for i, c in enumerate(claims):
            ungrounded = [n for n in _numbers(c) if not self._grounded(n, exact, derived)]
            nli = None
            if probs is not None:
                p = probs[i]
                nli = ("contradiction" if p[ci] >= self.contradiction_threshold and p[ci] > p[ei]
                       else "entailment" if p[ei] >= self.entailment_threshold else "neutral")
            ok = nli != "contradiction" and (nli == "entailment" or not ungrounded)
            row = {"claim": c[:120], "nli": nli, "ungrounded": ungrounded[:5], "supported": ok}
            if probs is not None:
                row.update(p_entail=round(probs[i][ei], 3), p_contra=round(probs[i][ci], 3))
            results.append(row)
            if not ok:
                bad.append(row)
        verdict = "UNSUPPORTED" if bad else "SUPPORTED"
        self.counts[verdict] += 1
        out = {"verdict": verdict, "agent_id": getattr(result, "agent_id", ""),
               "backend": f"nli:{self.model_name}" if probs is not None else "maths only",
               "claims": len(claims), "unsupported_claims": bad[:5],
               "entailed": sum(1 for r in results if r["nli"] == "entailment")}
        self.act("entailment_check", f"{out['agent_id']}: {len(claims) - len(bad)}/{len(claims)} claims entailed by "
                 f"the tool output + prompt ({out['backend']}) -> {verdict}", verdict, request_id=request_id,
                 session_id=session_id, **{k: v for k, v in out.items() if k != "verdict"})
        return out

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "verdicts": dict(self.counts), "model": self.model_name,
                "backend": ("nli" if self._model is not None else "maths only"), "load_error": self._load_error}


# ============================================================ 8. TaskPrioritizer
# who needs whose output: (dependency, hard?) - a hard dependency that failed skips the dependant
DEPENDENCIES: Dict[str, List[Tuple[str, bool]]] = {
    "esg_agent": [("gifting_agent", True)],
    "shipping_agent": [("gifting_agent", True)],
    "tax_agent": [("gifting_agent", True), ("shipping_agent", False)],
    "inventory_agent": [("gifting_agent", True)],
    "vendor_agent": [("gifting_agent", True), ("inventory_agent", False)],
    "compliance_agent": [("gifting_agent", True)],
    "greeting_card_agent": [],
    "quotation_agent": [("gifting_agent", True), ("shipping_agent", False), ("tax_agent", False)],
}
PRIORITY = ["csv_agent", "gifting_agent", "inventory_agent", "shipping_agent", "tax_agent", "esg_agent",
            "vendor_agent", "compliance_agent", "greeting_card_agent", "quotation_agent"]


class CycleError(ValueError):
    pass


@dataclass
class Plan:
    nodes: List[str]
    edges: List[Tuple[str, str]]                         # (from, to): `to` waits for `from`
    order: List[str]
    levels: List[List[str]]
    hard_deps: Dict[str, List[str]] = field(default_factory=dict)


class TaskPrioritizer(ADAgent):
    name, group = "task_prioritizer", "CerX"

    def __init__(self, log: ActionLog, deps=None):
        super().__init__(log)
        self.deps = DEPENDENCIES if deps is None else deps
        self.plans = 0

    def build(self, nodes: List[str]) -> Plan:
        nodes = list(dict.fromkeys(nodes))
        edges, hard = [], {}
        for n in nodes:
            for dep, is_hard in self.deps.get(n, []):
                if dep in nodes:
                    edges.append((dep, n))
                    if is_hard:
                        hard.setdefault(n, []).append(dep)
        # Kahn's algorithm, level by level; ties broken by the fixed PRIORITY order
        indeg = {n: 0 for n in nodes}
        for _, b in edges:
            indeg[b] += 1
        rank = {a: i for i, a in enumerate(PRIORITY)}
        ready = sorted([n for n in nodes if indeg[n] == 0], key=lambda n: rank.get(n, 99))
        order, levels = [], []
        while ready:
            levels.append(ready)
            nxt = []
            for n in ready:
                order.append(n)
                for a, b in edges:
                    if a == n:
                        indeg[b] -= 1
                        if indeg[b] == 0:
                            nxt.append(b)
            ready = sorted(nxt, key=lambda n: rank.get(n, 99))
        if len(order) != len(nodes):
            raise CycleError(f"dependency cycle among {[n for n in nodes if n not in order]}")
        return Plan(nodes, edges, order, levels, hard)

    def plan(self, prompt: str, intents) -> Optional[Plan]:
        if intents is None or not intents.multi_task or len(intents.agents) < 2:
            return None
        p = self.build(intents.agents)
        self.plans += 1
        return p

    def record(self, plan: Plan, outcomes: List[Dict[str, Any]], request_id: str = "-", session_id: str = "-",
               execution: Optional[List[Dict[str, Any]]] = None):
        status = {o["agent_id"]: o["status"] for o in outcomes}
        verdict = "DONE" if all(s == "done" for s in status.values()) else "PARTIAL"
        return self.act("dag_executed", f"DAG {' -> '.join(plan.order)}: " + ", ".join(f"{a} {s}" for a, s in status.items()),
                        verdict, request_id=request_id, session_id=session_id, order=plan.order, levels=plan.levels,
                        edges=plan.edges, status=status,
                        parallel_levels=[{"agents": e["agents"], "wall_ms": e["wall_ms"], "sum_ms": e["sum_ms"]}
                                         for e in (execution or []) if e.get("parallel")])

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "plans": self.plans,
                "dependencies": {a: [d for d, _ in ds] for a, ds in self.deps.items()}}


# ------------------------------------------- parallel DAG: fork / merge Journe 2.0
def fork_state(state: Dict[str, Any]) -> Dict[str, Any]:
    """A private deep copy of the conversation state for one parallel DAG node."""
    return copy.deepcopy(state)


def merge_state(main: Dict[str, Any], base: Dict[str, Any], branch: Dict[str, Any]) -> List[str]:
    """Merge what one parallel node wrote (branch vs. the level's base copy) into the live state.
    Facts: new or newer (by ts) wins. Stack: new entries appended in time order, capped at MAX_STACK.
    Other top-level keys (legacy last_hamper / last_esg, ...) the node changed are copied over.
    The caller holds the merge lock. Returns the Journe keys this node contributed."""
    from ..fusion import journe as _journe
    bj = (base.get("journe") or {"facts": {}, "stack": []})
    nj = (branch.get("journe") or {"facts": {}, "stack": []})
    mj = main.setdefault("journe", {"facts": {}, "stack": []})
    changed: List[str] = []
    for key, fact in nj.get("facts", {}).items():
        old = bj.get("facts", {}).get(key)
        if old is not None and old.get("ts") == fact.get("ts"):
            continue                                        # untouched by this node
        cur = mj["facts"].get(key)
        if cur is None or (cur.get("ts") or 0) <= (fact.get("ts") or 0):
            mj["facts"][key] = copy.deepcopy(fact)
            changed.append(key)
    seen = {(e.get("key"), e.get("by"), e.get("ts")) for e in bj.get("stack", [])}
    fresh = [copy.deepcopy(e) for e in nj.get("stack", []) if (e.get("key"), e.get("by"), e.get("ts")) not in seen]
    if fresh:
        mj["stack"].extend(fresh)
        mj["stack"].sort(key=lambda e: e.get("ts") or 0)
        del mj["stack"][:-_journe.MAX_STACK]
    for key, value in branch.items():
        if key == "journe":
            continue
        if key not in base or base[key] != value:
            main[key] = copy.deepcopy(value)
    return sorted(changed)


# ===================================================== 9. CrossAgentCommunicator
class CrossAgentCommunicator(ADAgent):
    """
    Internal API: agent A asks agent B a question and gets B's answer and data back immediately.
    B runs on a scratch COPY of the conversation state (nothing is written to Journe), under its own
    lock and with a signed grant (the Cyber Verse mesh still applies). A tool failure inside B is not
    counted against A's StateReconciler checkpoint.
    """
    name, group = "cross_agent_communicator", "CerX"

    def __init__(self, log: ActionLog, runtime, agent_locks, mesh_getter, lock_timeout_s: float = 30.0):
        super().__init__(log)
        self.runtime, self.locks, self.mesh_getter, self.lock_timeout_s = runtime, agent_locks, mesh_getter, lock_timeout_s
        self.calls = 0
        self._depth = threading.local()

    def ask(self, caller: str, target: str, task: str, state: Optional[Dict[str, Any]] = None,
            request_id: str = "-", session_id: str = "-") -> Dict[str, Any]:
        if caller == target:
            raise ValueError("an agent cannot ask itself")
        depth = getattr(self._depth, "n", 0)
        if depth >= 2:
            return {"ok": False, "error": "cross-agent call depth limit reached", "data": {}}
        agent = self.runtime.get(target)
        if agent is None:
            return {"ok": False, "error": f"unknown agent {target}", "data": {}}
        scratch = copy.deepcopy(state or {})
        mesh = self.mesh_getter()
        sink = TOOL_FAILURES.set(None)
        self._depth.n = depth + 1
        try:
            with self.locks.hold(target, request_id, f"cac:{caller}"), \
                    (mesh.grant(f"agent:{caller}", target, request_id) if mesh is not None else nullcontext()):
                r = agent.run(task, [], scratch)
        finally:
            self._depth.n = depth
            TOOL_FAILURES.reset(sink)
        self.calls += 1
        ok = bool((r.data or {}).get("crag_passed", True)) and not (r.data or {}).get("needs")
        self.act("cross_agent_call", f"{caller} asked {target} directly ({'ok' if ok else 'no verified answer'}); "
                 "nothing written to Journe", "CALL" if ok else "CALL_FAILED", request_id=request_id,
                 session_id=session_id, caller=caller, target=target, task=task[:160])
        return {"ok": ok, "caller": caller, "target": target, "answer": r.output, "data": r.data}

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "calls": self.calls}


# ========================================================= 10. ResultSynthesizer
TITLES = {"gifting_agent": "Hamper", "esg_agent": "ESG impact", "shipping_agent": "Shipping", "tax_agent": "GST",
          "inventory_agent": "Stock", "vendor_agent": "Vendors", "greeting_card_agent": "Greeting cards",
          "compliance_agent": "Compliance", "quotation_agent": "Quotation", "csv_agent": "Employees"}


class ResultSynthesizer(ADAgent):
    name, group = "result_synthesizer", "CerX"

    def __init__(self, log: ActionLog):
        super().__init__(log)
        self.merges = 0

    @staticmethod
    def summary(outcomes: List[Dict[str, Any]]) -> List[str]:
        data: Dict[str, Any] = {}
        for o in outcomes:
            if o["status"] == "done":
                data.update(o.get("data") or {})
        h, s, t = data.get("hamper") or {}, data.get("shipping") or {}, data.get("tax") or {}
        lines = []
        q = int(h.get("quantity") or s.get("quantity") or t.get("quantity") or 0)
        if h.get("total_price") is not None:
            lines.append(f"| Hampers | {q} × ₹{h['total_price']:,.0f} | ₹{h['total_price'] * max(q, 1):,.0f} |")
        if s.get("total") is not None:
            lines.append(f"| Shipping ({s.get('zone', '')}, {s.get('delivery_days', '?')} days) | "
                         f"₹{s.get('per_hamper', 0):,.0f} each | ₹{s['total']:,.0f} |")
        if (t.get("order") or {}).get("gst") is not None:
            lines.append(f"| GST | ₹{t['per_hamper']['gst']:,.2f} each | ₹{t['order']['gst']:,.0f} |")
            lines.append(f"| **Total payable** | | **₹{t['order']['total']:,.0f}** |")
        if lines:
            lines = ["| Line | Rate | Amount |", "|---|---|---|"] + lines
        return lines

    def merge(self, prompt: str, outcomes: List[Dict[str, Any]], request_id: str = "-", session_id: str = "-") -> str:
        done = [o for o in outcomes if o["status"] == "done"]
        parts = [f"Here is everything you asked for, done in order: "
                 f"{' → '.join(TITLES.get(o['agent_id'], o['agent_id']) for o in outcomes)}."]
        for i, o in enumerate(outcomes, 1):
            title = TITLES.get(o["agent_id"], o["agent_id"].replace("_", " ").title())
            if o["status"] == "skipped":
                body = f"_Skipped: it needs the {', '.join(TITLES.get(b, b) for b in o['blocked_by'])} step, which did not succeed._"
            elif o["status"] == "failed":
                body = f"_Not completed:_ {o['answer']}"
            else:
                body = o["answer"].strip()
            parts.append(f"**{i}. {title}**\n{body}")
        table = self.summary(outcomes)
        if table:
            parts.append("**Order summary**\n" + "\n".join(table))
        text = "\n\n".join(parts)
        self.merges += 1
        self.act("results_merged", f"Merged {len(done)} of {len(outcomes)} agent answers into one response",
                 "MERGED", request_id=request_id, session_id=session_id,
                 agents=[o["agent_id"] for o in outcomes], with_order_summary=bool(table))
        return text

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "merges": self.merges}
