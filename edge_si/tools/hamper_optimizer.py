"""
OR-Tools hamper optimizer (0/1 knapsack) for the Gifting Agent.

    maximize   sum_i x_i * (w_value * value_score_i + w_carbon * carbon_norm_i)
    subject to sum_i x_i * price_i  <= max_budget            (per hamper)
               sum_i x_i * weight_i <= max_weight_g          (optional shipping limit)
               min_items <= sum_i x_i <= max_items
               at most `max_per_category` items per category  (variety)
               x_i = 0 if stock_i < quantity                  (can we fulfil the whole order?)
               x_i = 1 for must_include, 0 for exclude
               x_i = 0 unless product i carries EVERY require_tag and NO exclude_tag
               x_i in {0, 1}

Solved exactly with Google OR-Tools CP-SAT. Money/weights are scaled to
integers (paise / grams) because CP-SAT works on integers.

Note: the solver does NOT filter on the 'eco' tag by itself. Enforcing the
eco policy is the Gifting Agent's CRAG grader's job; this keeps the tool
generic and lets the CRAG loop demonstrably catch and correct bad hampers.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from ortools.sat.python import cp_model

SCALE = 100  # rupees -> paise


def optimize_hamper(
    products: List[Dict[str, Any]],
    max_budget: float,
    max_weight_g: Optional[float] = None,
    min_items: int = 3,
    max_items: int = 6,
    max_per_category: int = 2,
    quantity: int = 1,
    must_include: Optional[List[str]] = None,
    exclude: Optional[List[str]] = None,
    require_tags: Optional[List[str]] = None,
    exclude_tags: Optional[List[str]] = None,
    w_value: float = 1.0,
    w_carbon: float = 1.0,
    time_limit_s: float = 5.0,
) -> Dict[str, Any]:
    must_include, exclude = set(must_include or []), set(exclude or [])
    require, banned = tag_set(require_tags), tag_set(exclude_tags)
    items = [p for p in products if p["id"] not in exclude and tags_allowed(p.get("tags"), require, banned)]
    constraints = {"require_tags": sorted(require), "exclude_tags": sorted(banned)}
    if not items:
        why = f" with tags {constraints}" if (require or banned) else ""
        return {"status": "infeasible", "message": f"no products to choose from{why}", "selected": [], **constraints}

    max_carbon = max((p.get("carbon_saved_g", 0) for p in items), default=0) or 1.0
    model = cp_model.CpModel()
    x = {p["id"]: model.NewBoolVar(p["id"]) for p in items}

    model.Add(sum(int(round(p["price"] * SCALE)) * x[p["id"]] for p in items) <= int(round(max_budget * SCALE)))
    if max_weight_g:
        model.Add(sum(int(p.get("weight_g", 0)) * x[p["id"]] for p in items) <= int(max_weight_g))
    model.Add(sum(x.values()) >= min_items)
    model.Add(sum(x.values()) <= max_items)
    for cat in {p.get("category", "") for p in items}:
        model.Add(sum(x[p["id"]] for p in items if p.get("category", "") == cat) <= max_per_category)
    for p in items:
        if p.get("stock", 10**9) < quantity:
            model.Add(x[p["id"]] == 0)
        if p["id"] in must_include:
            model.Add(x[p["id"]] == 1)

    # objective: value score (0-10) + carbon saved normalised to 0-10, scaled to ints
    def score(p: Dict[str, Any]) -> int:
        return int(round(100 * (w_value * p.get("value_score", 0) + w_carbon * 10 * p.get("carbon_saved_g", 0) / max_carbon)))

    model.Maximize(sum(score(p) * x[p["id"]] for p in items))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_s
    solver.parameters.num_workers = 4
    status = solver.Solve(model)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        cheapest = sorted(p["price"] for p in items)[:min_items]
        tag_note = (f" Only {len(items)} products match the tags {constraints}."
                    if (require or banned) else "")
        return {
            "status": "infeasible",
            "message": (f"No hamper of {min_items}-{max_items} items fits a budget of {max_budget:.0f}. "
                        f"The cheapest {min_items} items cost {sum(cheapest):.0f}.{tag_note} "
                        "Increase the budget, lower min_items, or relax the weight limit."),
            "selected": [],
            "min_feasible_budget": round(sum(cheapest), 2),
            **constraints,
        }

    selected = [p for p in items if solver.Value(x[p["id"]])]
    total = sum(p["price"] for p in selected)
    return {
        "status": "optimal" if status == cp_model.OPTIMAL else "feasible",
        "solver": "OR-Tools CP-SAT",
        "selected": [
            {k: p.get(k) for k in ("id", "name", "category", "price", "weight_g", "carbon_saved_g",
                                   "plastic_saved_g", "value_score", "tags", "image_url")}
            for p in selected
        ],
        "total_price": round(total, 2),
        "budget": max_budget,
        "budget_used_pct": round(100 * total / max_budget, 1) if max_budget else None,
        "total_weight_g": sum(p.get("weight_g", 0) for p in selected),
        "total_carbon_saved_g": round(sum(p.get("carbon_saved_g", 0) for p in selected), 1),
        "total_plastic_saved_g": round(sum(p.get("plastic_saved_g", 0) for p in selected), 1),
        "total_value_score": round(sum(p.get("value_score", 0) for p in selected), 2),
        "quantity": quantity,
        "order_total": round(total * quantity, 2),
        "objective": solver.ObjectiveValue(),
        "solve_ms": round(solver.WallTime() * 1000, 2),
        **constraints,
    }


def tag_set(tags: Optional[List[str]]) -> set:
    return {str(t).strip().lower() for t in (tags or []) if str(t).strip()}


def tags_allowed(product_tags: Optional[List[str]], require: set, banned: set) -> bool:
    """A product qualifies if it has every required tag and none of the excluded ones (case-insensitive)."""
    have = {str(t).lower() for t in (product_tags or [])}
    return require <= have and not (banned & have)
