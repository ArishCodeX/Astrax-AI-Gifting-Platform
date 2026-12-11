"""Headcount pricing: every occasion is priced for the brief's recipients_count, not just Diwali."""
import pytest

from edge_si.api.requests import GiftBrief, brief_to_prompt
from edge_si.tools.parsing import parse_quantity


@pytest.mark.parametrize("occasion", ["Diwali", "Holi", "New Year", "Work Anniversary", "Eid-ul-Fitr",
                                      "Year-end 2026", "Christmas & New Year"])
def test_brief_prompt_parses_headcount_for_any_occasion(occasion):
    prompt = brief_to_prompt(GiftBrief(occasion=occasion, recipients_count=120, budget_per_gift=1500))
    assert parse_quantity(prompt) == 120


@pytest.mark.parametrize("text,expected", [
    ("200 eco hampers under ₹1500 each", 200),
    ("I need 1,200 Holi gift boxes", 1200),
    ("make it greener", None),
    ("hampers under ₹1500", None),
])
def test_parse_quantity_free_text(text, expected):
    assert parse_quantity(text) == expected
