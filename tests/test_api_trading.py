"""
Tests for the trading endpoints of the external-integration API
(routes/api_routes.py), used by the Discord bot's /trade commands:

- GET /api/trade-resources and GET /api/market-offers list what can be
  traded and the open market offers.
- POST /api/market-trade files a Pending change filling a nation's offer,
  through the same fulfil_market_desire logic as "Request Trade" on a
  market's page.
- GET /api/trade-routes/for-user/<id> lists the nations a user rules and
  the routes awaiting their answer.
- POST /api/trade-routes/propose (between nations and/or merchant companies),
  .../<id>/accept and .../<id>/reject run
  the website's own propose_route/accept_route/reject_route as the
  requesting Discord user, so its ownership, road and slot rules apply.
"""
import importlib
from unittest.mock import patch, MagicMock

import pytest
from bson import ObjectId

api = importlib.import_module("routes.api_routes")
trr = importlib.import_module("routes.trade_route_routes")

API_KEY = "test-bot-key"
HEADERS = {"X-API-Key": API_KEY}


@pytest.fixture(autouse=True)
def _ensure_routes_registered(flask_app):
    if "api_routes" not in flask_app.blueprints:
        from app_core import mongo, discord
        from routes import register_routes
        register_routes(flask_app, mongo, discord)


@pytest.fixture
def env(flask_app, test_db, monkeypatch):
    from app_core import mongo as real_mongo
    monkeypatch.setattr(real_mongo, "db", test_db)
    monkeypatch.setenv("BOT_API_KEY", API_KEY)

    alice = test_db["players"].insert_one({"id": "111", "name": "Alice"}).inserted_id
    bob = test_db["players"].insert_one({"id": "222", "name": "Bob"}).inserted_id
    test_db["players"].insert_one({"id": "333", "name": "Nobody"})
    # Alice rules Avalon through a character; Bob is listed on Brightwater.
    avalon = test_db["nations"].insert_one({
        "name": "Avalon", "export_slots": 3, "import_slots": 3, "trade_speed": 7,
    }).inserted_id
    test_db["characters"].insert_one({"name": "Queen A", "player": str(alice), "ruling_nation_org": str(avalon)})
    test_db["nations"].insert_one({
        "name": "Brightwater", "players": [str(bob)], "export_slots": 3, "import_slots": 3,
    })
    # Merchant companies: one run by Bob's character, one with no player (AI).
    fleet = test_db["merchants"].insert_one({"name": "Golden Fleet", "export_slots": 3, "import_slots": 3}).inserted_id
    test_db["characters"].insert_one({"name": "Captain B", "player": str(bob), "ruling_nation_org": str(fleet)})
    test_db["merchants"].insert_one({"name": "Free Traders"})
    # Alice also runs a company, with ruling_nation_org stored as an ObjectId.
    caravan = test_db["merchants"].insert_one({"name": "Silver Caravan", "export_slots": 3, "import_slots": 3}).inserted_id
    test_db["characters"].insert_one({"name": "Trader A", "player": str(alice), "ruling_nation_org": caravan})
    test_db["nations"].insert_one({
        "name": "Coldkeep", "money": 1000, "money_capacity": 5000,
        "resource_storage": {"iron": 5},
        "resource_desires": [
            {"resource": "iron", "trade_type": "Sell", "price": 200, "quantity": 3},
            {"resource": "food", "trade_type": "Buy", "price": 50, "quantity": 0},
            {"resource": "wood", "trade_type": "Buy", "price": 2000, "quantity": 4},
        ],
    })

    fake_mongo = MagicMock()
    fake_mongo.db = test_db
    request_change = MagicMock(return_value="change123")
    with patch.object(api, "mongo", fake_mongo), \
         patch.object(trr, "mongo", fake_mongo), \
         patch("helpers.trade_route_helpers.mongo", fake_mongo), \
         patch("helpers.trade_route_helpers.category_data", {}), \
         patch.object(trr, "get_road_path_distance", return_value=(3, True)) as road, \
         patch.object(trr, "_current_session", return_value=12), \
         patch.object(api, "request_change", request_change), \
         patch("helpers.change_helpers.request_change", request_change):
        yield {
            "client": flask_app.test_client(),
            "db": test_db,
            "request_change": request_change,
            "road": road,
        }


