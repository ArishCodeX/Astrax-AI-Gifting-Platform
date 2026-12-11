"""
ESG Agent with its own CRAG loop.

    task ──► LLM chooses tool ──► RETRIEVE the hamper:
                                     1. product ids named in the request (P002, P004 ...)
                                     2. else the hamper the Gifting Agent built earlier in this session
                                     3. else ask the user
           ──► grade retrieval: every id exists in the catalog?  FAIL → corrective: drop unknown ids
           ──► calculate_esg tool (data always taken from the catalog, never from the LLM)
           ──► GRADER: totals re-computed independently and must match; no negative values;
                       at least one item must carry real ESG data
               FAIL → corrective: recompute from catalog records / flag items without ESG data
           ──► ESG impact summary + certificate data + CRAG trace
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..crag.base import CRAGTrace, Grade
from ..data.products import ProductStore
from ..llm.base import LLMMessage
from ..tools.base import Tool, ToolRegistry
from ..tools.esg_calculator import calculate_esg
from ..tools.parsing import parse_product_ids, parse_quantity
from ..fusion import journe
from .base import AgentResult
from .tool_agent import ToolAgent

MAX_ATTEMPTS = 2


class ESGAgent(ToolAgent):
    def __init__(self, profile, llm, minimizer, store: Optional[ProductStore] = None, sandbox=None, **deps: Any):
        self.store = store or ProductStore()
        self.sandbox = sandbox
        self._items: List[Dict[str, Any]] = []
        super().__init__(profile, llm, minimizer, **deps)

    def build_tools(self) -> ToolRegistry:
        return ToolRegistry([
            Tool(
                name="calculate_esg",
                description="Total carbon and plastic saved by the items of a hamper, per hamper and for the "
                            "whole order, with plain-language equivalents for an ESG certificate.",
                parameters={
                    "quantity": {"type": "integer", "description": "number of hampers in the order"},
                    "product_ids": {"type": "array", "description": "ids of items in the hamper (optional; "
                                    "defaults to the hamper built earlier in this conversation)"},
                },
                fn=self._esg_tool,
            )
        ])

    def _esg_tool(self, quantity: int = 1, product_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        items = self._items
        if product_ids:
            items = [self.store.get(i).to_dict() for i in product_ids if i in self.store]
        if self.sandbox is not None:
            keep = ("id", "name", "carbon_saved_g", "plastic_saved_g")
            return self.sandbox.run("calculate_esg", {"items": [{k: it[k] for k in keep} for it in items],
                                                      "quantity": quantity})
        return calculate_esg(items, quantity)

    # ---------------------------------------------------------------- grader
    def grade(self, result: Dict[str, Any], ids: List[str]) -> Grade:
        checks: Dict[str, bool] = {}
        reasons: List[str] = []
        lines = result.get("items") or []
        checks["has_items"] = bool(lines)
        if not lines:
            reasons.append("no items to evaluate")
        # independent recomputation from the catalog (source of truth)
        true_c = sum(self.store.get(l["id"]).carbon_saved_g for l in lines if l["id"] in self.store)
        true_p = sum(self.store.get(l["id"]).plastic_saved_g for l in lines if l["id"] in self.store)
        per = result.get("per_hamper") or {}
        checks["totals_match_catalog"] = (abs(per.get("carbon_saved_g", -1) - true_c) < 0.5
                                          and abs(per.get("plastic_saved_g", -1) - true_p) < 0.5)
        if not checks["totals_match_catalog"]:
            reasons.append(f"totals {per} do not match catalog values (carbon {true_c} g, plastic {true_p} g)")
        checks["non_negative"] = all(l["carbon_saved_g"] >= 0 and l["plastic_saved_g"] >= 0 for l in lines)
        if not checks["non_negative"]:
            reasons.append("negative savings reported")
        no_data = [l["id"] for l in lines if l["carbon_saved_g"] == 0 and l["plastic_saved_g"] == 0]
        checks["has_esg_data"] = len(no_data) < len(lines) if lines else False
        if lines and not checks["has_esg_data"]:
            reasons.append(f"none of the items has ESG data: {no_data}")
        return Grade.from_checks(checks, reasons)

    # -------------------------------------------------------------------- run
    def _run(self, task: str, history: List[LLMMessage], state: Dict[str, Any]) -> AgentResult:
        trace = CRAGTrace(self.id)
        tool, args = self.choose_tool(task, history)
        args = self.tools.get("calculate_esg").clean_args(args)

        # ---- R: retrieve the hamper
        ids = parse_product_ids(task) or [str(i).upper() for i in args.get("product_ids", [])]
        hamper = state.get("last_hamper") or {}
        source = "request"
        if not ids and hamper.get("selected"):
            ids, source = [it["id"] for it in hamper["selected"]], "session_hamper"
        if not ids:
            return self._result("Which hamper should I evaluate? Build one first, or list product ids "
                                "like 'P002, P004, P006'.", trace, {"needs": "hamper"})
        unknown = [i for i in ids if i not in self.store]
        rgrade = Grade.from_checks({"ids_in_catalog": not unknown},
                                   [f"unknown product ids (possible hallucination): {unknown}"] if unknown else [])
        ids = [i for i in ids if i in self.store]
        trace.record("retrieval", 0, rgrade, f"dropped {unknown}" if unknown else "continue", source=source)
        if not ids:
            return self._result(f"None of these products exist in the catalog: {unknown}.", trace, {"needs": "hamper"})

        self._items = [self.store.get(i).to_dict() for i in ids]
        self._context_free = source == "request" and parse_quantity(task) is not None
        quantity = parse_quantity(task) or int(args.get("quantity") or hamper.get("quantity") or 1)
        call_args = {"quantity": quantity, "product_ids": ids}

        result: Dict[str, Any] = {}
        grade = Grade(False)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            call = self.tools.call("calculate_esg", call_args)
            result = call.result if call.ok else {"error": call.error}
            grade = self.grade(result, ids)
            if grade.passed or attempt == MAX_ATTEMPTS:
                trace.record("tool_output", attempt, grade,
                             "return to organizer" if grade.passed else "gave up after max attempts")
                break
            # corrective action: rebuild items strictly from catalog records and retry
            self._items = [self.store.get(i).to_dict() for i in ids]
            trace.record("tool_output", attempt, grade, "corrective action: reloaded items from catalog and recomputed")

        if not grade.passed:
            return self._result("I couldn't produce a verified ESG report: " + "; ".join(grade.reasons),
                                trace, {"esg": result, "crag_passed": False})
        journe.publish(state, self.id, "esg", result, f"{result['total']['carbon_saved_kg']} kg CO2e saved")
        t, eq = result["total"], result["equivalents_approx"]
        text = (
            f"ESG impact for {quantity} hamper(s) (formula {result['formula_version']}):\n"
            f"  • CO₂ saved: {t['carbon_saved_kg']:,} kg (≈ {eq['car_km_avoided']:,} car-km avoided, "
            f"≈ {eq['tree_years_of_absorption']:,} tree-years of absorption)\n"
            f"  • Plastic avoided: {t['plastic_saved_kg']:,} kg (≈ {eq['plastic_bottles_avoided']:,} PET bottles)\n"
            "Equivalents are approximations."
        )
        return self._result(text, trace, {"esg": result, "crag_passed": True})

    def _result(self, text: str, trace: CRAGTrace, data: Dict[str, Any]) -> AgentResult:
        return AgentResult(
            agent_id=self.id, output=text, provider=self.llm.provider, model=self.llm.model,
            prompt_tokens=self.usage["prompt_tokens"], completion_tokens=self.usage["completion_tokens"],
            used_fallback=self.usage["used_fallback"], context_stats=getattr(self, "last_context_stats", {}),
            data={**data, "crag_corrections": trace.corrections,
                  "context_free": getattr(self, "_context_free", False)}, trace=trace.entries,
        )
