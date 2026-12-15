"""
Regression tests for a real report (2026-12-15): unit buffs with the
"All Units" unit_category did nothing. Their field_template builds
"all_unit_{stat}" (e.g. "all_unit_defense"), but _get_unit_stat_prefixes
only ever gave units "unit", never "all_unit", so the buff matched no
unit at all (found on a Brewery upgrade). "all_unit" is now a prefix of
every unit.

The editors' unit_category dropdown (routes/__init__.py
all_unit_categories) also offered Infantry/Archer/Siege/Ruler, which match
no unit, and lacked Melee/Ranged, which districts use; since the editors
only keep a saved category that's in the list, re-saving those districts
would have cleared it. The list now holds exactly the working categories.
"""
import re

from calculations.field_calculations import _apply_unit_stat_modifiers, _get_unit_stat_prefixes

BASE = {"attack": 0, "defense": 0, "hp": 8, "morale": 3, "damage": 2,
        "retaliation_damage": None, "range": None, "speed": 2, "armor": 1}
NO_ROLES = {"melee": False, "ranged": False, "cavalry": False}

# (unit_type_str, is_support, roles) for each kind of unit
UNIT_SHAPES = {
    "land melee": ("Land", False, {**NO_ROLES, "melee": True}),
    "land ranged": ("Land", False, {**NO_ROLES, "ranged": True}),
    "land cavalry": ("Land", False, {**NO_ROLES, "cavalry": True}),
    "naval": ("Naval", False, {**NO_ROLES, "melee": True}),
    "support": ("Land", True, NO_ROLES),
}


def _defense_after(shape, modifiers):
    unit_type, is_support, roles = UNIT_SHAPES[shape]
    effective, breakdown = _apply_unit_stat_modifiers(
        dict(BASE), unit_type, is_support, False, roles, "Test Unit",
        [{"label": "Forge", "modifiers": modifiers}],
    )
    return effective["defense"], breakdown.get("defense", [])


def test_all_units_buff_reaches_every_kind_of_unit_once():
    for shape in UNIT_SHAPES:
        defense, lines = _defense_after(shape, {"all_unit_defense": 1})
        assert defense == 1, shape
        assert lines == [{"label": "Forge", "value": 1}], shape


def test_land_buff_still_skips_naval_and_support_units():
    assert _defense_after("land melee", {"land_unit_defense": 1})[0] == 1
    assert _defense_after("naval", {"land_unit_defense": 1})[0] == 0
    assert _defense_after("support", {"land_unit_defense": 1})[0] == 0


def test_naval_buff_reaches_naval_units():
    assert _defense_after("naval", {"naval_unit_defense": 1})[0] == 1
    assert _defense_after("land melee", {"naval_unit_defense": 1})[0] == 0


def test_all_and_bare_unit_buffs_from_one_source_both_count():
    assert _defense_after("naval", {"all_unit_defense": 1, "unit_defense": 1})[0] == 2


def _dropdown_category_keys():
    source = open("routes/__init__.py", encoding="utf-8").read()
    block = source.split("all_unit_categories = [", 1)[1].split("]", 1)[0]
    return re.findall(r'"key": "([a-z_]+)"', block)


def test_every_dropdown_category_reaches_some_unit():
    keys = _dropdown_category_keys()
    assert {"all", "land", "naval", "support", "melee", "ranged", "cavalry"} <= set(keys)
    prefixes = set()
    for unit_type, is_support, roles in UNIT_SHAPES.values():
        for magical in (False, True):
            prefixes |= set(_get_unit_stat_prefixes(unit_type, is_support, magical, roles, "Test Unit"))
    dead = [k for k in keys if f"{k}_unit" not in prefixes]
    assert dead == [], f"categories no unit accepts: {dead}"
