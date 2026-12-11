"""
Fusion swarm: six new specialist agents (10 in total with Gifting, ESG, CSV and Quotation).

Each one runs independently, with its own tool, its own CRAG grader and its own corrective
action, and shares only the Journe 2.0 memory stack:

    task ─► LLM chooses the tool ─► arguments filled from the request + Journe (never invented)
         ─► tool ─► GRADER (re-checks the numbers against the catalog / tables)
                     FAIL ─► corrective action ─► retry once ─► still FAIL ─► honest failure (→ DevOps)
         ─► answer + publish the result to Journe for the next agent
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from ..agents.base import AgentResult
from ..agents.tool_agent import ToolAgent
from ..crag.base import CRAGTrace, Grade
from ..data.products import ProductStore
from ..llm.base import LLMMessage
from ..tools.base import Tool, ToolRegistry
from ..tools.parsing import parse_budget_inr, parse_product_ids, parse_quantity, wants_eco
from . import journe
from .tools import (CARD_MAX_CHARS, GREENWASH, ZONES, calculate_gst, check_compliance, check_stock,
                    estimate_shipping, find_vendors, is_interstate, parse_occasion, parse_zone, write_cards)

MAX_ATTEMPTS = 2


class NeedInfo(Exception):
    def __init__(self, question: str, need: str):
        super().__init__(question)
        self.need = need


class FusionAgent(ToolAgent):
    TOOL = ""
    PUBLISH = ""

    def __init__(self, profile, llm, minimizer, store: Optional[ProductStore] = None, sandbox=None, **deps: Any):
        self.store = store or ProductStore()
        self.sandbox = sandbox
        super().__init__(profile, llm, minimizer, **deps)

    # ---------------------------------------------------- what subclasses define
    def tool_spec(self) -> Tool:  # pragma: no cover
        raise NotImplementedError

    def prepare(self, task: str, args: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Any]:
        """Fill the tool arguments from the request and Journe. Raise NeedInfo to ask the user."""
        return args

    def grade(self, result: Dict[str, Any], args: Dict[str, Any]) -> Grade:  # pragma: no cover
        raise NotImplementedError

    def correct(self, args: Dict[str, Any], result: Dict[str, Any], grade: Grade) -> Tuple[Dict[str, Any], str]:
        return args, "retried with the same arguments"

    def render(self, result: Dict[str, Any], args: Dict[str, Any]) -> str:  # pragma: no cover
        raise NotImplementedError

    def extra_data(self, result: Dict[str, Any]) -> Dict[str, Any]:
        return {}

    # ------------------------------------------------------------- shared helpers
    def build_tools(self) -> ToolRegistry:
        return ToolRegistry([self.tool_spec()])

    def hamper(self, task: str, state: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], int, str]:
        """The hamper to work on: product ids in the request, else the one in Journe (from the Gifting agent)."""
        ids = parse_product_ids(task)
        if ids:
            unknown = [i for i in ids if i not in self.store]
            if unknown:
                raise NeedInfo(f"These product ids are not in the catalog: {unknown}.", "valid_ids")
            self._context_free = parse_quantity(task) is not None
            return [self.store.get(i).to_dict() for i in ids], parse_quantity(task) or 1, "request"
        h = journe.recall(state, "hamper") or {}
        if h.get("selected"):
            # always re-read items from the catalog: Journe holds ids, the catalog holds the truth
            items = [self.store.get(it["id"]).to_dict() for it in h["selected"] if it["id"] in self.store]
            return items, parse_quantity(task) or int(h.get("quantity") or 1), "journe:hamper"
        raise NeedInfo("Which hamper should I work on? Build one with the Gifting agent first, "
                       "or list product ids like 'P002, P004, P006' and the number of hampers.", "hamper")

    def _run(self, task: str, history: List[LLMMessage], state: Dict[str, Any]) -> AgentResult:
        trace = CRAGTrace(self.id)
        self._context_free = False
        _tool, raw = self.choose_tool(task, history)
        args = self.tools.get(self.TOOL).clean_args(raw)
        try:
            args = self.prepare(task, args, state)
        except NeedInfo as q:
            return self._result(str(q), trace, {"needs": q.need})
        trace.record("retrieval", 0, Grade(True), "continue", source=self._source)

        result: Dict[str, Any] = {}
        grade = Grade(False)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            call = self.tools.call(self.TOOL, args)
            result = call.result if call.ok else {"error": call.error}
            grade = self.grade(result, args) if call.ok else Grade(False, [f"tool error: {call.error}"])
            if grade.passed or attempt == MAX_ATTEMPTS:
                trace.record("tool_output", attempt, grade,
                             "return to organizer" if grade.passed else "gave up after max attempts")
                break
            args, action = self.correct(args, result, grade)
            trace.record("tool_output", attempt, grade, f"corrective action: {action}")
        if not grade.passed:
            return self._result(f"{self.profile.name} couldn't produce a verified result: "
                                + "; ".join(grade.reasons), trace, {self.PUBLISH: result, "crag_passed": False})
        text = self.render(result, args)
        journe.publish(state, self.id, self.PUBLISH, result, text.split("\n")[0])
        return self._result(text, trace, {self.PUBLISH: result, "crag_passed": True, **self.extra_data(result)})

    _source = "request"

    def _result(self, text: str, trace: CRAGTrace, data: Dict[str, Any]) -> AgentResult:
        return AgentResult(
            agent_id=self.id, output=text, provider=self.llm.provider, model=self.llm.model,
            prompt_tokens=self.usage["prompt_tokens"], completion_tokens=self.usage["completion_tokens"],
            used_fallback=self.usage["used_fallback"], context_stats=getattr(self, "last_context_stats", {}),
            data={**data, "crag_corrections": trace.corrections, "context_free": self._context_free},
            trace=trace.entries,
        )


# ============================================================== 1. Shipping
class ShippingAgent(FusionAgent):
    TOOL, PUBLISH = "estimate_shipping", "shipping"

    def tool_spec(self) -> Tool:
        return Tool("estimate_shipping", "Courier cost and delivery time for the hampers of an order.",
                    {"zone": {"type": "string", "description": "local | regional | national"},
                     "quantity": {"type": "integer", "description": "number of hampers"}},
                    fn=lambda zone="regional", quantity=1, weight_g=0: estimate_shipping(weight_g, quantity, zone))

    def build_tools(self) -> ToolRegistry:
        t = self.tool_spec()
        t.parameters = {**t.parameters, "weight_g": {"type": "number", "description": "hamper weight (set by the agent)"}}
        return ToolRegistry([t])

    def prepare(self, task, args, state):
        items, qty, self._source = self.hamper(task, state)
        zone = parse_zone(task)
        if zone == "regional" and args.get("zone") in ZONES:   # the text says nothing specific: trust the LLM
            zone = args["zone"]
        self._weight = sum(float(it["weight_g"]) for it in items)
        return {"zone": zone, "quantity": qty, "weight_g": self._weight}

    def grade(self, r, args):
        expect = estimate_shipping(self._weight, args["quantity"], args["zone"])
        checks = {"weight_matches_catalog": abs(r.get("shipped_weight_g", -1) - expect["shipped_weight_g"]) < 0.5,
                  "total_consistent": abs(r.get("total", -1) - r.get("per_hamper", 0) * r.get("quantity", 0)) < 0.05,
                  "positive_cost": r.get("per_hamper", 0) > 0}
        reasons = [f"check failed: {k}" for k, ok in checks.items() if not ok]
        return Grade.from_checks(checks, reasons)

    def correct(self, args, result, grade):
        return {**args, "weight_g": self._weight}, "reset weight from catalog records"

    def render(self, r, args):
        disc = f", {r['bulk_discount_pct']}% bulk discount" if r["bulk_discount_pct"] else ""
        return (f"Shipping ({r['zone']}, {r['delivery_days']} days): ₹{r['per_hamper']:,.0f} per hamper{disc}, "
                f"₹{r['total']:,.0f} for {r['quantity']} hampers ({r['billable_kg']} kg billable each). "
                f"Based on {r['rates']}.")


# =================================================================== 2. Tax
class TaxAgent(FusionAgent):
    TOOL, PUBLISH = "calculate_gst", "tax"

    def tool_spec(self) -> Tool:
        return Tool("calculate_gst", "GST breakdown (CGST/SGST or IGST) for a hamper order, including shipping.",
                    {"interstate": {"type": "boolean", "description": "true if delivered to another state"},
                     "quantity": {"type": "integer", "description": "number of hampers"}},
                    fn=self._tool)

    def _tool(self, interstate=False, quantity=1):
        return calculate_gst(self._items, quantity, self._ship, interstate)

    def prepare(self, task, args, state):
        self._items, qty, self._source = self.hamper(task, state)
        ship = journe.recall(state, "shipping") or {}
        if not ship and self.communicator is not None and re.search(r"\b(incl\w*|with|plus|add|and)\b[^.?!]{0,25}\b(shipping|freight|delivery|courier) (cost|charges?|fees?)?", task, re.I):
            # Dynamic Verse CrossAgentCommunicator: ask the Shipping agent directly (real time, not via Journe)
            live = self.communicator.ask(self.id, "shipping_agent", task, state=state)
            ship = (live.get("data") or {}).get("shipping") or {}
            if ship:
                self._source += "+live:shipping_agent"
        self._ship = float(ship.get("per_hamper") or 0.0)
        return {"interstate": is_interstate(task) or bool(args.get("interstate")), "quantity": qty}

    def grade(self, r, args):
        per = r.get("per_hamper") or {}
        lines = r.get("lines") or []
        expect = sum(round(l["taxable"] * l["rate_pct"] / 100, 2) for l in lines)
        priced = all(abs(l["taxable"] - self.store.get(l["id"]).price) < 0.01 for l in lines if l["id"] != "SHIP")
        checks = {"every_item_taxed": len([l for l in lines if l["id"] != "SHIP"]) == len(self._items),
                  "prices_match_catalog": priced,
                  "tax_adds_up": abs(per.get("gst", -1) - expect) < 0.05,
                  "split_adds_up": abs(per.get("cgst", 0) + per.get("sgst", 0) + per.get("igst", 0) - per.get("gst", -1)) < 0.05}
        return Grade.from_checks(checks, [f"check failed: {k}" for k, ok in checks.items() if not ok])

    def correct(self, args, result, grade):
        self._items = [self.store.get(it["id"]).to_dict() for it in self._items]
        return args, "reloaded prices from the catalog"

    def render(self, r, args):
        p, o = r["per_hamper"], r["order"]
        split = f"IGST ₹{p['igst']:,.2f}" if p["igst"] else f"CGST ₹{p['cgst']:,.2f} + SGST ₹{p['sgst']:,.2f}"
        ship = " (incl. shipping)" if any(l["id"] == "SHIP" for l in r["lines"]) else ""
        return (f"GST per hamper{ship}: taxable ₹{p['taxable']:,.2f}, {split}, total ₹{p['total']:,.2f}. "
                f"Order of {r['quantity']}: ₹{o['taxable']:,.0f} + GST ₹{o['gst']:,.0f} = ₹{o['total']:,.0f}. "
                f"{r['supply']}; {r['rates']}.")


# ============================================================= 3. Inventory
class InventoryAgent(FusionAgent):
    TOOL, PUBLISH = "check_stock", "inventory"

    def tool_spec(self) -> Tool:
        return Tool("check_stock", "Stock check for every item of a hamper, with eco substitutes for shortfalls.",
                    {"quantity": {"type": "integer", "description": "number of hampers"}},
                    fn=lambda quantity=1: check_stock(self._items, [p.to_dict() for p in self.store.all()], quantity))

    def prepare(self, task, args, state):
        self._items, qty, self._source = self.hamper(task, state)
        return {"quantity": qty}

    def grade(self, r, args):
        lines = r.get("lines") or []
        checks = {"every_item_checked": {l["id"] for l in lines} == {it["id"] for it in self._items},
                  "stock_matches_catalog": all(l["stock"] == self.store.get(l["id"]).stock for l in lines),
                  "substitutes_in_stock": all(s["stock"] >= args["quantity"]
                                              for subs in r.get("substitutes", {}).values() for s in subs)}
        return Grade.from_checks(checks, [f"check failed: {k}" for k, ok in checks.items() if not ok])

    def correct(self, args, result, grade):
        self._items = [self.store.get(it["id"]).to_dict() for it in self._items]
        return args, "reloaded stock from the catalog"

    def render(self, r, args):
        if r["all_in_stock"]:
            return f"All {len(r['lines'])} items are in stock for {r['quantity']} hampers."
        out = [f"Short for {r['quantity']} hampers:"]
        for pid, short in r["shortfalls"].items():
            subs = ", ".join(f"{s['name']} ({s['id']}, ₹{s['price']:.0f})" for s in r["substitutes"].get(pid, [])) or "no eco substitute in stock"
            out.append(f"  • {pid}: {short} units short; swap for {subs}")
        return "\n".join(out)

    def extra_data(self, r):
        return {"all_in_stock": r["all_in_stock"]}


# ================================================================ 4. Vendor
class VendorAgent(FusionAgent):
    TOOL, PUBLISH = "find_vendors", "vendors"

    def tool_spec(self) -> Tool:
        return Tool("find_vendors", "Best-rated certified vendors that can supply each product category of a hamper.",
                    {"quantity": {"type": "integer", "description": "number of hampers"}},
                    fn=lambda quantity=1: find_vendors([it["category"] for it in self._items], quantity))

    def prepare(self, task, args, state):
        self._items, qty, self._source = self.hamper(task, state)
        return {"quantity": qty}

    def grade(self, r, args):
        cats = {it["category"] for it in self._items}
        picked = r.get("by_category", {})
        checks = {"every_category_answered": cats == set(picked) | set(r.get("uncovered", [])),
                  "vendors_fit_order": all(v["moq"] <= args["quantity"] <= v["capacity"]
                                           for vs in picked.values() for v in vs)}
        return Grade.from_checks(checks, [f"check failed: {k}" for k, ok in checks.items() if not ok])

    def render(self, r, args):
        out = [f"Vendors for {r['quantity']} hampers (slowest lead time {r['slowest_lead_days']} days):"]
        for cat, vs in r["by_category"].items():
            v = vs[0]
            certs = f", {', '.join(v['certs'])}" if v["certs"] else ""
            out.append(f"  • {cat}: {v['name']}, {v['city']} (rating {v['rating']}, {v['lead_days']} days{certs})")
        if r["uncovered"]:
            out.append(f"  • no listed vendor can supply {r['quantity']} units of: {', '.join(r['uncovered'])}")
        out.append(f"From the {r['directory']}.")
        return "\n".join(out)


# ======================================================== 5. Greeting cards
class GreetingCardAgent(FusionAgent):
    TOOL, PUBLISH = "write_cards", "cards"

    def tool_spec(self) -> Tool:
        return Tool("write_cards", "Greeting card messages for a gifting occasion, with a {first_name} merge field.",
                    {"occasion": {"type": "string", "description": "diwali | welcome | new_year | thank_you | general"},
                     "company": {"type": "string", "description": "sender company name"}},
                    fn=write_cards)

    def prepare(self, task, args, state):
        self._source, self._context_free = "request", True
        occ = parse_occasion(task)
        m = re.search(r"\bfrom ([A-Z][\w&.\- ]{1,40}?)(?:[,.!?]|$| for | to )", task)
        return {"occasion": occ if occ != "general" else args.get("occasion", "general"),
                "company": (m.group(1).strip() if m else args.get("company")) or "our team"}

    def grade(self, r, args):
        cards = r.get("cards") or []
        checks = {"has_cards": bool(cards),
                  "fits_card": all(len(c) <= CARD_MAX_CHARS for c in cards),
                  "has_merge_field": all("{first_name}" in c for c in cards),
                  "no_greenwashing": not any(GREENWASH.search(c) for c in cards)}
        return Grade.from_checks(checks, [f"check failed: {k}" for k, ok in checks.items() if not ok])

    def correct(self, args, result, grade):
        return {**args, "occasion": "general"}, "fell back to the general template"

    def render(self, r, args):
        cards = "\n".join(f"  {i + 1}. {c}" for i, c in enumerate(r["cards"]))
        return f"Card messages for {r['occasion'].replace('_', ' ')} ({r['merge_field']} is filled per employee):\n{cards}"


# ============================================================ 6. Compliance
class ComplianceAgent(FusionAgent):
    TOOL, PUBLISH = "check_compliance", "compliance"

    def tool_spec(self) -> Tool:
        return Tool("check_compliance", "Checks a hamper against the gift policy (value cap, banned items) and "
                    "checks eco / plastic-free marketing claims for greenwashing.",
                    {"claim_text": {"type": "string", "description": "marketing text to check"}},
                    fn=self._tool)

    def _tool(self, claim_text=""):
        return check_compliance(self._items, claim_text, self._eco, self._plastic_free)

    def prepare(self, task, args, state):
        self._items, _qty, self._source = self.hamper(task, state)
        self._eco = wants_eco(task)
        self._plastic_free = bool(re.search(r"plastic[- ]free", task, re.I))
        return {"claim_text": task}

    def grade(self, r, args):
        checks = {"every_item_checked": set(r.get("items_checked", [])) == {it["id"] for it in self._items},
                  "value_matches_catalog": abs(r.get("value_per_recipient", -1)
                                               - sum(self.store.get(it["id"]).price for it in self._items)) < 0.01,
                  "verdict_consistent": (r.get("verdict") == "BLOCKED") == any(f["severity"] == "block" for f in r.get("findings", []))}
        return Grade.from_checks(checks, [f"check failed: {k}" for k, ok in checks.items() if not ok])

    def render(self, r, args):
        if not r["findings"]:
            return f"Compliance CLEAR: ₹{r['value_per_recipient']:,.0f} per recipient, no policy or claim issues ({r['policy']})."
        lines = "\n".join(f"  • [{f['severity']}] {f['detail']}" for f in r["findings"])
        tail = " Sent to the CEO for review." if r["verdict"] == "BLOCKED" else ""
        return f"Compliance {r['verdict']}:\n{lines}\n({r['policy']}){tail}"

    def extra_data(self, r):
        # a policy violation is the system working, not the agent failing: CRAG passes, a human decides
        blocked = r["verdict"] == "BLOCKED"
        return {"needs_human": blocked, "compliance_blocking": blocked}


FUSION_CLASSES = {
    "shipping_agent": ShippingAgent, "tax_agent": TaxAgent, "inventory_agent": InventoryAgent,
    "vendor_agent": VendorAgent, "greeting_card_agent": GreetingCardAgent, "compliance_agent": ComplianceAgent,
}
