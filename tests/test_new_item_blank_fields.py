"""
A request to create something lists only the fields that were filled in, not
"Equipped: None → 0" or "Ongoing Modifiers: None → []" for every blank one.
The blanks are still saved: an artifact without a stored "equipped" counts as
equipped.
"""
import datetime
import importlib
import re

import pytest
from werkzeug.datastructures import MultiDict

from helpers.change_helpers import is_blank_value
from tests.test_nation_edit_phantom_changes import _FormReader

importlib.import_module("routes.change_routes")
ARTIFACT = {"name": "Ring of the Pylight", "rarity": "Great", "equipped": False, "archived": False,
            "effect_description": "Shiny", "owner": "", "modifiers": [], "external_modifiers": []}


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
    client.db = test_db
    return client


def _change(site, change_type, before, after, target=None, status="Pending"):
    now = datetime.datetime(2026, 12, 21)
    return site.db.changes.insert_one({
        "target_collection": "artifacts", "target": target, "change_type": change_type, "status": status,
        "before_requested_data": before, "after_requested_data": after,
        "before_implemented_data": {}, "after_implemented_data": after, "request_reason": "Why not",
        "time_requested": now, "last_modified_time": now,
        "requester": site.db.players.find_one()["_id"]}).inserted_id


def _labels(site, url):
    html = site.get(url).get_data(as_text=True)
    labels = re.findall(r'<div class="field-label">(.*?)</div>', html, re.S)
    return [re.sub(r"<[^>]+>|\s+", " ", label).strip().rstrip(":").strip() for label in labels]


FILLED_IN = ["Name", "Rarity", "Effect Description"]


def test_pending_list_shows_only_filled_in_fields(site):
    _change(site, "Add", {key: None for key in ARTIFACT}, ARTIFACT)
    assert _labels(site, "/changes/pending") == FILLED_IN


@pytest.mark.parametrize("status", ["Pending", "Approved"])
def test_single_change_page_shows_only_filled_in_fields(site, status):
    change = _change(site, "Add", {key: None for key in ARTIFACT}, ARTIFACT, status=status)
    assert _labels(site, f"/changes/item/{change}") == FILLED_IN


def test_my_changes_shows_only_filled_in_fields(site):
    _change(site, "Add", {key: None for key in ARTIFACT}, ARTIFACT)
    assert _labels(site, "/my_changes") == FILLED_IN


@pytest.mark.parametrize("child, age", [(False, "None → 1"), (True, "None → 0")])
def test_new_character_form(site, monkeypatch, child, age):
    monkeypatch.setattr("flask_wtf.csrf.validate_csrf", lambda *a, **k: None)
    reader = _FormReader()
    reader.feed(site.get("/characters/new").get_data(as_text=True))
    data = MultiDict(reader.fields)
    data.update({"strengths": "rulership", "weaknesses": "magic"})
    data.setlist("name", ["Odirile"])
    data.setlist("character_type", ["Steward"])
    if child:
        data["start_as_child"] = "1"
    site.post("/characters/new/request", data=data)
    assert site.db.changes.find_one()["after_requested_data"]["pop_count"] == 0

    assert _labels(site, "/changes/pending") == [
        "Name", "Strengths", "Weaknesses", "Ongoing Modifiers", "Character Type", "Health Status", "Age"]
    assert age in site.get("/changes/pending").get_data(as_text=True)  # 0 is a character starting as a child


def test_clearing_fields_of_an_existing_item_is_still_listed(site):
    target = site.db.artifacts.insert_one({"name": "Ring", "equipped": True, "effect_description": "Shiny"}).inserted_id
    _change(site, "Update", {"equipped": True, "effect_description": "Shiny", "archived": None},
            {"equipped": False, "effect_description": "", "archived": False}, target)
    assert _labels(site, "/changes/pending") == ["Equipped", "Effect Description", "Archived"]


def test_blank_fields_are_still_saved(site):
    change = _change(site, "Add", {key: None for key in ARTIFACT}, ARTIFACT)
    html = site.get("/changes/pending").get_data(as_text=True)
    ticked = re.findall(r'name="units" value="([^"]*)"', html)
    site.post(f"/changes/item/{change}/approve", data={"units": ticked, "units_shown": ticked})
    saved = site.db.artifacts.find_one({"name": ARTIFACT["name"]})
    assert saved["equipped"] is False and saved["archived"] is False and saved["modifiers"] == []
    assert site.db.changes.count_documents({}) == 1


@pytest.mark.parametrize("value, blank", [
    (None, True), ("", True), (0, True), (False, True), ([], True), ({}, True), ({"wood": 0, "x": {}}, True),
    ("None", True), (["", ""], True), (1, False), (True, False), (["", "Brave"], False), ({"wood": 2}, False), (-1, False)])
def test_blank_values(value, blank):
    assert is_blank_value(value) is blank