def _get(env, url, headers=HEADERS):
    return env["client"].get(url, headers=headers, base_url="https://localhost")


def _post(env, url, body, headers=HEADERS):
    return env["client"].post(url, headers=headers, json=body, base_url="https://localhost")


def _propose(env, user="111", proposer="Avalon", partner="Brightwater", **extra):
    body = {
        "user": user, "proposer": proposer, "partner": partner,
        "proposer_sends": [{"resource": "iron", "quantity": 2}],
        "partner_sends": [{"resource": "food", "quantity": 3}],
    }
    body.update(extra)
    return _post(env, "/api/trade-routes/propose", body)


def _pending_route(env, partner="Brightwater", status="pending"):
    return str(env["db"]["trade_routes"].insert_one({
        "nation_a": "Avalon", "nation_b": partner, "nation_a_type": "nation", "nation_b_type": "nation",
        "status": status, "resources_a_to_b": [{"resource": "iron", "quantity": 1}],
        "resources_b_to_a": [], "proposal_note": "hi",
    }).inserted_id)


class TestLists:
    def test_trade_resources_match_the_propose_form(self, env):
        resources = _get(env, "/api/trade-resources").get_json()["resources"]
        keys = [r["key"] for r in resources]
        assert "money" in keys and "iron" in keys and "tea" in keys
        assert "research" not in keys
        assert [r["name"] for r in resources] == sorted(r["name"] for r in resources)

    def test_market_offers_list_only_open_offers(self, env):
        offers = _get(env, "/api/market-offers").get_json()["offers"]
        assert {(o["nation"], o["resource"], o["trade_type"], o["price"], o["quantity"]) for o in offers} == {
            ("Coldkeep", "iron", "Sell", 200, 3),
            ("Coldkeep", "wood", "Buy", 2000, 4),
        }
        assert {o["resource_name"] for o in offers} == {"Iron", "Wood"}

    def test_for_user_lists_ruled_nations_and_routes_awaiting_them(self, env):
        mine = _pending_route(env, partner="Avalon")
        _pending_route(env, partner="Brightwater")
        _pending_route(env, partner="Avalon", status="active")
        body = _get(env, "/api/trade-routes/for-user/111").get_json()
        assert body["nations"] == ["Avalon"]
        assert body["merchants"] == ["Silver Caravan"]
        assert [r["id"] for r in body["pending"]] == [mine]
        assert body["pending"][0]["proposer_sends"] == [{"resource": "iron", "quantity": 1}]
        assert _get(env, "/api/trade-routes/for-user/222").get_json()["nations"] == ["Brightwater"]

    def test_for_user_lists_remaining_slots_of_ruled_nations(self, env):
        env["db"]["nations"].update_one(
            {"name": "Avalon"}, {"$set": {"remaining_export_slots": 2, "remaining_import_slots": 0}}
        )
        body = _get(env, "/api/trade-routes/for-user/111").get_json()
        assert body["slots"] == {"Avalon": {"export": 2, "import": 0}}
        # Only the user's own nations; not calculated yet -> None.
        assert _get(env, "/api/trade-routes/for-user/222").get_json()["slots"] == {
            "Brightwater": {"export": None, "import": None}
        }

    def test_for_unknown_user(self, env):
        assert _get(env, "/api/trade-routes/for-user/999").status_code == 404

    @pytest.mark.parametrize("url", ["/api/trade-resources", "/api/market-offers", "/api/trade-routes/for-user/111"])
    def test_key_is_required(self, env, url):
        assert _get(env, url, headers={}).status_code == 401


