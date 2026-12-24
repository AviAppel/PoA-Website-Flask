"""
Approve and Deny on the pending lists run in the background: the server sends
back the change's status instead of a page, and a change that was already
handled can't be approved or denied again.
"""
import datetime
from types import SimpleNamespace

import pytest
from bson import ObjectId

FETCH = {"X-Requested-With": "fetch"}


@pytest.fixture
def site(flask_app, test_db, mock_mongo, monkeypatch):
    from app_core import category_data, discord, mongo
    if "change_routes" not in flask_app.blueprints:
        from routes import register_routes
        register_routes(flask_app, mongo, discord)
    monkeypatch.setattr(mongo, "db", test_db)
    monkeypatch.setattr(mongo, "cx", mock_mongo.cx)
    for name, entry in category_data.items():
        if isinstance(entry, dict) and "database" in entry:
            monkeypatch.setitem(entry, "database", test_db[name])
    test_db.players.insert_one({"id": "1", "name": "Mod", "is_admin": True})
    client = flask_app.test_client()
    with client.session_transaction() as session:
        session["user"] = {"id": "1", "is_admin": True}

    def add_change(status="Pending", **after):
        after = after or {"name": "High Elf"}
        before = {key: "Old" for key in after}
        target = test_db.races.insert_one(dict(before)).inserted_id
        change = test_db.changes.insert_one({
            "target_collection": "races", "target": target, "change_type": "Update", "status": status,
            "before_requested_data": before, "after_requested_data": after, "request_reason": "Why not",
            "time_requested": datetime.datetime(2026, 12, 1), "requester": ObjectId(),
        }).inserted_id
        return change, target

    def click(action, change, units=(), headers=FETCH):
        return client.post(f"/changes/item/{change}/{action}", data={"units": list(units)}, headers=headers)

    return SimpleNamespace(db=test_db, client=client, add_change=add_change, click=click)


@pytest.mark.parametrize("action, status, name", [("approve", "Approved", "High Elf"), ("deny", "Rejected", "Old")])
def test_reply_is_the_new_status(site, action, status, name):
    change, target = site.add_change()
    assert site.click(action, change).get_json() == {"status": status, "message": ""}
    assert site.db.races.find_one({"_id": target})["name"] == name
    with site.client.session_transaction() as session:
        assert not session.get("_flashes")  # nothing left over for the next page


@pytest.mark.parametrize("action", ["approve", "deny"])
def test_without_the_script_it_redirects_back(site, action):
    change, _ = site.add_change()
    response = site.click(action, change, headers={"Referer": "/changes/pending/page/2"})
    assert response.status_code == 302 and response.location == "/changes/pending/page/2"


@pytest.mark.parametrize("handled", ["Approved", "Rejected", "Reverted", "Rescinded"])
@pytest.mark.parametrize("action", ["approve", "deny"])
@pytest.mark.parametrize("units", [(), ("name",)])
def test_a_handled_change_stays_as_it_is(site, handled, action, units):
    change, target = site.add_change(status=handled, name="High Elf", description="Tall")
    reply = site.click(action, change, units).get_json()
    assert reply["status"] == handled and "already" in reply["message"]
    assert site.db.races.find_one({"_id": target})["name"] == "Old"
    assert site.db.changes.count_documents({}) == 1


def test_failed_approval_stays_pending_and_says_why(site):
    change, target = site.add_change()
    site.db.races.update_one({"_id": target}, {"$set": {"name": "Dwarf"}})
    reply = site.click("approve", change).get_json()
    assert reply["status"] == "Pending" and "target has changed" in reply["message"]


@pytest.mark.parametrize("action", ["approve", "deny"])
def test_unticked_parts_stay_pending(site, action):
    change, _ = site.add_change(name="High Elf", description="Tall")
    reply = site.click(action, change, ["name"]).get_json()
    assert reply["status"] != "Pending" and "still pending" in reply["message"]
    left = site.db.changes.find_one({"status": "Pending"})
    assert left["after_requested_data"] == {"description": "Tall"}


def test_unknown_change(site):
    for change in (ObjectId(), "nonsense"):
        reply = site.click("approve", change).get_json()
        assert reply["status"] is None and reply["message"]


def test_pending_list_loads_the_script(site):
    site.add_change()
    assert "js/change-actions.js" in site.client.get("/changes/pending").get_data(as_text=True)
    assert "js/change-actions.js" not in site.client.get("/changes/archived").get_data(as_text=True)
