"""
Showing a nation page stores a few worked-out values. When the database
refused every save, all nation pages failed with a 500, though everything
needed to show them had been read.
"""
import datetime

import mongomock
import pytest
from pymongo.errors import OperationFailure

from helpers.hex_map_helpers import rebuild_tile_chunks
from tests.test_nation_edit_phantom_changes import _nation, db  # noqa: F401


@pytest.fixture
def refuse_saves(monkeypatch):
    def apply():
        def refuse(self, *args, **kwargs):
            raise OperationFailure("you are over your space quota")
        for name in ("insert_one", "update_one", "update_many", "replace_one"):
            monkeypatch.setattr(mongomock.collection.Collection, name, refuse)
    return apply


def _client(flask_app, user=None):
    client = flask_app.test_client()
    if user:
        with client.session_transaction() as session:
            session["user"] = user
    return client


@pytest.mark.parametrize("calculated", [True, False], ids=["stored values", "values worked out on the page"])
def test_page_loads_when_saves_are_refused(db, flask_app, refuse_saves, calculated):
    nation = _nation(db)
    if not calculated:
        db["nations"].update_one({"_id": nation["_id"]}, {"$unset": {"breakdowns": ""}})
    db["changes"].insert_one({
        "target": nation["_id"], "target_collection": "nations", "change_type": "Update", "status": "Pending",
        "before_requested_data": {"infamy": 0}, "after_requested_data": {"infamy": 5},
        "time_requested": datetime.datetime(2026, 12, 27)})
    db["hex_map_tiles"].insert_one({"q": 0, "r": 0, "owner": "Octofor"})
    rebuild_tile_chunks()  # the live site's map is already built
    refuse_saves()
    response = _client(flask_app).get("/nations/item/Octofor")
    assert response.status_code == 200
    assert "Octofor" in response.get_data(as_text=True)


def test_values_are_still_stored_normally(db, flask_app):
    nation = _nation(db)
    db["nations"].update_one({"_id": nation["_id"]}, {"$unset": {"breakdowns": "", "visibility_modifiers": ""}})
    assert _client(flask_app).get("/nations/item/Octofor").status_code == 200
    stored = db["nations"].find_one({"_id": nation["_id"]})
    assert "breakdowns" in stored and "visibility_modifiers" in stored


def test_a_bypass_that_cannot_be_logged_is_still_refused(db, flask_app, refuse_saves, monkeypatch):
    db["players"].update_one({"id": "1"}, {"$set": {"is_rp_mod": True}})
    client = _client(flask_app, {"id": "1", "name": "Avi"})
    refuse_saves()
    monkeypatch.setitem(flask_app.config, "PROPAGATE_EXCEPTIONS", False)
    assert client.post("/visibility/toggle_bypass", data={"page_url": "/nations/item/Octofor"}).status_code == 500
    assert client.get("/changes/archived?bypass_visibility=1").status_code == 500
