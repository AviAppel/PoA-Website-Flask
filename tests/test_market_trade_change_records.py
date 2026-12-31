"""
A market trade passes the whole stored nation to request_change. Lists the
site works out itself (district_details' synergies, unit breakdowns, the
market offers) hold entries without ids, and stamping new ids on them listed
every one as a change: "arsenal: synergies: + 577d8fd0 / - None".
"""
import copy

import pytest
from flask import g

import helpers.change_helpers as ch
from routes.data_item_routes import fulfil_market_desire
from tests.test_nation_edit_phantom_changes import _nation, db

DETAILS = {
    "district_details": {"arsenal": {"synergies": [{"requirement": ["any"], "modifiers": {"unit_strength": 1}}]}},
    "land_unit_details": {"Auxiliary": {
        "recruitment_cost_breakdown": [{"source": "Base", "value": 2}, {"source": "Law", "value": -1}],
        "stat_breakdown": {"attack": [{"source": "Base", "value": 3}]},
    }},
}
OFFERS = [
    {"resource": "wood", "trade_type": "Sell", "price": 50, "quantity": 5},
    {"resource": "stone", "trade_type": "Buy", "price": 40, "quantity": 2},
]


@pytest.fixture
def nation(db):
    return _nation(db, money=445, money_capacity=5000, resource_storage={"wood": 15},
                   resource_desires=copy.deepcopy(OFFERS), **copy.deepcopy(DETAILS))


def _trade(db, flask_app, nation, request):
    stored = db["nations"].find_one({"_id": nation["_id"]})
    before, after, sold = fulfil_market_desire(stored, "wood", "Sell", 50, 3)
    assert sold == 3
    with flask_app.test_request_context():
        g.user = {"id": "1"}
        return db["changes"].find_one({"_id": request(
            "nations", nation["_id"], "Update", before, after, "Trade")})


@pytest.mark.parametrize("request_name", ["request_change", "system_request_change"])
def test_records_only_what_the_trade_changes(db, flask_app, nation, request_name):
    db["players"].insert_one({"name": "System"})
    change = _trade(db, flask_app, nation, getattr(ch, request_name))
    assert change["before_requested_data"] == {
        "money": 445, "resource_storage": {"wood": 15}, "resource_desires": [{"quantity": 5}, {}]}
    assert change["after_requested_data"] == {
        "money": 595, "resource_storage": {"wood": 12}, "resource_desires": [{"quantity": 2}, {}]}


def test_approving_the_trade_keeps_the_other_offers(db, flask_app, nation):
    db["players"].insert_one({"name": "System"})
    change = _trade(db, flask_app, nation, ch.request_change)
    with flask_app.test_request_context():
        assert ch.system_approve_change(change["_id"])
    stored = db["nations"].find_one({"_id": nation["_id"]})
    assert stored["money"] == 595 and stored["resource_storage"]["wood"] == 12
    assert stored["resource_desires"] == [{**OFFERS[0], "quantity": 2}, OFFERS[1]]


def test_new_entries_in_the_nations_own_lists_still_get_ids(db, flask_app, nation):
    stored = db["nations"].find_one({"_id": nation["_id"]})
    after = {**stored, "modifiers": [{"field": "stability", "value": 1, "duration": 1, "source": "Test"}]}
    with flask_app.test_request_context():
        g.user = {"id": "1"}
        change_id = ch.request_change("nations", nation["_id"], "Update", stored, after, "Add")
    recorded = db["changes"].find_one({"_id": change_id})["after_requested_data"]
    assert list(recorded) == ["modifiers"] and recorded["modifiers"][0]["_id"]
