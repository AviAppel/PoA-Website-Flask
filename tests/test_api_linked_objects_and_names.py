"""
Tests for the external-integration API (routes/api_routes.py):

- POST /api/change-request translates linked_object fields (e.g. an
  artifact's owner) from a name to the stored id, accepts the field's
  plain-text options ("Unknown", "Lost in <region>"), and rejects unknown
  or ambiguous names instead of storing them verbatim.
- GET /api/names/<data_type> lists names for the allowlisted types only.
- POST /api/create-request files an "Add" request for a new artifact, with
  the same required-field, enum, unique-name and linked-name handling.
"""
import importlib
from unittest.mock import patch, MagicMock

import pytest

# routes/__init__.py re-exports the blueprint under the same name as its
# module, so "import routes.api_routes as api" yields the Blueprint object;
# importlib returns the module itself.
api = importlib.import_module("routes.api_routes")

API_KEY = "test-bot-key"
HEADERS = {"X-API-Key": API_KEY}

ARTIFACT_SCHEMA = {
    "required": ["name", "effect_description"],
    "properties": {
        "equipped": {"bsonType": "boolean"},
        "archived": {"bsonType": "boolean"},
        "creator": {
            "bsonType": "linked_object",
            "noneResult": "Unknown",
            "collections": ["characters"],
            "static": True,
        },
        "name": {"bsonType": "string"},
        "rarity": {"bsonType": "enum", "enum": ["Mundane", "Good", "Great", "Legendary", "Mythical"]},
        "effect_description": {"bsonType": "string"},
        "owner": {
            "bsonType": "linked_object",
            "default_options": ["Unknown"],
            "collections": ["characters"],
        },
        "artifact_slot_usage": {"bsonType": "number", "calculated": True},
    }
}


@pytest.fixture(autouse=True)
def _ensure_routes_registered(flask_app):
    # Same pattern as test_hex_map_tiles_etag.py: app_core's app has no
    # blueprints until register_routes runs (normally done by app.py).
    if "api_routes" not in flask_app.blueprints:
        from app_core import mongo, discord
        from routes import register_routes
        register_routes(flask_app, mongo, discord)


@pytest.fixture
def api_env(flask_app, test_db, monkeypatch):
    # Request hooks outside api_routes also read app_core.mongo; point it at
    # the throwaway test database too.
    from app_core import mongo as real_mongo
    monkeypatch.setattr(real_mongo, "db", test_db)
    monkeypatch.setenv("BOT_API_KEY", API_KEY)
    test_db["players"].insert_one({"id": "111", "name": "Player One"})
    hero_id = test_db["characters"].insert_one({"name": "Hero"}).inserted_id
    test_db["characters"].insert_one({"name": "Twin"})
    test_db["characters"].insert_one({"name": "Twin"})
    test_db["regions"].insert_one({"name": "Frostmarch"})
    artifact_id = test_db["artifacts"].insert_one({
        "name": "Sunblade", "rarity": "Good", "effect_description": "Shines.",
        "owner": "Unknown", "artifact_slot_usage": 2,
    }).inserted_id

    empty = {"properties": {}}
    category_data = {
        "artifacts": {"database": test_db["artifacts"], "schema": ARTIFACT_SCHEMA},
        "characters": {"database": test_db["characters"], "schema": empty},
        "regions": {"database": test_db["regions"], "schema": empty},
        "nations": {"database": test_db["nations"], "schema": empty},
    }
    fake_mongo = MagicMock()
    fake_mongo.db = test_db
    request_change = MagicMock(return_value="change123")
    with patch.object(api, "category_data", category_data), \
         patch.object(api, "mongo", fake_mongo), \
         patch.object(api, "request_change", request_change):
        yield {
            "client": flask_app.test_client(),
            "request_change": request_change,
            "hero_id": hero_id,
            "artifact_id": artifact_id,
        }


def _post(env, new_data):
    return env["client"].post("/api/change-request", headers=HEADERS, json={
        "user": "111", "data_type": "artifacts", "name": "Sunblade",
        "new_data": new_data, "reason": "test",
    }, base_url="https://localhost")


