"""
Gifting Agent with its own CRAG loop.

    task ──► LLM chooses tool + args ──► RETRIEVE candidate products (catalog)
                                            │
                                  grade retrieval (enough eco items?)
                                            │ FAIL → corrective: widen retrieval
                                            ▼
            ┌──────────► optimize_hamper (OR-Tools CP-SAT knapsack)
            │                               │
            │                         GRADER checks:
            │                           • solver found a hamper
            │                           • every product id exists in the catalog (no hallucination)
            │                           • every product carries the 'eco' tag
            │                           • every product meets the request's tag rules
            │                             ("locally made" -> local, "no plastic" -> no plastic tag)
            │                           • total price ≤ the budget the USER asked for
            │                           • stock covers the order quantity
            │                               │
            │   FAIL: CORRECTIVE ACTION ◄───┤
            │   re-prompt the LLM with the grader's reasons, merge its fixed args,
            │   then enforce guardrails (exclude bad items, clamp budget, relax min_items)
            └───────────────────────────────┘
                                            │ PASS
                                            ▼
                         grounded summary + hamper JSON + CRAG trace
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from ..crag.base import CRAGTrace, Grade
from ..data.products import ProductStore
from ..llm.base import LLMError, LLMMessage
from ..tools.base import Tool, ToolRegistry
from ..tools.hamper_optimizer import optimize_hamper
from ..tools.parsing import parse_budget_inr, parse_quantity, parse_tag_constraints, wants_eco
from ..fusion import journe
from .base import AgentResult
from .tool_agent import ToolAgent

MAX_ATTEMPTS = 3


class GiftingAgent(ToolAgent):
    def __init__(self, profile, llm, minimizer, store: Optional[ProductStore] = None, sandbox=None, **deps: Any):
        self.store = store or ProductStore()
        self.sandbox = sandbox  # Part 5: OR-Tools runs in an isolated worker process
        self._candidates = []
        self._tag_rules: tuple = ([], [])        # (require_tags, exclude_tags) of the current run
        super().__init__(profile, llm, minimizer, **deps)

    def build_tools(self) -> ToolRegistry:
        return ToolRegistry([
            Tool(
                name="optimize_hamper",
                description="Pick the best hamper from the product catalog with an OR-Tools knapsack solver "
                            "(maximises value and carbon saved within a per-hamper budget in INR).",
                parameters={
                    "max_budget": {"type": "number", "description": "per-hamper budget in INR", "required": True},
                    "quantity": {"type": "integer", "description": "number of hampers"},
                    "eco_only": {"type": "boolean", "description": "only consider eco-tagged products"},
                    "min_items": {"type": "integer"},
                    "max_items": {"type": "integer"},
                    "max_weight_g": {"type": "number"},
                    "must_include": {"type": "array", "description": "product ids"},
                    "exclude": {"type": "array", "description": "product ids"},
                    "require_tags": {"type": "array", "description": "every item must carry these tags, e.g. local"},
                    "exclude_tags": {"type": "array", "description": "no item may carry these tags, e.g. plastic"},
                },
                fn=self._optimize_tool,
            )
        ])

    # The tool the LLM "sees". Products come from retrieval, not from the LLM (it never types prices).
    def _optimize_tool(self, max_budget: float, quantity: int = 1, eco_only: bool = False, min_items: int = 3,
                       max_items: int = 6, max_weight_g: Optional[float] = None,
                       must_include: Optional[List[str]] = None, exclude: Optional[List[str]] = None,
                       require_tags: Optional[List[str]] = None,
                       exclude_tags: Optional[List[str]] = None) -> Dict[str, Any]:
        products = [p.to_dict() for p in self._candidates if (p.is_eco or not eco_only)]
        kwargs = dict(products=products, max_budget=max_budget, max_weight_g=max_weight_g, min_items=min_items,
                      max_items=max_items, max_per_category=2, quantity=quantity,
                      must_include=[i for i in (must_include or []) if i in self.store],
                      exclude=[str(i)[:32] for i in (exclude or [])],
                      require_tags=[str(t)[:40] for t in (require_tags or [])][:20],
                      exclude_tags=[str(t)[:40] for t in (exclude_tags or [])][:20])
        if self.sandbox is not None:
            return self.sandbox.run("optimize_hamper", kwargs)
        return optimize_hamper(**kwargs)

    # ---------------------------------------------------------------- grader
    def grade(self, result: Dict[str, Any], user_budget: Optional[float], quantity: int) -> Grade:
        reasons: List[str] = []
        checks: Dict[str, bool] = {}
        selected = result.get("selected") or []
        checks["solver_found_hamper"] = result.get("status") in ("optimal", "feasible") and bool(selected)
        if not checks["solver_found_hamper"]:
            reasons.append(f"solver: {result.get('message') or result.get('error') or 'no hamper returned'}")
        unknown = [it["id"] for it in selected if it["id"] not in self.store]
        checks["products_exist"] = not unknown
        if unknown:
            reasons.append(f"hallucinated product ids not in catalog: {unknown}")
        non_eco = [it["id"] for it in selected if it["id"] in self.store and not self.store.get(it["id"]).is_eco]
        checks["all_eco"] = not non_eco
        if non_eco:
            names = [self.store.get(i).name for i in non_eco]
            reasons.append(f"products without 'eco' tag: {non_eco} ({', '.join(names)})")
        # recompute the price from the catalog: never trust a number the tool/LLM reported
        true_total = sum(self.store.get(it["id"]).price for it in selected if it["id"] in self.store)
        if user_budget is not None:
            checks["within_budget"] = true_total <= user_budget + 1e-6
            if not checks["within_budget"]:
                reasons.append(f"total ₹{true_total:.0f} exceeds the requested budget ₹{user_budget:.0f}")
        require, banned = ({t.lower() for t in self._tag_rules[0]}, {t.lower() for t in self._tag_rules[1]})
        if require or banned:
            off = [it["id"] for it in selected if it["id"] in self.store
                   and not (require <= {t.lower() for t in self.store.get(it["id"]).tags}
                            and not banned & {t.lower() for t in self.store.get(it["id"]).tags})]
            checks["tags_ok"] = not off
            if off:
                reasons.append(f"products break the tag rules (need {sorted(require)}, "
                               f"exclude {sorted(banned)}): {off}")
        low_stock = [it["id"] for it in selected if it["id"] in self.store and self.store.get(it["id"]).stock < quantity]
        checks["stock_ok"] = not low_stock
        if low_stock:
            reasons.append(f"not enough stock for {quantity} hampers: {low_stock}")
        return Grade.from_checks(checks, reasons)

    # ------------------------------------------------------- corrective action
    def corrective_action(self, task: str, args: Dict[str, Any], result: Dict[str, Any], grade: Grade,
                          user_budget: Optional[float]) -> (Dict[str, Any], str):
        """Re-prompt the LLM with the grader's feedback, then enforce hard guardrails on its answer."""
        feedback = (
            f"Your previous call optimize_hamper({json.dumps(args)}) produced a hamper that FAILED review:\n- "
            + "\n- ".join(grade.reasons)
            + "\nReturn a corrected tool call."
        )
        _, llm_args = self.choose_tool(task, [], extra=feedback + "\n")
        new_args = {**args, **self.tools.get("optimize_hamper").clean_args(llm_args)}
        actions = ["re-prompted agent LLM with grader feedback"]

        selected_ids = [it["id"] for it in result.get("selected") or []]
        bad = [i for i in selected_ids if i not in self.store or not self.store.get(i).is_eco]
        if bad:
            new_args["exclude"] = sorted(set(new_args.get("exclude") or []) | set(bad))
            actions.append(f"excluded {bad}")
        if not new_args.get("eco_only"):
            new_args["eco_only"] = True  # the grader always requires eco items, so the retry must too
            actions.append("forced eco_only")
        if user_budget is not None and float(new_args.get("max_budget", user_budget)) > user_budget:
            new_args["max_budget"] = user_budget
            actions.append(f"clamped budget to user's ₹{user_budget:.0f}")
        if not grade.checks.get("solver_found_hamper", True):
            new_args["min_items"] = max(1, int(new_args.get("min_items", 3)) - 1)
            actions.append(f"relaxed min_items to {new_args['min_items']}")
        req_tags, ex_tags = self._tag_rules
        if req_tags or ex_tags:
            new_args["require_tags"] = sorted(set(new_args.get("require_tags") or []) | set(req_tags))
            new_args["exclude_tags"] = sorted(set(new_args.get("exclude_tags") or []) | set(ex_tags))
        low = [i for i in selected_ids if i in self.store and self.store.get(i).stock < int(new_args.get("quantity", 1))]
        if low:
            new_args["exclude"] = sorted(set(new_args.get("exclude") or []) | set(low))
            actions.append(f"excluded low-stock {low}")
        return new_args, "; ".join(actions)

    # -------------------------------------------------------------------- run
    def _run(self, task: str, history: List[LLMMessage], state: Dict[str, Any]) -> AgentResult:
        trace = CRAGTrace(self.id)
        prev = state.get("last_hamper") or {}
        # follow-ups ("swap the bottle", "make it greener") reuse the budget/quantity of this session's last hamper
        user_budget = parse_budget_inr(task) or prev.get("budget")
        quantity = parse_quantity(task) or prev.get("quantity") or 1
        # Part 6: an answer that did not borrow anything from the session may be shared via the response cache
        self._context_free = parse_budget_inr(task) is not None and (parse_quantity(task) is not None or not prev)

        tool, args = self.choose_tool(task, history)
        args = self.tools.get("optimize_hamper").clean_args(args)
        args.setdefault("max_budget", user_budget)
        args.setdefault("quantity", quantity)
        args.setdefault("eco_only", wants_eco(task))
        # tag rules from the request ("locally made", "no plastic"); a follow-up that names none keeps the
        # session's previous rules. They are guardrails: merged into whatever the LLM chose, never dropped.
        req_tags, ex_tags = parse_tag_constraints(task)
        if not (req_tags or ex_tags):
            req_tags, ex_tags = list(prev.get("require_tags") or []), list(prev.get("exclude_tags") or [])
        self._tag_rules = (req_tags, ex_tags)
        if req_tags or ex_tags:
            args["require_tags"] = sorted(set(args.get("require_tags") or []) | set(req_tags))
            args["exclude_tags"] = sorted(set(args.get("exclude_tags") or []) | set(ex_tags))
        if self.in_safe_mode():
            # Part 7 safe mode: guardrails up-front instead of waiting for CRAG to catch the failure
            args["eco_only"] = True
            if user_budget is not None:
                args["max_budget"] = min(float(args.get("max_budget") or user_budget), user_budget)
            args.pop("must_include", None)
        if args.get("max_budget") is None:
            return self._result("What budget per hamper should I work with? For example: "
                                "'200 hampers under ₹1500 each'.", trace, {"needs": "budget"})

        # ---- R: retrieve candidates, grade the retrieval, correct if too thin
        self._candidates = self.store.retrieve(task, k=16, eco_only=False)
        if req_tags or ex_tags:
            # tag-filtered requests: judge retrieval on the products that can actually be chosen
            from ..tools.hamper_optimizer import tag_set, tags_allowed
            rq, bn = tag_set(req_tags), tag_set(ex_tags)
            eco_count = sum(p.is_eco and tags_allowed(p.tags, rq, bn) for p in self._candidates)
        else:
            eco_count = sum(p.is_eco for p in self._candidates)
        rgrade = Grade.from_checks({"enough_eco_candidates": eco_count >= 4},
                                   [] if eco_count >= 4 else [f"only {eco_count} eco products retrieved"])
        if not rgrade.passed:
            self._candidates = self.store.all()
        trace.record("retrieval", 0, rgrade, "widened retrieval to full catalog" if not rgrade.passed else "continue",
                     candidates=len(self._candidates))

        # ---- tool call + grade + correct
        result: Dict[str, Any] = {}
        grade = Grade(False)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            call = self.tools.call("optimize_hamper", args)
            result = call.result if call.ok else {"status": "error", "error": call.error}
            grade = self.grade(result, user_budget, int(args.get("quantity", 1)))
            if grade.passed:
                trace.record("tool_output", attempt, grade, "return to organizer", tool_args=dict(call.args))
                break
            if attempt == MAX_ATTEMPTS:
                trace.record("tool_output", attempt, grade, "gave up after max attempts", tool_args=dict(call.args))
                break
            args, action = self.corrective_action(task, args, result, grade, user_budget)
            trace.record("tool_output", attempt, grade, f"corrective action: {action}", tool_args=dict(call.args))

        if not grade.passed:
            msg = ("I couldn't build a hamper that passes all checks: " + "; ".join(grade.reasons)
                   + ". Try a higher budget or fewer constraints.")
            return self._result(msg, trace, {"hamper": result, "crag_passed": False})

        journe.publish(state, self.id, "hamper", result, f"hamper of {len(result['selected'])} items, ₹{result['total_price']:.0f} each")
        return self._result(self._summary(result), trace, {"hamper": result, "crag_passed": True})

    def _summary(self, r: Dict[str, Any]) -> str:
        items = "\n".join(f"  • {it['name']} — ₹{it['price']:.0f}" for it in r["selected"])
        rules = [{"local": "locally made", "handmade": "handmade"}.get(t, t) for t in r.get("require_tags") or []]
        rules += ["no " + t for t in r.get("exclude_tags") or []]
        matches = f"Every item is {', '.join(rules)}.\n" if rules else ""
        return (
            f"Optimal eco hamper ({r['solver']}, {r['status']}):\n{items}\n{matches}"
            f"Per hamper: ₹{r['total_price']:.0f} of ₹{r['budget']:.0f} ({r['budget_used_pct']}% of budget), "
            f"{r['total_carbon_saved_g'] / 1000:.2f} kg CO₂ saved.\n"
            f"Order of {r['quantity']}: ₹{r['order_total']:,.0f}."
        )

    def _result(self, text: str, trace: CRAGTrace, data: Dict[str, Any]) -> AgentResult:
        return AgentResult(
            agent_id=self.id, output=text, provider=self.llm.provider, model=self.llm.model,
            prompt_tokens=self.usage["prompt_tokens"], completion_tokens=self.usage["completion_tokens"],
            used_fallback=self.usage["used_fallback"], context_stats=getattr(self, "last_context_stats", {}),
            data={**data, "crag_corrections": trace.corrections,
                  "context_free": getattr(self, "_context_free", False)}, trace=trace.entries,
        )
