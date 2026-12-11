"""
Deterministic request parsing (budget, quantity, product ids).

Used two ways:
  * to fill tool arguments the LLM left out
  * as the *source of truth* the CRAG graders check the LLM's arguments against
    (if the LLM says budget=5000 but the user wrote "under 1500 rupees", the
    grader catches it)
"""
from __future__ import annotations

import re
from typing import List, Optional, Tuple

USD_TO_INR = 84.0  # demo conversion rate for "$50 each" style requests

_NUM = r"(\d[\d,]*(?:\.\d+)?)\s*(k)?"
_INR_RE = re.compile(rf"(?:₹|rs\.?|inr)\s*{_NUM}|{_NUM}\s*(?:₹|rs\b|rupees|inr)", re.I)
_USD_RE = re.compile(rf"(?:\$|usd)\s*{_NUM}|{_NUM}\s*(?:\$|usd|dollars)", re.I)
_BUDGET_WORD_RE = re.compile(rf"(?:under|below|within|budget(?: of)?|max(?:imum)?|upto|up to|less than)\s*{_NUM}", re.I)
_QTY_RE = re.compile(r"(\d[\d,]*)\s*(?:x\s*)?(?:eco(?:[- ]?friendly)?\s+|sustainable\s+|green\s+|festive\s+|diwali\s+|welcome\s+|corporate\s+|gift\s+|onboarding\s+)*"
                     r"(?:hampers?|kits?|boxes|gifts?|employees|units|people|pieces|sets?)", re.I)
# "120 Holi gift hampers", "50 New Year gift boxes": any occasion name (up to 8 words) before "gift <noun>"
_QTY_OCCASION_RE = re.compile(r"(\d[\d,]*)\s+(?:[^\s₹$]\S*\s+){1,8}?gift\s+(?:hampers?|kits?|boxes|sets?)\b", re.I)
_PID_RE = re.compile(r"\b([PN]\d{3})\b")


def _num(m_val: Optional[str], k: Optional[str]) -> float:
    v = float(m_val.replace(",", ""))
    return v * 1000 if k else v


def parse_budget_inr(text: str) -> Optional[float]:
    """Per-hamper budget in INR, or None if the user gave none."""
    m = _USD_RE.search(text)
    if m:
        g = m.groups()
        val, k = (g[0], g[1]) if g[0] else (g[2], g[3])
        return round(_num(val, k) * USD_TO_INR, 2)
    m = _INR_RE.search(text)
    if m:
        g = m.groups()
        val, k = (g[0], g[1]) if g[0] else (g[2], g[3])
        return _num(val, k)
    m = _BUDGET_WORD_RE.search(text)
    if m:
        return _num(m.group(1), m.group(2))
    return None


def parse_quantity(text: str) -> Optional[int]:
    found = [m for m in (_QTY_RE.search(text), _QTY_OCCASION_RE.search(text)) if m]
    if not found:
        return None
    m = min(found, key=lambda x: x.start())
    return int(m.group(1).replace(",", ""))


def parse_product_ids(text: str) -> List[str]:
    return _PID_RE.findall(text.upper())


def wants_eco(text: str) -> bool:
    return bool(re.search(r"\b(eco|sustainab|green|plastic[- ]free|organic|carbon)", text, re.I))


# ---------------------------------------------------------------- tag constraints
_LOCAL_RE = re.compile(r"\b(locally[- ]?(made|sourced|produced)|made locally|made in india|local (makers?|artisans?|brands?))\b", re.I)
_HANDMADE_RE = re.compile(r"\b(hand[- ]?made|hand[- ]?crafted)\b", re.I)
_NO_PLASTIC_RE = re.compile(r"\b(plastic[- ]free|no[- ]plastics?|without plastics?|zero[- ]plastics?|"
                            r"avoid(ing)? plastics?|non[- ]plastic)\b", re.I)


def parse_tag_constraints(text: str) -> Tuple[List[str], List[str]]:
    """Catalogue tag rules a request asks for, as (require_tags, exclude_tags):
    "locally made" -> require local, "handmade" -> require handmade, "no plastic" / "plastic-free" -> exclude plastic."""
    require: List[str] = []
    exclude: List[str] = []
    if _LOCAL_RE.search(text):
        require.append("local")
    if _HANDMADE_RE.search(text):
        require.append("handmade")
    if _NO_PLASTIC_RE.search(text):
        exclude.append("plastic")
    return require, exclude