class TestMarketTrade:
    def _trade(self, env, **overrides):
        body = {"user": "111", "nation": "Coldkeep", "resource": "iron", "trade_type": "Sell",
                "price": 200, "quantity": 2, "reason": "need iron"}
        body.update(overrides)
        return _post(env, "/api/market-trade", body)

    def test_files_a_change_filling_the_offer(self, env):
        resp = self._trade(env)
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json() == {"change_id": "change123", "status": "Pending", "quantity": 2}
        data_type, item_id, change_type, before, after, reason = env["request_change"].call_args.args
        assert (data_type, change_type) == ("nations", "Update")
        assert item_id == env["db"]["nations"].find_one({"name": "Coldkeep"})["_id"]
        assert after["resource_desires"][0]["quantity"] == 1
        assert after["resource_storage"]["iron"] == 3 and after["money"] == 1400
        assert before["money"] == 1000
        assert reason == "Trade request: Sell 2 iron at 200 gold each. need iron"

    def test_quantity_is_capped_at_what_the_offer_has_left(self, env):
        resp = self._trade(env, quantity=10)
        assert resp.status_code == 201
        assert resp.get_json()["quantity"] == 3

    def test_no_such_offer(self, env):
        assert self._trade(env, price=150).status_code == 404
        env["request_change"].assert_not_called()

    def test_buyer_cannot_afford_it(self, env):
        resp = self._trade(env, resource="wood", trade_type="Buy", price=2000, quantity=1)
        assert resp.status_code == 409
        env["request_change"].assert_not_called()

    @pytest.mark.parametrize("bad", [{"quantity": 0}, {"quantity": "2"}, {"price": 2.5}, {"nation": ""}])
    def test_invalid_input(self, env, bad):
        assert self._trade(env, **bad).status_code == 400
        env["request_change"].assert_not_called()

    def test_unknown_player_and_nation(self, env):
        assert self._trade(env, user="999").status_code == 404
        assert self._trade(env, nation="Nowhere").status_code == 404


class TestPropose:
    def test_player_to_player_route_awaits_the_partner(self, env):
        resp = _propose(env, duration_ticks=5, note="  friends  ")
        assert resp.status_code == 201, resp.get_json()
        route = env["db"]["trade_routes"].find_one({"_id": ObjectId(resp.get_json()["route_id"])})
        assert route["status"] == "pending"
        assert (route["nation_a"], route["nation_b"]) == ("Avalon", "Brightwater")
        assert route["resources_a_to_b"] == [{"resource": "iron", "quantity": 2}]
        assert route["resources_b_to_a"] == [{"resource": "food", "quantity": 3}]
        assert route["duration_ticks"] == 5 and route["proposal_note"] == "friends"
        assert route["created_session"] == 12
        env["request_change"].assert_not_called()

    def test_zero_duration_means_indefinite(self, env):
        resp = _propose(env, duration_ticks=0)
        route = env["db"]["trade_routes"].find_one({"_id": ObjectId(resp.get_json()["route_id"])})
        assert route["duration_ticks"] is None

    def test_route_with_an_ai_nation_goes_to_a_moderator(self, env):
        resp = _propose(env, partner="Coldkeep")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["change_id"] == "change123"
        assert env["db"]["trade_routes"].count_documents({}) == 0
        args = env["request_change"].call_args.kwargs
        assert args["data_type"] == "trade_routes" and args["change_type"] == "Add"

    def test_only_a_ruler_of_the_proposer_can_propose(self, env):
        resp = _propose(env, user="222")
        assert resp.status_code == 403
        assert env["db"]["trade_routes"].count_documents({}) == 0

    @pytest.mark.parametrize("sends", [
        [{"resource": "research", "quantity": 1}],
        [{"resource": "unobtainium", "quantity": 1}],
        [{"resource": "iron", "quantity": 0}],
        [{"resource": "iron", "quantity": "2"}],
        "iron",
    ])
    def test_invalid_resources(self, env, sends):
        assert _propose(env, proposer_sends=sends).status_code == 400
        assert env["db"]["trade_routes"].count_documents({}) == 0

    def test_needs_at_least_one_resource(self, env):
        assert _propose(env, proposer_sends=[], partner_sends=[]).status_code == 400

    def test_cannot_trade_with_itself(self, env):
        assert _propose(env, partner="Avalon").status_code == 400

    def test_unknown_nation(self, env):
        assert _propose(env, partner="Nowhere").status_code == 404

    def test_needs_a_road(self, env):
        env["road"].return_value = (None, False)
        resp = _propose(env)
        assert resp.status_code == 400
        assert "road" in resp.get_json()["error"]

    def test_needs_export_slots(self, env):
        resp = _propose(env, proposer_sends=[{"resource": "iron", "quantity": 20}])
        assert resp.status_code == 400
        assert "export slots" in resp.get_json()["error"]


