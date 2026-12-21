"""
The modifier editor's Resource list for "Resource Storage Capacity" offers
Money (routes/__init__.py inject_modifier_data), which stores the modifier
as "money_storage_capacity". Money isn't one of the resources in the
resource storage tables, and money_capacity only read the separate "Money
Capacity" modifier, so Resource Storage Capacity (Money) raised nothing.
compute_money_capacity now counts both.
"""
import pytest

from app_core import category_data
from calculations.field_calculations import calculate_all_fields


@pytest.fixture(autouse=True)
def _in_memory_db(flask_app, test_db, monkeypatch):
    """Point every collection the calculation reads at the in-memory test
    database, so no live MongoDB is needed."""
    from app_core import mongo
    monkeypatch.setattr(mongo, "db", test_db)
    for name, entry in category_data.items():
        if isinstance(entry, dict) and "database" in entry:
            monkeypatch.setitem(entry, "database", test_db[name])


def _money_capacity(modifiers):
    nation = {"name": "Test Nation", "modifiers": modifiers, "districts": [], "jobs": {}}
    return calculate_all_fields(nation, category_data["nations"]["schema"], "nation")["money_capacity"]


BASE = category_data["nations"]["schema"]["properties"]["money_capacity"]["base_value"]


def test_base_money_capacity(flask_app):
    assert _money_capacity([]) == BASE


def test_resource_storage_capacity_money_raises_money_capacity(flask_app):
    mods = [{"modifier_type": "resource_storage_capacity", "resource": "money", "value": 2000, "scope": "nation_self"}]
    assert _money_capacity(mods) == BASE + 2000


def test_money_capacity_modifier_still_works_and_stacks(flask_app):
    mods = [
        {"modifier_type": "money_capacity", "value": 1000, "scope": "nation_self"},
        {"modifier_type": "resource_storage_capacity", "resource": "money", "value": 500, "scope": "nation_self"},
    ]
    assert _money_capacity(mods) == BASE + 1500


def test_other_resources_storage_does_not_change_money_capacity(flask_app):
    mods = [{"modifier_type": "resource_storage_capacity", "resource": "wood", "value": 10, "scope": "nation_self"}]
    assert _money_capacity(mods) == BASE
