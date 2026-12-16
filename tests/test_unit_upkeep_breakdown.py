"""
Regression test for a real report: an empire's Prestige Gain breakdown
didn't list the prestige upkeep of its units (e.g. imperial units, 2
prestige each), although the Total included it.

sum_unit_totals (the real totals) counts every upkeep key: resources as
{resource}_consumption, money as negative money_income, prestige as
negative prestige_gain. The breakdown's per-unit lines
(_build_computed_contributions) only covered resources. Both now use
unit_upkeep_totals, so the lines always add up to what the totals count.
"""
from unittest.mock import patch

import calculations.field_calculations as fc

DB_UNITS = {
    "Cavalier": {"display_name": "Imperial Cavalier", "upkeep": {"prestige": 2, "money": 1, "iron": 1}},
    "Spearman": {"display_name": "Spearman", "upkeep": {"food": 1}},
}


def _unit_lines(land_units, details):
    target = {"modifiers": [], "districts": [], "land_units": land_units}
    with patch.object(fc, "load_db_units", return_value=DB_UNITS):
        contribs = fc._build_computed_contributions(
            target, {}, {}, {"land_unit_details": details}, None, {},
        )
        totals = fc.sum_unit_totals(land_units, details)
    return {c.label: c.modifiers for c in contribs if c.source_type == "unit"}, totals


def test_prestige_and_money_upkeep_get_a_line():
    lines, totals = _unit_lines({"Cavalier": 3}, DB_UNITS)
    assert lines["Imperial Cavalier"] == {"prestige_gain": -6, "money_income": -3, "iron_consumption": 3}
    assert totals == {"prestige_gain": -6, "money_income": -3, "iron_consumption": 3}


def test_lines_add_up_to_the_totals():
    # Nation-modified upkeep with fractions, rounded the way the totals round.
    details = {
        "Cavalier": {"upkeep": {"prestige": 1.5, "iron": 0.5}},
        "Spearman": {"upkeep": {"food": 0.75}},
    }
    land_units = {"Cavalier": 3, "Spearman": 5}
    lines, totals = _unit_lines(land_units, details)
    summed = {}
    for mods in lines.values():
        for field, value in mods.items():
            summed[field] = summed.get(field, 0) + value
    assert summed == {k: v for k, v in totals.items() if v}
    assert lines["Imperial Cavalier"]["prestige_gain"] == totals["prestige_gain"]


def test_units_not_in_details_get_no_line():
    lines, totals = _unit_lines({"Cavalier": 2}, {})
    assert lines == {} and totals == {}