class TestRespond:
    def test_ruler_of_the_partner_accepts(self, env):
        route_id = _pending_route(env)
        resp = _post(env, f"/api/trade-routes/{route_id}/accept", {"user": "222"})
        assert resp.status_code == 200, resp.get_json()
        route = env["db"]["trade_routes"].find_one({"_id": ObjectId(route_id)})
        assert route["status"] == "active" and route["accepted_session"] == 12

    def test_ruler_of_the_partner_rejects(self, env):
        route_id = _pending_route(env)
        resp = _post(env, f"/api/trade-routes/{route_id}/reject", {"user": "222"})
        assert resp.status_code == 200
        assert env["db"]["trade_routes"].find_one({"_id": ObjectId(route_id)})["status"] == "rejected"

    @pytest.mark.parametrize("action", ["accept", "reject"])
    def test_others_cannot_answer(self, env, action):
        route_id = _pending_route(env)
        for user in ("111", "333"):  # the proposer, and an unrelated player
            assert _post(env, f"/api/trade-routes/{route_id}/{action}", {"user": user}).status_code == 403
        assert env["db"]["trade_routes"].find_one({"_id": ObjectId(route_id)})["status"] == "pending"

    def test_only_pending_routes(self, env):
        route_id = _pending_route(env, status="active")
        assert _post(env, f"/api/trade-routes/{route_id}/accept", {"user": "222"}).status_code == 409

    def test_bad_and_unknown_ids(self, env):
        assert _post(env, "/api/trade-routes/not-an-id/accept", {"user": "222"}).status_code == 400
        assert _post(env, f"/api/trade-routes/{ObjectId()}/reject", {"user": "222"}).status_code == 404

    def test_user_is_required(self, env):
        route_id = _pending_route(env)
        assert _post(env, f"/api/trade-routes/{route_id}/accept", {}).status_code == 400
        assert _post(env, f"/api/trade-routes/{route_id}/accept", {"user": "999"}).status_code == 404

    def test_key_is_required(self, env):
        route_id = _pending_route(env)
        assert _post(env, f"/api/trade-routes/{route_id}/accept", {"user": "222"}, headers={}).status_code == 401


