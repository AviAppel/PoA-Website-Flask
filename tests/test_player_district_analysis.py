"""
Tests for /player_district_analysis (routes/admin_tool_routes.py): it must
count every district of player nations, not only imperial ones.
"""
import re

import pytest


@pytest.fixture
def db(flask_app, test_db, monkeypatch):
    from app_core import category_data, discord, mongo
    if "admin_tool_routes" not in flask_app.blueprints:
        from routes import register_routes
        register_routes(flask_app, mongo, discord)
    monkeypatch.setattr(mongo, "db", test_db)
    monkeypatch.setitem(category_data["nations"], "database", test_db["nations"])
    test_db.district_categories.insert_one({"key": "production", "display_name": "Production"})
    test_db.district_defs.insert_many([
        {"key": "mine", "display_name": "Mine", "category": "production", "tier": 1,
         "synergies": [{"requirement": ["iron", "stone"], "modifiers": []}]},
        {"key": "forge", "display_name": "Forge", "category": "production", "tier": 2,
         "synergies": [{"requirement": ["any"], "modifiers": []}]},
    ])
    return test_db


def _nation(db, name="Avalon", **fields):
    db.nations.insert_one({"name": name, "has_player": True, **fields})


def _tile(db, owner, node, district_id=None):
    tile = {"owner": owner, "node": {"resource_type": node}}
    if district_id:
        tile["district"] = {"id": district_id}
    db.hex_map_tiles.insert_one(tile)


def _count(flask_app, db):
    from routes.admin_tool_routes import _count_player_districts
    with flask_app.test_request_context():
        districts, categories = _count_player_districts(list(db.nations.find({"has_player": True})))
    return {d["label"]: d for d in districts}, {c["label"]: c for c in categories}


def _split(stats):
    return stats["active"], stats["inactive"]


def test_regular_and_imperial_districts_are_counted(db, flask_app):
    _nation(db, districts=[{"_id": "a", "def_key": "mine"}, {"_id": "b", "def_key": "forge"}],
            empire=True, imperial_district={"type": "bazaar", "node": "iron"})
    _nation(db, "Brim", districts=[{"_id": "c", "def_key": "mine"}])
    districts, categories = _count(flask_app, db)
    assert {k: d["total"] for k, d in districts.items()} == {"Mine": 2, "Forge": 1, "Bazaar": 1}
    assert {k: c["total"] for k, c in categories.items()} == {"Production": 3, "Imperial": 1}
    assert categories["Production"]["tier_pct"] == {1: 66.7, 2: 33.3, 3: 0.0}
    assert _split(districts["Bazaar"]) == (1, 0)


def test_node_comes_from_the_map_tile(db, flask_app):
    _nation(db, districts=[
        {"_id": "a", "def_key": "mine", "node": ""},
        {"_id": "b", "def_key": "mine", "node": "iron"},
        {"_id": "c", "def_key": "mine", "node": ""},
    ])
    _tile(db, "Avalon", "iron", "a")
    _tile(db, "Avalon", "wood", "b")  # stale node on the nation, wrong one on the map
    _tile(db, "Avalon", "iron")       # not under a district
    assert _split(_count(flask_app, db)[0]["Mine"]) == (1, 2)


def test_nomads_use_any_node_in_territory(db, flask_app):
    _nation(db, is_nomadic=True, districts=[{"_id": "a", "def_key": "mine"}])
    _tile(db, "Avalon", "iron")
    assert _split(_count(flask_app, db)[0]["Mine"]) == (1, 0)


def test_unsupported_district_has_no_synergy(db, flask_app):
    _nation(db, districts=[{"_id": "a", "def_key": "forge", "node": "iron"}])
    assert _split(_count(flask_app, db)[0]["Forge"]) == (0, 1)


def test_district_without_a_definition_is_still_counted(db, flask_app):
    _nation(db, districts=[{"_id": "a", "def_key": "deleted_one"}, {"type": "old_farm"}, {}])
    districts, categories = _count(flask_app, db)
    assert set(districts) == {"deleted_one", "old_farm"}
    assert categories["Unknown"]["total"] == 2


@pytest.mark.parametrize("with_nations", [True, False])
def test_page_renders(db, flask_app, with_nations):
    from flask import g
    from routes.admin_tool_routes import player_district_analysis
    if with_nations:
        _nation(db, districts=[{"_id": "a", "def_key": "mine"}])
        db.nations.insert_one({"name": "AI", "districts": [{"_id": "z", "def_key": "forge"}]})
    with flask_app.test_request_context("/player_district_analysis"):
        g.user = {"id": "1", "is_admin": True}
        html = player_district_analysis()
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
    if with_nations:
        assert "Total Districts: 1 " in text
        assert "Mine Production 1 1 0 1 0.0%" in text
        assert "Forge" not in text
    else:
        assert "No player nations found." in text
