"""
No character attribute cap goes above 10, whatever raises it, and so neither
does the attribute itself.
"""
import pytest
from bson import ObjectId

from app_core import category_data
from calculations.compute_functions import compute_stat_cap

STATS = ["rulership", "cunning", "charisma", "prowess", "magic", "strategy"]


@pytest.mark.parametrize("stat", STATS)
@pytest.mark.parametrize("target, modifiers, expected", [
    ({}, {}, 4),
    ({}, {"stat_cap": 5}, 9),
    ({}, {"stat_cap": 6}, 10),
    ({}, {"stat_cap": 20}, 10),
    ({"strengths": STATS}, {"stat_cap": 4, "stat_cap_bonus_for_strength": 3}, 10),
    ({"weaknesses": STATS}, {"stat_cap": 7}, 9),   # the limit applies after the penalty
    ({"weaknesses": STATS}, {"stat_cap": 9}, 10),
])
def test_cap_is_at_most_10(stat, target, modifiers, expected):
    assert compute_stat_cap(f"{stat}_cap", target, 4, {}, modifiers) == expected


def test_specific_cap_modifier_is_limited_too():
    assert compute_stat_cap("magic_cap", {}, 4, {}, {"magic_cap": 12}) == 10


@pytest.mark.parametrize("cap_bonus, cap, uncapped", [(3, 7, None), (6, 10, None), (9, 10, 13)])
def test_character_page_values_and_breakdown(flask_app, test_db, monkeypatch, cap_bonus, cap, uncapped):
    from app_core import mongo
    from calculations.field_calculations import calculate_all_fields
    monkeypatch.setattr(mongo, "db", test_db)
    for name, entry in category_data.items():
        if isinstance(entry, dict) and "database" in entry:
            monkeypatch.setitem(entry, "database", test_db[name])
    character = {
        "_id": ObjectId(), "name": "Odirile", "strengths": [], "weaknesses": [], "age": 1,
        "modifiers": [
            {"modifier_type": "attribute_cap", "attribute": "magic", "value": cap_bonus, "scaling": "flat"},
            {"modifier_type": "attribute", "attribute": "magic", "value": 30, "scaling": "flat"},
        ],
    }
    values, breakdowns = calculate_all_fields(
        character, category_data["characters"]["schema"], "character", return_breakdowns=True)
    assert (values["magic_cap"], values["magic"], values["cunning_cap"]) == (cap, cap, 4)
    lines = {e["label"]: e["value"] for e in breakdowns["magic_cap"]}
    assert lines["Total"] == cap
    assert lines.get("Uncapped Total") == uncapped