class TestMerchantPartners:
    def test_route_to_a_player_merchant_awaits_it(self, env):
        resp = _propose(env, partner="Golden Fleet", partner_type="merchant")
        assert resp.status_code == 201, resp.get_json()
        route = env["db"]["trade_routes"].find_one({"_id": ObjectId(resp.get_json()["route_id"])})
        assert (route["nation_b"], route["nation_b_type"], route["nation_a_type"]) == ("Golden Fleet", "merchant", "nation")
        assert route["status"] == "pending"
        env["road"].assert_called_with("Avalon", "Golden Fleet", party_a_type="nation", party_b_type="merchant")

    def test_route_to_an_ai_merchant_goes_to_a_moderator(self, env):
        resp = _propose(env, partner="Free Traders", partner_type="merchant")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["change_id"] == "change123"
        assert env["request_change"].call_args.kwargs["after_data"]["nation_b_type"] == "merchant"

    def test_unknown_merchant(self, env):
        resp = _propose(env, partner="Avalon", partner_type="merchant")  # a nation, not a merchant
        assert resp.status_code == 404
        assert "merchant company" in resp.get_json()["error"]

    def test_partner_type_is_checked(self, env):
        assert _propose(env, partner_type="mercenary").status_code == 400

    def test_partner_type_defaults_to_nation(self, env):
        assert _propose(env, partner="Golden Fleet").status_code == 404

    def test_merchant_names_are_listed(self, env):
        category_data = {"merchants": {"database": env["db"]["merchants"]}}
        with patch.object(api, "category_data", category_data):
            names = _get(env, "/api/names/merchants").get_json()["names"]
        assert names == ["Free Traders", "Golden Fleet", "Silver Caravan"]

    def test_pending_routes_say_each_party_type(self, env):
        env["db"]["trade_routes"].insert_one({
            "nation_a": "Golden Fleet", "nation_a_type": "merchant", "nation_b": "Avalon", "nation_b_type": "nation",
            "status": "pending", "resources_a_to_b": [{"resource": "iron", "quantity": 1}], "resources_b_to_a": [],
        })
        route = _get(env, "/api/trade-routes/for-user/111").get_json()["pending"][0]
        assert (route["proposer"], route["proposer_type"], route["partner_type"]) == ("Golden Fleet", "merchant", "nation")


class TestMerchantProposers:
    def test_a_company_the_user_runs_can_propose(self, env):
        resp = _propose(env, user="222", proposer="Golden Fleet", proposer_type="merchant", partner="Avalon")
        assert resp.status_code == 201, resp.get_json()
        route = env["db"]["trade_routes"].find_one({"_id": ObjectId(resp.get_json()["route_id"])})
        assert (route["nation_a"], route["nation_a_type"]) == ("Golden Fleet", "merchant")
        assert (route["nation_b"], route["nation_b_type"]) == ("Avalon", "nation")
        env["road"].assert_called_with("Golden Fleet", "Avalon", party_a_type="merchant", party_b_type="nation")

    def test_company_to_company(self, env):
        resp = _propose(env, user="222", proposer="Golden Fleet", proposer_type="merchant",
                        partner="Silver Caravan", partner_type="merchant")
        assert resp.status_code == 201, resp.get_json()

    def test_others_cannot_propose_for_a_company(self, env):
        resp = _propose(env, user="111", proposer="Golden Fleet", proposer_type="merchant")
        assert resp.status_code == 403
        assert env["db"]["trade_routes"].count_documents({}) == 0

    def test_unknown_company(self, env):
        resp = _propose(env, proposer="Avalon", proposer_type="merchant")
        assert resp.status_code == 404
        assert "merchant company" in resp.get_json()["error"]

    def test_proposer_type_is_checked(self, env):
        assert _propose(env, proposer_type="guild").status_code == 400

    def test_company_runner_sees_and_accepts_routes_sent_to_it(self, env):
        route_id = str(env["db"]["trade_routes"].insert_one({
            "nation_a": "Avalon", "nation_a_type": "nation", "nation_b": "Golden Fleet", "nation_b_type": "merchant",
            "status": "pending", "resources_a_to_b": [{"resource": "iron", "quantity": 1}], "resources_b_to_a": [],
        }).inserted_id)
        body = _get(env, "/api/trade-routes/for-user/222").get_json()
        assert body["merchants"] == ["Golden Fleet"]
        assert [r["id"] for r in body["pending"]] == [route_id]
        assert body["pending"][0]["partner_type"] == "merchant"
        assert _post(env, f"/api/trade-routes/{route_id}/accept", {"user": "111"}).status_code == 403
        assert _post(env, f"/api/trade-routes/{route_id}/accept", {"user": "222"}).status_code == 200
        assert env["db"]["trade_routes"].find_one({"_id": ObjectId(route_id)})["status"] == "active"
