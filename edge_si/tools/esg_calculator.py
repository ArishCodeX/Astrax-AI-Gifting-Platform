"""
ESG calculator tool for the ESG Agent.

Totals carbon and plastic saved for a hamper (per hamper and for the whole
order) and adds plain-language equivalents for the certificate. The formula
version is returned with every result so a client can later prove which
method produced a number in a quarterly ESG report.

Equivalence factors are rounded public ballpark figures, labelled as
approximations in the output.
"""
from __future__ import annotations

from typing import Any, Dict, List

FORMULA_VERSION = "esg-v1.0"
CAR_G_CO2_PER_KM = 120.0        # average petrol car, grams CO2 per km (approx.)
TREE_G_CO2_PER_YEAR = 21_000.0  # one mature tree absorbs ~21 kg CO2 per year (approx.)
PLASTIC_BOTTLE_G = 10.0         # a 500 ml PET bottle weighs ~10 g (approx.)


def calculate_esg(items: List[Dict[str, Any]], quantity: int = 1) -> Dict[str, Any]:
    quantity = max(int(quantity), 1)
    lines = []
    for it in items:
        lines.append({
            "id": it["id"],
            "name": it.get("name", it["id"]),
            "carbon_saved_g": float(it.get("carbon_saved_g", 0) or 0),
            "plastic_saved_g": float(it.get("plastic_saved_g", 0) or 0),
        })
    carbon_per = sum(l["carbon_saved_g"] for l in lines)
    plastic_per = sum(l["plastic_saved_g"] for l in lines)
    carbon_total = carbon_per * quantity
    plastic_total = plastic_per * quantity
    return {
        "formula_version": FORMULA_VERSION,
        "quantity": quantity,
        "items": lines,
        "per_hamper": {"carbon_saved_g": round(carbon_per, 1), "plastic_saved_g": round(plastic_per, 1)},
        "total": {
            "carbon_saved_kg": round(carbon_total / 1000, 2),
            "plastic_saved_kg": round(plastic_total / 1000, 2),
        },
        "equivalents_approx": {
            "car_km_avoided": round(carbon_total / CAR_G_CO2_PER_KM, 1),
            "tree_years_of_absorption": round(carbon_total / TREE_G_CO2_PER_YEAR, 1),
            "plastic_bottles_avoided": int(plastic_total // PLASTIC_BOTTLE_G),
        },
    }
