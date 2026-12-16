"""
Tests for the research endpoints of the external-integration API
(routes/api_routes.py), used by the Discord bot's /research command:

- GET /api/research/for-user/<id> lists, for each nation the user rules,
  its research budget and the techs it can research now.
- POST /api/research files a Pending change setting how many research
  points a nation invests in one tech this session, like the tech tree's
  "Investing" box on the nation's own page.
"""
import importlib
from unittest.mock import patch, MagicMock

import pytest

api = importlib.import_module("routes.api_routes")

API_KEY = "test-bot-key"
HEADERS = {"X-API-Key": API_KEY}


@pytest.fixture(autouse=True)
def _ensure_routes_registered(flask_app):
    if "api_routes" not in flask_app.blueprints:
        from app_core import mongo, discord
        from routes import register_routes
        register_routes(flask_app, mongo, discord)


AVALON_TECHS = {
    "dawn_to_dusk": {"researched": True, "invested": 0, "investing": 0, "cost": 0},
    "telescope": {"researched": True, "invested": 3, "investing": 0, "cost": 3},
    "iron_harbors": {"researched": False, "invested": 1, "investing": 2, "cost": 3},
}


@pytest.fixture
def env(flask_app, test_db, monkeypatch):
    from app_core import mongo as real_mongo
    monkeypatch.setattr(real_mongo, "db", test_db)
    monkeypatch.setenv("BOT_API_KEY", API_KEY)

    alice = test_db["players"].insert_one({"id": "111", "name": "Alice"}).inserted_id
    test_db["players"].insert_one({"id": "222", "name": "Bob"})
    avalon = test_db["nations"].insert_one({
        "name": "Avalon",
        "technologies": AVALON_TECHS,
        # 6 research a session: 2 invested in iron_harbors, 1 used elsewhere.
        "resource_production": {"research": 6},
        "resource_consumption": {"research": 3},
    }).inserted_id
    test_db["characters"].insert_one({"name": "Queen A", "player": str(alice), "ruling_nation_org": str(avalon)})
    test_db["nations"].insert_one({"name": "Brightwater"})

    fake_mongo = MagicMock()
    fake_mongo.db = test_db
    request_change = MagicMock(return_value="change123")
    with patch.object(api, "mongo", fake_mongo), patch.object(api, "request_change", request_change):
        yield {"client": flask_app.test_client(), "db": test_db, "request_change": request_change}


def _get(env, url, headers=HEADERS):
    return env["client"].get(url, headers=headers, base_url="https://localhost")


def _assign(env, tech, points, user="111", nation="Avalon", **extra):
    body = {"user": user, "nation": nation, "tech": tech, "points": points, **extra}
    return env["client"].post("/api/research", headers=HEADERS, json=body, base_url="https://localhost")


class TestResearchForUser:
    def test_lists_budget_and_researchable_techs(self, env):
        body = _get(env, "/api/research/for-user/111").get_json()
        avalon = body["nations"]["Avalon"]
        assert avalon["research"] == {"production": 6, "other_consumption": 1, "assigned": 2}
        techs = {t["key"]: t for t in avalon["techs"]}
        # Prerequisites met, not researched yet.
        assert {"iron_harbors", "legitimacy", "standing_army", "maleficium", "bread_and_circus"} <= set(techs)
        assert techs["iron_harbors"] == {
            "key": "iron_harbors", "name": "Iron Harbors", "type": "Industry",
            "cost": 3, "invested": 1, "investing": 2,
        }
        assert techs["legitimacy"]["cost"] == 5 and techs["legitimacy"]["invested"] == 0
        # Researched, or prerequisites not met.
        assert not {"telescope", "dawn_to_dusk", "professional_peddlers", "advanced_numerals"} & set(techs)
        assert list(body["nations"]) == ["Avalon"]

    def test_cost_includes_the_nations_modifiers(self, env):
        env["db"]["nations"].update_one({"name": "Avalon"}, {"$set": {
            "technology_cost_modifier": -1,
            "technology_category_cost_modifiers": {"military": -1},
        }})
        techs = {t["key"]: t for t in _get(env, "/api/research/for-user/111").get_json()["nations"]["Avalon"]["techs"]}
        assert techs["legitimacy"]["cost"] == 4      # Infrastructure 5, -1
        assert techs["standing_army"]["cost"] == 3   # Military 5, -1 -1, never below half (3)

    def test_user_with_no_nation_and_unknown_user(self, env):
        assert _get(env, "/api/research/for-user/222").get_json() == {"nations": {}}
        assert _get(env, "/api/research/for-user/999").status_code == 404

    def test_needs_the_api_key(self, env):
        assert _get(env, "/api/research/for-user/111", headers={}).status_code == 401


