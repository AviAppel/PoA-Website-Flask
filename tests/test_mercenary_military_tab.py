"""
Mercenary company pages have a Military tab in the same format as nation
pages': a summary, active wars, and land/support/naval unit tables with each
unit's stats after the company's own bonuses (renown, districts, modifiers).
"""
import importlib
import re

import pytest
from bson import ObjectId
from flask import g

routes = importlib.import_module("routes.data_item_routes")


def _unit(name, unit_type="Land", **extra):
    return {
        "name": name, "unit_type": unit_type, "unit_class": "Unit", "era": "Classical",
        "attack": 0, "defense": 0, "has_hp": True, "hp": 4, "has_morale": True, "morale": 3,
        "has_damage": True, "damage": 1, "has_retaliation_damage": True, "retaliation_damage": 1,
        "has_speed": True, "speed": 2, "has_recruitment_cost": True, "recruitment_cost": 200,
        "has_upkeep": True, "upkeep": [{"resource": "food", "cost": 1}], **extra,
    }


@pytest.fixture
def db(flask_app, test_db, monkeypatch):
    from app_core import category_data, mongo
    if "data_item_routes" not in flask_app.blueprints:
        from app_core import discord
        from routes import register_routes
        register_routes(flask_app, mongo, discord)
    monkeypatch.setattr(mongo, "db", test_db)
    for name, entry in category_data.items():
        if isinstance(entry, dict) and "database" in entry:
            monkeypatch.setitem(entry, "database", test_db[name])
    test_db["global_modifiers"].insert_one({"name": "global_modifiers", "session_counter": 5})
    test_db["units"].insert_many([
        _unit("Swordsmen", melee=True), _unit("Archers", ranged=True),
        _unit("Healers", support=True), _unit("Galley", "Naval"),
    ])
    return test_db


def _company(db, **fields):
    company = {
        "_id": ObjectId(), "name": "Iron Band", "renown": "Honorable", "size": "Large", "max_units": 4,
        "land_units": ["Swordsmen", "Swordsmen", "Healers", ""], "naval_units": ["Galley"],
        "land_budget": 1350, "land_budget_spent": 600, **fields,
    }
    db["mercenaries"].insert_one(company)
    return company


def _page(flask_app, path="/mercenaries/item/Iron Band", bypass=True):
    data_type, _, name = path.strip("/").split("/")
    with flask_app.test_request_context(path):
        g.user = None
        g.view_access_level = 5 if bypass else 0
        g.is_non_player_admin = bypass
        g.is_non_player_rp_mod = False
        return routes.data_item(data_type, name)


def _row(html, unit):
    """[opening tag, cell texts] of a unit's row in the Military tab."""
    table = html[html.index('id="war-section"'):]
    match = re.search(r"(<tr[^>]*>)\s*<td>" + re.escape(unit) + r"\b(.*?)</tr>", table, re.S)
    cells = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", match.group(2), re.S)]
    return match.group(1), cells


def test_counts_split_support_units_out(db, flask_app):
    _company(db)
    html = _page(flask_app)
    assert 'data-tab="military">Military</button>' in html
    assert "2 land · 1 naval · 1 support units" in html
    assert _row(html, "Swordsmen")[1][0] == "2"
    assert _row(html, "Healers")[1][0] == "1"
    assert "Land Budget: 600 / 1350" in html


def test_stats_include_company_bonuses_with_breakdown(db, flask_app):
    _company(db, districts=["cheap_weapons", "tollerable_conditions", "rage_lessons"])
    html = _page(flask_app)
    # count, atk, def, hp, morale, dmg, retal, range, speed, armor, strength, cost, upkeep
    cells = _row(html, "Swordsmen")[1]
    assert cells[:9] == ["2", "1", "2", "5", "4", "1", "2", "—", "2"]
    assert cells[11:] == ["$200", "food: 1"]
    assert "District: Cheap Weapons" in html and "Renown: Honorable" in html


def test_leader_modifier_and_strategy(db, flask_app):
    company = _company(db)
    db["characters"].insert_one({
        "name": "Captain Vey", "ruling_nation_org": str(company["_id"]), "strategy": 4,
        "modifiers": [{"modifier_type": "unit_hp", "field": "unit_hp", "value": 1, "scope": "character_ruling_mercenary"}],
    })
    html = _page(flask_app)
    assert "Captain Vey (4)" in html
    assert _row(html, "Swordsmen")[1][3] == "5"


def test_unhired_units_are_hidden_behind_the_toggle(db, flask_app):
    _company(db)
    html = _page(flask_app)
    assert "unit-row-zero-count" in _row(html, "Archers")[0]
    assert "unit-row-zero-count" not in _row(html, "Swordsmen")[0]
    assert 'id="toggle-zero-units-btn"' in html


def test_hired_unit_that_no_longer_exists_is_still_listed(db, flask_app):
    _company(db, land_units=["Old Guard"])
    assert _row(_page(flask_app), "Old Guard")[1][0] == "1"


def test_company_without_units(db, flask_app):
    _company(db, land_units=[], naval_units=None)
    assert "0 land · 0 naval · 0 support units" in _page(flask_app)


def test_own_and_patron_wars(db, flask_app):
    patron = db["nations"].insert_one({"name": "Avalon"}).inserted_id
    enemy = db["nations"].insert_one({"name": "Brightwater"}).inserted_id
    company = _company(db, patron=str(patron))
    for war, participant in (("Own War", company["_id"]), ("Patron War", patron)):
        war_id = str(db["wars"].insert_one({"name": war, "session_declared": 2}).inserted_id)
        db["war_links"].insert_many([
            {"war": war_id, "participant": str(participant), "stance": "Attacker"},
            {"war": war_id, "participant": str(enemy), "stance": "Defender"},
        ])
    html = _page(flask_app)
    assert "Own War" in html and "Patron War" in html
    assert html.count("Attacker (via patron)") == 1
    assert "Brightwater (Defender)" in html


def test_locked_below_unit_tier(db, flask_app):
    _company(db, region=str(ObjectId()))  # companies without a region are public
    html = _page(flask_app, bypass=False)
    assert 'data-tab="military">Military</button>' in html
    assert "Requires Tier 4 visibility." in html
    assert "Swordsmen" not in html and 'id="toggle-zero-units-btn"' not in html


def test_other_item_pages_have_no_tabs(db, flask_app):
    db["religions"].insert_one({"name": "Sun Path"})
    assert "tab-bar" not in _page(flask_app, "/religions/item/Sun Path")
