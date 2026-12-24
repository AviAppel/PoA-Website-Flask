"""
The mercenaries table shows each company's land and naval budget and unit
strength instead of its patron, hiding what the company's own page would hide.
"""
import importlib
import re

import pytest
from bson import ObjectId
from flask import g

from calculations.field_calculations import calculate_unit_strength
from helpers.mercenary_military_helpers import build_mercenary_military
from helpers.visibility_helpers import get_item_visibility, get_mercenary_list_visibility

routes = importlib.import_module("routes.data_item_routes")
HEADERS = ["Name", "Region", "Size", "Used/Total Land Budget", "Total Land Strength",
           "Used/Total Naval Budget", "Total Naval Strength"]


def _unit(name, unit_type="Land", **extra):
    return {
        "name": name, "unit_type": unit_type, "unit_class": "Unit", "era": "Classical",
        "has_hp": True, "hp": 4, "has_morale": True, "morale": 3, "has_damage": True, "damage": 1, **extra,
    }


@pytest.fixture
def db(flask_app, test_db, monkeypatch):
    from app_core import category_data, discord, mongo
    if "data_item_routes" not in flask_app.blueprints:
        from routes import register_routes
        register_routes(flask_app, mongo, discord)
    monkeypatch.setattr(mongo, "db", test_db)
    for name, entry in category_data.items():
        if isinstance(entry, dict) and "database" in entry:
            monkeypatch.setitem(entry, "database", test_db[name])
    test_db.units.insert_many([
        _unit("Swordsmen", melee=True), _unit("Archers", ranged=True, has_range=True, minimum_range=1, maximum_range=4),
        _unit("Healers", support=True), _unit("Galley", "Naval", damage=3),
    ])
    return test_db


def _company(db, name="Iron Band", **fields):
    company = {
        "_id": ObjectId(), "name": name, "size": "Large", "renown": "Honorable", "patron": str(ObjectId()),
        "land_units": ["Swordsmen", "Swordsmen", "Healers", "", "Deleted Unit"], "naval_units": ["Galley"],
        "land_budget": 1350, "land_budget_spent": 600, "naval_budget": 500, "naval_budget_spent": 200, **fields,
    }
    db.mercenaries.insert_one(company)
    return company


def _login(user=None, admin=False, rp_mod=False):
    g.user = user
    g.view_access_level = 0
    g.is_non_player_admin = admin
    g.is_non_player_rp_mod = False
    g.is_rp_mod = rp_mod


def _table(flask_app, query="", **login):
    """(headers, {company: cells after the name})"""
    with flask_app.test_request_context("/mercenaries" + query):
        _login(**login)
        html = routes.data_list("mercenaries")
    table = html[html.index('<table class="info-table">'):]
    text = lambda tag: [re.sub(r"<[^>]+>", "", cell).strip()
                        for cell in re.findall(rf"<{tag}\b[^>]*>(.*?)</{tag}>", table, re.S)]
    cells = text("td")
    rows = [cells[i:i + len(HEADERS)] for i in range(0, len(cells), len(HEADERS))]
    return text("th"), {row[0]: row[1:] for row in rows}


def _strength(company, schema, *kinds):
    """Total from the company's Military tab data."""
    military = build_mercenary_military(company, schema)
    return sum(
        count * calculate_unit_strength(unit["effective_stats"], unit["melee"], unit["cavalry"],
                                        unit["ranged"], unit["is_support"])
        for kind in kinds for key, count in military[kind]["counts"].items()
        if (unit := military[kind]["details"][key]).get("effective_stats"))