class TestAssignResearch:
    def test_files_a_change_setting_investing(self, env):
        resp = _assign(env, "legitimacy", 3, reason="for the crown")
        assert resp.status_code == 201
        body = resp.get_json()
        assert body["change_id"] == "change123"
        assert body["tech"] == {"key": "legitimacy", "name": "Legitimacy", "cost": 5, "invested": 0, "investing": 3}
        assert body["research"]["assigned"] == 5
        args = env["request_change"].call_args.args
        assert args[0] == "nations" and args[2] == "Update"
        before, after = args[3]["technologies"], args[4]["technologies"]
        assert before == AVALON_TECHS
        assert after["legitimacy"] == {"investing": 3, "invested": 0, "researched": False, "cost": 5}
        assert after["iron_harbors"] == AVALON_TECHS["iron_harbors"]
        assert args[5] == "Research: invest 3 in Legitimacy. for the crown"

    def test_replaces_the_current_amount(self, env):
        assert _assign(env, "iron_harbors", 1).status_code == 201
        after = env["request_change"].call_args.args[4]["technologies"]["iron_harbors"]
        assert after["investing"] == 1 and after["invested"] == 1

    def test_zero_clears_it(self, env):
        assert _assign(env, "iron_harbors", 0).status_code == 201
        assert env["request_change"].call_args.args[4]["technologies"]["iron_harbors"]["investing"] == 0

    def test_more_than_the_free_research_is_refused(self, env):
        resp = _assign(env, "legitimacy", 4)
        assert resp.status_code == 409
        assert "3 research points free" in resp.get_json()["error"]
        env["request_change"].assert_not_called()

    def test_more_than_the_tech_needs_is_refused(self, env):
        resp = _assign(env, "iron_harbors", 3)
        assert resp.status_code == 409 and "only needs 2" in resp.get_json()["error"]

    def test_lowering_is_allowed_even_when_over_budget(self, env):
        env["db"]["nations"].update_one({"name": "Avalon"}, {"$set": {"resource_production": {"research": 0}}})
        assert _assign(env, "iron_harbors", 1).status_code == 201

    @pytest.mark.parametrize("tech,status,text", [
        ("telescope", 409, "already researched"),
        ("professional_peddlers", 409, "prerequisites"),
        ("no_such_tech", 404, "No technology"),
    ])
    def test_tech_must_be_researchable(self, env, tech, status, text):
        resp = _assign(env, tech, 1)
        assert resp.status_code == status and text in resp.get_json()["error"]

    def test_only_for_a_nation_you_rule(self, env):
        resp = _assign(env, "maleficium", 1, nation="Brightwater")
        assert resp.status_code == 403
        assert _assign(env, "maleficium", 1, user="999").status_code == 404

    @pytest.mark.parametrize("points", [-1, 1.5, "2", True, None])
    def test_points_must_be_a_whole_number(self, env, points):
        assert _assign(env, "maleficium", points).status_code == 400


class TestPrerequisites:
    def test_one_of_and_two_of(self):
        done = lambda *keys: {k: {"researched": True} for k in keys}
        agricultural_estate = {"prerequisites_one": ["windmills", "hourglass"]}
        assert not api._tech_available(done(), agricultural_estate)
        assert api._tech_available(done("hourglass"), agricultural_estate)
        prejudice = {"prerequisites_two": ["niter_grinding", "internal_development", "mortar_masonry"]}
        assert not api._tech_available(done("niter_grinding"), prejudice)
        assert api._tech_available(done("niter_grinding", "mortar_masonry"), prejudice)
        # Started but not finished doesn't count.
        assert not api._tech_available({"telescope": {"researched": False, "invested": 2}}, {"prerequisites_all": ["telescope"]})
