"""
Tests for GET /api/election (routes/api_routes.py, helpers/election_helpers.py),
used by the Discord bot's /election: two random candidates to rule a nation.
It must never change the database.
"""
import importlib
from collections import Counter

import pytest
from bson import ObjectId

importlib.import_module("routes.api_routes")

API_KEY = "test-bot-key"
ATTRIBUTES = {"Rulership", "Cunning", "Charisma", "Prowess", "Magic", "Strategy"}


@pytest.fixture
def db(flask_app, test_db, monkeypatch):
    from app_core import category_data, discord, mongo
    if "api_routes" not in flask_app.blueprints:
        from routes import register_routes
        register_routes(flask_app, mongo, discord)
    monkeypatch.setenv("BOT_API_KEY", API_KEY)
    monkeypatch.setattr(mongo, "db", test_db)
    for name, entry in category_data.items():
        if isinstance(entry, dict) and "database" in entry:
            monkeypatch.setitem(entry, "database", test_db[name])
    return test_db


def _get(flask_app, key=API_KEY, **query):
    return flask_app.test_client().get("/api/election", query_string=query, headers={"X-API-Key": key})


def _candidates(flask_app, nation="Avalon"):
    return _get(flask_app, nation=nation).get_json()["candidates"]


def _nation(db, name, pops):
    """A nation whose pops are (race, culture, religion) names."""
    nation = str(db["nations"].insert_one({"name": name}).inserted_id)
    for values in pops:
        pop = {"nation": nation}
        for field, collection, value in zip(("race", "culture", "religion"), ("races", "cultures", "religions"), values):
            doc = db[collection].find_one({"name": value})
            pop[field] = str(doc["_id"] if doc else db[collection].insert_one({"name": value}).inserted_id)
        db["pops"].insert_one(pop)
    return nation


def test_needs_api_key(db, flask_app):
    assert _get(flask_app, key="wrong", nation="Avalon").status_code in (401, 403)


def test_attributes_follow_the_ruler_type(db, flask_app):
    from helpers.tick_helpers import RULER_TYPE_STATS
    _nation(db, "Avalon", [("Elf", "Coastal", "Sun Path")] * 2)
    types = Counter()
    for _ in range(150):
        candidates = _candidates(flask_app)
        assert len(candidates) == 2
        for c in candidates:
            types[c["ruler_type"]] += 1
            fixed = RULER_TYPE_STATS[c["ruler_type"]]
            assert c["strengths"][0] == fixed["strength"].title()
            assert c["weaknesses"][0] == fixed["weakness"].title()
            rolled = c["strengths"] + c["weaknesses"]
            assert len(rolled) == 4 and len(set(rolled)) == 4 and set(rolled) <= ATTRIBUTES
    assert set(types) == set(RULER_TYPE_STATS)


def test_one_tier_2_and_one_tier_1_positive_title(db, flask_app):
    from app_core import json_data
    positive = {
        (t["display_name"], t["tier"]) for t in json_data["positive_titles"].values() if t["type"] == "positive"
    }
    _nation(db, "Avalon", [("Elf", "Coastal", "Sun Path")])
    seen = set()
    for _ in range(50):
        for c in _candidates(flask_app):
            assert [t["tier"] for t in c["titles"]] == [2, 1]
            for title in c["titles"]:
                assert (title["name"], title["tier"]) in positive
                seen.add(title["name"])
    assert len(seen) > 20


def test_candidates_are_different_pops_of_that_nation(db, flask_app):
    _nation(db, "Avalon & Co", [("Elf", "Coastal", "Sun Path"), ("Dwarf", "Hill", "Ash Cult")])
    _nation(db, "Other", [("Orc", "Steppe", "Sky")] * 5)
    for _ in range(10):
        pops = {(c["race"], c["culture"], c["religion"]) for c in _candidates(flask_app, "Avalon & Co")}
        assert pops == {("Elf", "Coastal", "Sun Path"), ("Dwarf", "Hill", "Ash Cult")}


def test_small_nations(db, flask_app):
    _nation(db, "Small", [("Elf", "Coastal", "Sun Path")])
    _nation(db, "Empty", [])
    assert [c["race"] for c in _candidates(flask_app, "Small")] == ["Elf", "Elf"]
    assert _candidates(flask_app, "Empty") == []


def test_missing_and_deleted_values_are_null(db, flask_app):
    nation = _nation(db, "Avalon", [])
    db["pops"].insert_one({"nation": nation, "race": str(ObjectId()), "culture": "not an id"})
    c = _candidates(flask_app)[0]
    assert (c["race"], c["culture"], c["religion"]) == (None, None, None)


def test_nothing_is_saved(db, flask_app):
    _nation(db, "Avalon", [("Elf", "Coastal", "Sun Path")] * 3)

    def snapshot():
        contents = {n: sorted(map(repr, db[n].find())) for n in db.list_collection_names()}
        return {n: docs for n, docs in contents.items() if docs}

    before = snapshot()
    assert before["pops"]
    for _ in range(5):
        assert _get(flask_app, nation="Avalon").status_code == 200
    assert snapshot() == before


def test_errors(db, flask_app):
    assert _get(flask_app).status_code == 400
    resp = _get(flask_app, nation="Nowhere")
    assert resp.status_code == 404 and "Nowhere" in resp.get_json()["error"]
