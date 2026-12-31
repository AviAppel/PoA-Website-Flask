"""
The external-integration API's building endpoints (routes/api_routes.py),
used by the Discord bot's /building command: GET /api/buildings lists every
district and city, POST files a Pending change adding or removing one, with
the resources to spend or refunded in its reason.
"""
import importlib

import pytest

from tests.test_nation_edit_phantom_changes import db  # noqa: F401 (fixture)

api = importlib.import_module("routes.api_routes")
HEADERS = {"X-API-Key": "test-bot-key"}
QUARRY = {"key": "quarry", "display_name": "Quarry", "category": "production", "tier": 1,
          "cost": {"wood": 10, "money": 1500, "iron": 3}}
OUTPOST = {"key": "outpost", "display_name": "Outpost", "category": "government", "tier": 1, "cost": {"stone": 7}}


def _district(id_, key=""):
    return {"_id": id_, "type": "", "def_key": key, "node": "", "upgrades": []}


def _city(id_, type_="", name=""):
    return {"_id": id_, "name": name, "type": type_, "node": "", "wall": ""}


@pytest.fixture
def world(db, flask_app, monkeypatch):  # noqa: F811
    monkeypatch.setenv("BOT_API_KEY", HEADERS["X-API-Key"])
    monkeypatch.setattr(api, "check_district_requirements", lambda *a: True)
    db["district_defs"].insert_many([dict(QUARRY), dict(OUTPOST)])
    db["nations"].insert_one({
        "name": "Avalon", "district_slots": 4, "city_slots": 3,
        "districts": [_district("d1", "outpost"), _district("d2"), _district("d3", "outpost")],
        "cities": [_city("c1", "generic", "Old Town"), _city("c2", "generic", "New Town")],
        "build_cost_reductions": {"district": {"all": 0.2}},
    })
    return db


@pytest.fixture
def send(world, flask_app):
    def _send(action, building, **extra):
        response = flask_app.test_client().post("/api/buildings", headers=HEADERS, base_url="https://localhost", json={
            "user": "1", "nation": "Avalon", "action": action, "building": building, **extra})
        return response.status_code, response.get_json(), world["changes"].find_one()
    return _send


def test_lists_districts_and_cities_with_distinct_names(world, flask_app):
    client = flask_app.test_client()
    assert client.get("/api/buildings", base_url="https://localhost").status_code == 401
    names = client.get("/api/buildings", headers=HEADERS, base_url="https://localhost").get_json()["buildings"]
    assert {"Quarry", "Outpost", "Generic City", "Citadel", "Vandadorian Citadel"} <= set(names)
    assert names == sorted(set(names))


def test_construct_fills_the_empty_slot_and_lists_the_reduced_cost(send):
    status, body, change = send("construct", "quarry")
    assert status == 201 and body["resources"] == {"wood": 8, "money": 1200, "iron": 3}
    assert change["request_reason"] == "Construct Quarry. Resources to spend: 8 Wood, 1,200 Money, 3 Iron."
    assert body["resources_line"] in change["request_reason"] and body["note"] is None
    assert change["status"] == "Pending" and list(change["after_requested_data"]) == ["districts"]
    assert [(d["_id"], d["def_key"]) for d in change["after_requested_data"]["districts"]] == [
        ("d1", "outpost"), ("d2", "quarry"), ("d3", "outpost")]


def test_a_new_building_does_not_take_over_the_old_ones_tile(world, send):
    world["hex_map_tiles"].insert_one({"q": 0, "r": 0, "district": {"id": "d2"}})
    districts = send("construct", "Quarry")[2]["after_requested_data"]["districts"]
    assert [d["def_key"] for d in districts] == ["outpost", "quarry", "outpost"]
    assert districts[1]["_id"] not in ("d1", "d2", "d3")


def test_deconstruct_refunds_a_quarter_of_the_reduced_cost_rounded_up(world, send):
    world["nations"].update_one({}, {"$set": {"districts.1.def_key": "quarry"}})
    status, body, change = send("deconstruct", "Quarry")
    assert status == 201 and body["resources"] == {"wood": 2, "money": 300, "iron": 1}
    assert change["request_reason"] == (
        "Deconstruct Quarry. Resources refunded (25% of the cost): 2 Wood, 300 Money, 1 Iron.")
    assert [d["_id"] for d in change["after_requested_data"]["districts"]] == ["d1", "d3"]


def test_city_is_appended_when_there_is_no_empty_slot(send):
    status, body, change = send("construct", "Generic City")
    cities = change["after_requested_data"]["cities"]
    assert status == 201 and [c["type"] for c in cities] == ["generic"] * 3
    assert body["resources"] == {"wood": 10, "stone": 6, "food": 6}  # only districts are reduced here


@pytest.mark.parametrize("building, left", [("Generic City (New Town)", ["c1"]), ("generic city (old town)", ["c2"])])
def test_one_of_several_cities_is_picked_by_name(send, building, left):
    status, body, change = send("deconstruct", building)
    assert status == 201 and [c["_id"] for c in change["after_requested_data"]["cities"]] == left


def test_one_of_several_districts_is_picked_by_number(send):
    status, body, change = send("deconstruct", "Outpost")
    assert status == 409 and "Outpost (1), Outpost (2)" in body["error"] and change is None
    assert [d["_id"] for d in send("deconstruct", "Outpost (2)")[2]["after_requested_data"]["districts"]] == ["d1", "d2"]


def test_unmet_requirements_are_noted_for_the_moderator(send, monkeypatch):
    monkeypatch.setattr(api, "check_district_requirements", lambda *a: False)
    status, body, change = send("construct", "Quarry")
    assert status == 201 and body["note"] in change["request_reason"]
    assert "requirements for Quarry" in body["note"]


def test_city_requirements(send):
    assert send("construct", "Agropolis")[1]["note"]            # tech not researched
    assert send("construct", "Vandadorian Citadel")[1]["note"]  # only for Vandador
    assert send("construct", "Metropolis")[1]["note"] is None


@pytest.mark.parametrize("args, extra, status", [
    (("construct", "Castle"), {}, 404), (("deconstruct", "Quarry"), {}, 409), (("demolish", "Quarry"), {}, 400),
    (("construct", "Quarry"), {"nation": "Nowhere"}, 404), (("construct", "Quarry"), {"user": "9"}, 404),
    (("construct", " "), {}, 400)])
def test_errors_file_nothing(send, args, extra, status):
    got, body, change = send(*args, **extra)
    assert got == status and body["error"] and change is None


def test_no_free_slot(world, send):
    world["nations"].update_one({}, {"$set": {"district_slots": 2}})
    status, body, change = send("construct", "Quarry")
    assert status == 409 and "2 of 2 used" in body["error"] and change is None
