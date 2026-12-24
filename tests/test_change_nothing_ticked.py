"""
With every part of a change unticked, Approve, Force Approve, Deny and Revert
do nothing. They used to act on the whole change.
"""
import datetime
import importlib
import re
from types import SimpleNamespace

import pytest
from bson import ObjectId

ACTIONS = ["approve", "force-approve", "deny", "revert"]


@pytest.fixture
def site(flask_app, test_db, monkeypatch):
    from app_core import category_data, discord, mongo
    if "change_routes" not in flask_app.blueprints:
        from routes import register_routes
        register_routes(flask_app, mongo, discord)
    monkeypatch.setattr(mongo, "db", test_db)
    for name, entry in category_data.items():
        if isinstance(entry, dict) and "database" in entry:
            monkeypatch.setitem(entry, "database", test_db[name])
    test_db.players.insert_one({"id": "1", "name": "Mod", "is_admin": True})
    client = flask_app.test_client()
    with client.session_transaction() as session:
        session["user"] = {"id": "1", "is_admin": True}

    calls = []
    routes = importlib.import_module("routes.change_routes")
    for action in ACTIONS:
        monkeypatch.setattr(routes, action.replace("-", "_") + "_change",
                            lambda change_id, selected_paths=None, action=action:
                            calls.append((action, selected_paths)) or True)

    def post(action, **form):
        client.post(f"/changes/item/{ObjectId()}/{action}", data=form)
        with client.session_transaction() as session:
            return [message for _, message in session.pop("_flashes", [])]

    return SimpleNamespace(db=test_db, client=client, calls=calls, post=post)


@pytest.mark.parametrize("action", ACTIONS)
def test_nothing_ticked_does_nothing(site, action):
    messages = site.post(action, units_shown=["name", "description"])
    assert site.calls == []
    assert messages == ["Nothing was ticked. Tick at least one part of the change first."]


@pytest.mark.parametrize("action", ACTIONS)
def test_ticked_parts_are_used(site, action):
    site.post(action, units_shown=["name", "description"], units=["name"])
    assert site.calls == [(action, ["name"])]


@pytest.mark.parametrize("action", ACTIONS)
def test_a_change_without_checkboxes_is_handled_whole(site, action):
    site.post(action)
    assert site.calls == [(action, None)]


@pytest.mark.parametrize("single_page", [False, True])
def test_every_checkbox_is_announced_in_its_form(site, single_page):
    race = site.db.races.insert_one({"name": "Elf"}).inserted_id
    change = site.db.changes.insert_one({
        "target_collection": "races", "target": race, "change_type": "Update", "status": "Pending",
        "before_requested_data": {"name": "Elf", "stats": {"a": 1, "b": 1}},
        "after_requested_data": {"name": "High Elf", "stats": {"a": 2, "b": 3}},
        "request_reason": "Why not", "time_requested": datetime.datetime(2026, 12, 1), "requester": ObjectId(),
    }).inserted_id
    html = site.client.get(f"/changes/item/{change}" if single_page else "/changes/pending").get_data(as_text=True)

    def inputs(name):
        tags = re.findall(rf'<input[^>]*name="{name}"[^>]*>', html)
        return [(re.search(r'value="([^"]*)"', tag).group(1),
                 (re.search(r'form="([^"]*)"', tag) or [None, None])[1]) for tag in tags]

    form = None if single_page else f"change-form-{change}"
    assert inputs("units") == [("name", form), ("stats.a", form), ("stats.b", form)]
    assert inputs("units_shown") == inputs("units")
