"""
Deterministic tools of the six Fusion agents. Pure functions: numbers always come from
tables and the product catalog, never from the LLM.

The rate tables, the vendor directory and the gift policy below are SAMPLE DATA for the
demo. Replace them with your real courier contract, your tax advisor's GST rates, your
vendor list and your company's gift policy before using any figure with a customer.
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional

# ------------------------------------------------------------------ shipping
PACKAGING_G = 150  # recycled kraft box + paper filler per hamper
ZONES = {  # sample courier rates per hamper: base fee, fee per started kg, delivery days
    "local": {"base": 60, "per_kg": 20, "days": "1-2"},
    "regional": {"base": 90, "per_kg": 35, "days": "2-4"},
    "national": {"base": 140, "per_kg": 55, "days": "4-7"},
}
BULK_DISCOUNTS = [(500, 0.18), (100, 0.10)]  # (min hampers, discount)


def parse_zone(text: str) -> str:
    t = text.lower()
    if re.search(r"pan[- ]?india|nationwide|across (india|the country)|national|all over|multiple cities|other states", t):
        return "national"
    if re.search(r"\blocal\b|same city|within (the )?city|in[- ]city", t):
        return "local"
    return "regional"


def estimate_shipping(weight_g: float, quantity: int = 1, zone: str = "regional") -> Dict[str, Any]:
    zone = zone if zone in ZONES else "regional"
    r = ZONES[zone]
    quantity = max(int(quantity), 1)
    shipped_g = float(weight_g) + PACKAGING_G
    kg = max(1, math.ceil(shipped_g / 1000))
    per = r["base"] + r["per_kg"] * kg
    discount = next((d for q, d in BULK_DISCOUNTS if quantity >= q), 0.0)
    per_after = round(per * (1 - discount), 2)
    return {
        "zone": zone, "shipped_weight_g": shipped_g, "billable_kg": kg, "per_hamper": per_after,
        "list_price_per_hamper": per, "bulk_discount_pct": round(discount * 100),
        "quantity": quantity, "total": round(per_after * quantity, 2), "delivery_days": r["days"],
        "rates": "sample courier rates",
    }


# ----------------------------------------------------------------------- tax
GST_RATES = {"food": 5.0}  # sample rates by product category; everything else uses the default
DEFAULT_GST = 18.0
SHIPPING_GST = 18.0


def is_interstate(text: str) -> bool:
    return bool(re.search(r"inter[- ]?state|\bigst\b|another state|other states|out of state|pan[- ]?india|nationwide", text, re.I))


def calculate_gst(items: List[Dict[str, Any]], quantity: int = 1, shipping_per_hamper: float = 0.0,
                  interstate: bool = False) -> Dict[str, Any]:
    quantity = max(int(quantity), 1)
    lines = []
    for it in items:
        rate = GST_RATES.get(it.get("category", ""), DEFAULT_GST)
        lines.append({"id": it["id"], "name": it.get("name", it["id"]), "taxable": float(it["price"]),
                      "rate_pct": rate, "tax": round(float(it["price"]) * rate / 100, 2)})
    if shipping_per_hamper:
        lines.append({"id": "SHIP", "name": "Shipping", "taxable": float(shipping_per_hamper),
                      "rate_pct": SHIPPING_GST, "tax": round(float(shipping_per_hamper) * SHIPPING_GST / 100, 2)})
    taxable = round(sum(l["taxable"] for l in lines), 2)
    tax = round(sum(l["tax"] for l in lines), 2)
    split = {"igst": tax, "cgst": 0.0, "sgst": 0.0} if interstate else \
        {"igst": 0.0, "cgst": round(tax / 2, 2), "sgst": round(tax - round(tax / 2, 2), 2)}
    return {
        "lines": lines, "per_hamper": {"taxable": taxable, "gst": tax, "total": round(taxable + tax, 2), **split},
        "quantity": quantity,
        "order": {"taxable": round(taxable * quantity, 2), "gst": round(tax * quantity, 2),
                  "total": round((taxable + tax) * quantity, 2)},
        "supply": "Inter-state supply (IGST)" if interstate else "Intra-state supply (CGST + SGST)",
        "rates": "sample GST rates, confirm with your tax advisor",
    }


# ----------------------------------------------------------------- inventory
def check_stock(items: List[Dict[str, Any]], catalog: List[Dict[str, Any]], quantity: int = 1) -> Dict[str, Any]:
    quantity = max(int(quantity), 1)
    in_hamper = {it["id"] for it in items}
    lines, substitutes = [], {}
    for it in items:
        short = max(0, quantity - int(it.get("stock", 0)))
        lines.append({"id": it["id"], "name": it["name"], "stock": it.get("stock", 0), "needed": quantity,
                      "shortfall": short, "ok": short == 0})
        if short:
            subs = [p for p in catalog if p["category"] == it["category"] and p["id"] not in in_hamper
                    and "eco" in p.get("tags", []) and p.get("stock", 0) >= quantity]
            subs.sort(key=lambda p: (abs(p["price"] - it["price"]), -p.get("value_score", 0)))
            substitutes[it["id"]] = [{"id": p["id"], "name": p["name"], "price": p["price"], "stock": p["stock"]}
                                     for p in subs[:2]]
    return {"quantity": quantity, "lines": lines, "all_in_stock": all(l["ok"] for l in lines),
            "shortfalls": {l["id"]: l["shortfall"] for l in lines if l["shortfall"]}, "substitutes": substitutes}


# -------------------------------------------------------------------- vendor
VENDORS = [  # sample vendor directory
    {"id": "V01", "name": "GreenLeaf Bamboo Works", "city": "Guwahati", "categories": ["personal care", "drinkware", "tech"],
     "rating": 4.6, "lead_days": 10, "moq": 50, "capacity": 3000, "certs": ["FSC"]},
    {"id": "V02", "name": "Kora Handloom Collective", "city": "Bhagalpur", "categories": ["bags", "apparel"],
     "rating": 4.8, "lead_days": 14, "moq": 100, "capacity": 1500, "certs": ["GOTS", "Fair Trade"]},
    {"id": "V03", "name": "SeedPaper Studio", "city": "Pune", "categories": ["stationery"],
     "rating": 4.5, "lead_days": 7, "moq": 25, "capacity": 5000, "certs": ["FSC Recycled"]},
    {"id": "V04", "name": "Nilgiri Organic Estates", "city": "Coonoor", "categories": ["food"],
     "rating": 4.7, "lead_days": 5, "moq": 100, "capacity": 4000, "certs": ["India Organic", "Fair Trade"]},
    {"id": "V05", "name": "TerraCraft Potters", "city": "Jaipur", "categories": ["home", "kitchen"],
     "rating": 4.3, "lead_days": 12, "moq": 40, "capacity": 1200, "certs": []},
    {"id": "V06", "name": "SteelSip Drinkware", "city": "Ahmedabad", "categories": ["drinkware", "kitchen"],
     "rating": 4.4, "lead_days": 8, "moq": 200, "capacity": 8000, "certs": ["ISO 14001"]},
    {"id": "V07", "name": "Suryansh Solar Gadgets", "city": "Bengaluru", "categories": ["tech"],
     "rating": 4.2, "lead_days": 15, "moq": 100, "capacity": 2000, "certs": ["BEE"]},
    {"id": "V08", "name": "Coastline Coir & Soap Co.", "city": "Alappuzha", "categories": ["home", "personal care"],
     "rating": 4.5, "lead_days": 9, "moq": 60, "capacity": 2500, "certs": ["Coir Board"]},
]


def find_vendors(categories: List[str], quantity: int = 1) -> Dict[str, Any]:
    quantity = max(int(quantity), 1)
    picks, uncovered = {}, []
    for cat in dict.fromkeys(categories):
        fits = [v for v in VENDORS if cat in v["categories"] and v["moq"] <= quantity <= v["capacity"]]
        fits.sort(key=lambda v: (-(v["rating"] + 0.2 * len(v["certs"])), v["lead_days"]))
        if fits:
            picks[cat] = [{k: v[k] for k in ("id", "name", "city", "rating", "lead_days", "moq", "capacity", "certs")}
                          for v in fits[:2]]
        else:
            uncovered.append(cat)
    lead = max((p[0]["lead_days"] for p in picks.values()), default=None)
    return {"quantity": quantity, "by_category": picks, "uncovered": uncovered, "slowest_lead_days": lead,
            "directory": "sample vendor directory"}


# ------------------------------------------------------------ greeting cards
CARD_TEMPLATES = {
    "diwali": ["Dear {first_name}, may this Diwali fill your home with light and your year with growth. "
               "This gift was chosen to be kind to the planet, just like the team behind it. Warm wishes, {company}.",
               "Happy Diwali, {first_name}! Thank you for everything you bring to {company}. "
               "Every item in this box is reusable or plantable, so the celebration lasts beyond the festival."],
    "welcome": ["Welcome aboard, {first_name}! We are so glad you have joined {company}. "
                "Your welcome kit is made from sustainable materials, a small sign of how we like to work.",
                "Hi {first_name}, welcome to {company}. Here is a little something to start your journey, "
                "packed plastic-free and made by local artisans."],
    "new_year": ["Happy New Year, {first_name}! Thank you for being part of {company}'s story. "
                 "Here's to a year of bold ideas and greener choices."],
    "thank_you": ["Thank you, {first_name}. Your work makes a real difference at {company}. "
                  "We hope this eco-friendly gift brings a smile."],
    "general": ["Dear {first_name}, with warm wishes from everyone at {company}. "
                "This gift was put together with care for you and for the planet."],
}
OCCASION_WORDS = {"diwali": r"diwali|deepavali|festive|festival", "welcome": r"welcome|onboard|joiner|new hire|joining",
                  "new_year": r"new year", "thank_you": r"thank|appreciat|gratitude"}
GREENWASH = re.compile(r"carbon[- ]neutral|100% (sustainable|green|eco)|zero[- ]waste|net[- ]zero|climate positive", re.I)
CARD_MAX_CHARS = 300


def parse_occasion(text: str) -> str:
    for occ, pat in OCCASION_WORDS.items():
        if re.search(pat, text, re.I):
            return occ
    return "general"


def write_cards(occasion: str = "general", company: str = "our team") -> Dict[str, Any]:
    occasion = occasion if occasion in CARD_TEMPLATES else "general"
    company = (company or "our team").strip()[:60]
    cards = [t.replace("{company}", company) for t in CARD_TEMPLATES[occasion]]
    return {"occasion": occasion, "company": company, "cards": cards, "merge_field": "{first_name}",
            "max_chars": CARD_MAX_CHARS}


# ---------------------------------------------------------------- compliance
GIFT_POLICY = {  # sample corporate gift policy
    "max_value_per_recipient": 5000,
    "banned_tags": ["alcohol", "tobacco", "cash", "voucher"],
    "eco_claim_requires_eco_tag": True,
}


def check_compliance(items: List[Dict[str, Any]], claim_text: str = "", eco_claimed: bool = False,
                     plastic_free_claimed: bool = False) -> Dict[str, Any]:
    findings: List[Dict[str, Any]] = []
    value = round(sum(float(it["price"]) for it in items), 2)
    cap = GIFT_POLICY["max_value_per_recipient"]
    if value > cap:
        findings.append({"rule": "gift_value_cap", "severity": "block",
                         "detail": f"₹{value:,.0f} per recipient exceeds the ₹{cap:,} gift policy limit"})
    for it in items:
        tags = set(it.get("tags", []))
        banned = tags & set(GIFT_POLICY["banned_tags"])
        if banned:
            findings.append({"rule": "banned_item", "severity": "block", "item": it["id"],
                             "detail": f"{it['name']} is a banned gift type: {sorted(banned)}"})
        if eco_claimed and "eco" not in tags:
            findings.append({"rule": "eco_claim", "severity": "block", "item": it["id"],
                             "detail": f"hamper is sold as eco-friendly but {it['name']} has no eco tag"})
        if plastic_free_claimed and ("plastic" in tags or it.get("category") == "tech"):
            findings.append({"rule": "plastic_free_claim", "severity": "warn", "item": it["id"],
                             "detail": f"'plastic-free' claim: {it['name']} may contain plastic"})
    for m in GREENWASH.finditer(claim_text or ""):
        findings.append({"rule": "greenwashing", "severity": "warn",
                         "detail": f"'{m.group(0)}' is an absolute claim; back it with a certificate or remove it"})
    blocking = [f for f in findings if f["severity"] == "block"]
    return {"verdict": "BLOCKED" if blocking else ("WARN" if findings else "CLEAR"), "findings": findings,
            "items_checked": [it["id"] for it in items], "value_per_recipient": value,
            "policy": "sample corporate gift policy"}