def test_columns_and_values(db, flask_app):
    from app_core import category_data
    plain = _company(db)
    # each company's own bonuses count, and aren't shared through the cache
    strong = _company(db, "Strong Band", districts=["tollerable_conditions", "rage_lessons"])
    db.characters.insert_one({
        "name": "Vey", "ruling_nation_org": str(strong["_id"]),
        "modifiers": [{"modifier_type": "unit_hp", "field": "unit_hp", "value": 1, "scope": "character_ruling_mercenary"}],
    })
    _company(db, "Empty Band", land_units=[], naval_units=None, land_budget=None, land_budget_spent=None)

    headers, rows = _table(flask_app, admin=True)
    assert headers == HEADERS
    with flask_app.test_request_context("/"):
        schema = category_data["mercenaries"]["schema"]
        expected = {c["name"]: (_strength(c, schema, "land", "support"), _strength(c, schema, "naval"))
                    for c in (plain, strong)}
    assert expected["Strong Band"][0] > expected["Iron Band"][0] > 0
    for name, (land, naval) in expected.items():
        assert rows[name][2:] == ["600 / 1350", str(land), "200 / 500", str(naval)]
    assert rows["Empty Band"][2:] == ["0 / 0", "0", "200 / 500", "0"]


@pytest.fixture
def viewer(db):
    """A player whose nation is in `region`, with companies at each visibility tier."""
    region, elsewhere = str(ObjectId()), str(ObjectId())
    player = db.players.insert_one({"id": "7", "name": "Viewer"}).inserted_id
    nation = db.nations.insert_one({"name": "Home", "region": region}).inserted_id
    db.characters.insert_one({"name": "King", "player": str(player), "ruling_nation_org": str(nation)})
    own = _company(db, "Own", region=elsewhere)
    db.characters.insert_one({"name": "Boss", "player": str(player), "ruling_nation_org": str(own["_id"])})
    hide = lambda value: [{"type": "defensive", "value": value}]
    _company(db, "Near", region=region)
    _company(db, "Guarded", region=region, visibility_modifiers=hide(-2))
    _company(db, "Secret", region=region, visibility_modifiers=hide(-3))
    _company(db, "Far", region=elsewhere)
    _company(db, "Roaming")
    return {"id": "7", "name": "Viewer"}


def test_hides_what_the_company_page_hides(viewer, flask_app):
    _, rows = _table(flask_app, user=viewer)
    hidden = {name: [cell == "Hidden" for cell in cells[2:]] for name, cells in rows.items()}
    nothing, strengths, everything = [False] * 4, [False, True, False, True], [True] * 4
    assert hidden == {"Own": nothing, "Near": nothing, "Roaming": nothing,
                      "Guarded": strengths, "Secret": everything, "Far": everything}


def test_logged_out_sees_only_companies_without_a_region(viewer, flask_app):
    _, rows = _table(flask_app)
    assert [name for name, cells in rows.items() if "Hidden" not in cells] == ["Roaming"]


@pytest.mark.parametrize("login", [
    {}, {"user": "viewer"}, {"user": "viewer", "rp_mod": True}, {"user": "admin"}, {"user": "viewer", "admin": True}])
@pytest.mark.parametrize("query", ["", "?bypass_visibility=1"])
def test_same_visibility_as_the_company_page(viewer, db, flask_app, login, query):
    login = dict(login)
    if "user" in login:
        login["user"] = {**viewer, "is_admin": login["user"] == "admin"}
    companies = list(db.mercenaries.find())
    with flask_app.test_request_context("/mercenaries" + query):
        _login(**login)
        tiers, bypassed = get_mercenary_list_visibility(
            companies, user=g.user, is_non_player_admin=g.is_non_player_admin)
        for company in companies:
            tier, _ = get_item_visibility("mercenaries", company, user=g.user, view_access_level=0,
                                          is_non_player_admin=g.is_non_player_admin)
            assert tiers[company["_id"]] == tier, company["name"]
    used_bypass = bool(query) and (login.get("rp_mod") or (login.get("user") or {}).get("is_admin", False))
    assert bypassed == bool(login.get("admin") or used_bypass)
    assert db.admin_visibility_logs.count_documents({}) == (1 if used_bypass else 0)


def test_other_lists_have_no_extra_columns(db, flask_app):
    db.merchants.insert_one({"name": "Traders"})
    with flask_app.test_request_context("/merchants"):
        _login(admin=True)
        html = routes.data_list("merchants")
    assert "Traders" in html and "Budget" not in html and "Visibility:" not in html