class TestLinkedObjectResolution:
    def test_owner_name_is_stored_as_character_id(self, api_env):
        resp = _post(api_env, {"owner": "Hero"})
        assert resp.status_code == 201, resp.get_json()
        after = api_env["request_change"].call_args.args[4]
        assert after["owner"] == str(api_env["hero_id"])

    def test_owner_id_is_accepted_as_is(self, api_env):
        resp = _post(api_env, {"owner": str(api_env["hero_id"])})
        assert resp.status_code == 201
        assert api_env["request_change"].call_args.args[4]["owner"] == str(api_env["hero_id"])

    @pytest.mark.parametrize("literal", ["Unknown", "Lost in Frostmarch"])
    def test_plain_text_options_are_stored_verbatim(self, api_env, literal):
        resp = _post(api_env, {"owner": literal})
        assert resp.status_code == 201
        assert api_env["request_change"].call_args.args[4]["owner"] == literal

    def test_unknown_name_is_rejected(self, api_env):
        resp = _post(api_env, {"owner": "Nobody"})
        assert resp.status_code == 404
        assert "Nobody" in resp.get_json()["error"]
        api_env["request_change"].assert_not_called()

    def test_lost_in_missing_region_is_rejected(self, api_env):
        resp = _post(api_env, {"owner": "Lost in Atlantis"})
        assert resp.status_code == 404
        api_env["request_change"].assert_not_called()

    def test_ambiguous_name_is_rejected(self, api_env):
        resp = _post(api_env, {"owner": "Twin"})
        assert resp.status_code == 400
        assert "ambiguous" in resp.get_json()["error"]
        api_env["request_change"].assert_not_called()

    def test_non_linked_fields_are_unchanged(self, api_env):
        resp = _post(api_env, {"rarity": "Great", "effect_description": "Shines brighter."})
        assert resp.status_code == 201
        after = api_env["request_change"].call_args.args[4]
        assert after["rarity"] == "Great"
        assert after["effect_description"] == "Shines brighter."
        assert after["owner"] == "Unknown"

    def test_callers_new_data_is_not_mutated_by_resolution(self, api_env):
        # The resolved id must reach request_change without the original
        # name surviving anywhere in after_data.
        resp = _post(api_env, {"owner": "Hero", "rarity": "Great"})
        assert resp.status_code == 201
        after = api_env["request_change"].call_args.args[4]
        assert after["owner"] != "Hero"


class TestNameLists:
    @pytest.mark.parametrize("data_type,expected", [
        ("artifacts", ["Sunblade"]),
        ("characters", ["Hero", "Twin"]),
        ("regions", ["Frostmarch"]),
    ])
    def test_allowlisted_types_list_sorted_unique_names(self, api_env, data_type, expected):
        resp = api_env["client"].get(f"/api/names/{data_type}", headers=HEADERS, base_url="https://localhost")
        assert resp.status_code == 200
        assert resp.get_json() == {"names": expected}

    def test_other_types_are_refused(self, api_env):
        resp = api_env["client"].get("/api/names/nations", headers=HEADERS, base_url="https://localhost")
        assert resp.status_code == 404

    def test_key_is_required(self, api_env):
        resp = api_env["client"].get("/api/names/artifacts", base_url="https://localhost")
        assert resp.status_code == 401


def _create(env, new_data, data_type="artifacts"):
    return env["client"].post("/api/create-request", headers=HEADERS, json={
        "user": "111", "data_type": data_type, "new_data": new_data, "reason": "new one",
    }, base_url="https://localhost")


class TestCreateRequest:
    VALID = {"name": "Moonstone Ring", "rarity": "Great", "effect_description": "Glows."}

    def test_files_an_add_request_with_defaults_and_resolved_links(self, api_env):
        resp = _create(api_env, dict(self.VALID, owner="Hero", creator="Hero"))
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json() == {"change_id": "change123", "status": "Pending"}
        args = api_env["request_change"].call_args.args
        assert args[0] == "artifacts" and args[1] is None and args[2] == "Add" and args[3] == {}
        after = args[4]
        assert after["name"] == "Moonstone Ring"
        assert after["owner"] == str(api_env["hero_id"])
        assert after["creator"] == str(api_env["hero_id"])
        assert after["equipped"] is False and after["archived"] is False
        assert "artifact_slot_usage" not in after  # calculated

    def test_reason_is_passed_through(self, api_env):
        _create(api_env, self.VALID)
        assert api_env["request_change"].call_args.args[5] == "new one"

    @pytest.mark.parametrize("missing", ["name", "effect_description"])
    def test_required_fields_must_be_present(self, api_env, missing):
        data = dict(self.VALID); data[missing] = "  "
        resp = _create(api_env, data)
        assert resp.status_code == 400
        assert missing in resp.get_json()["error"]
        api_env["request_change"].assert_not_called()

    def test_enum_value_is_checked(self, api_env):
        resp = _create(api_env, dict(self.VALID, rarity="Epic"))
        assert resp.status_code == 400
        api_env["request_change"].assert_not_called()

    def test_name_must_be_unique(self, api_env):
        resp = _create(api_env, dict(self.VALID, name=" Sunblade "))
        assert resp.status_code == 409
        api_env["request_change"].assert_not_called()

    def test_calculated_fields_are_refused(self, api_env):
        resp = _create(api_env, dict(self.VALID, artifact_slot_usage=9))
        assert resp.status_code == 400
        api_env["request_change"].assert_not_called()

    def test_unknown_linked_name_is_refused(self, api_env):
        resp = _create(api_env, dict(self.VALID, creator="Nobody"))
        assert resp.status_code == 404
        api_env["request_change"].assert_not_called()

    def test_only_allowlisted_types(self, api_env):
        resp = _create(api_env, {"name": "Newland"}, data_type="nations")
        assert resp.status_code == 400
        api_env["request_change"].assert_not_called()

    def test_unknown_player_is_refused(self, api_env):
        resp = api_env["client"].post("/api/create-request", headers=HEADERS, json={
            "user": "999", "data_type": "artifacts", "new_data": self.VALID,
        }, base_url="https://localhost")
        assert resp.status_code == 404

    def test_key_is_required(self, api_env):
        resp = api_env["client"].post("/api/create-request", json={
            "user": "111", "data_type": "artifacts", "new_data": self.VALID,
        }, base_url="https://localhost")
        assert resp.status_code == 401
