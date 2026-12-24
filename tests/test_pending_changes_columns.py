"""
Pending change lists have no Change Type or Status column, and show the target
collection and target together. Archived lists keep every column.
"""
import datetime
import importlib
import re

import pytest
from bson import ObjectId
from flask import g


@pytest.fixture
def db(flask_app, test_db, monkeypatch):
    from app_core import category_data, discord, mongo
    if "change_routes" not in flask_app.blueprints:
        from routes import register_routes
        register_routes(flask_app, mongo, discord)
    monkeypatch.setattr(mongo, "db", test_db)
    for name, entry in category_data.items():
        if isinstance(entry, dict) and "database" in entry:
            monkeypatch.setitem(entry, "database", test_db[name])
    race = test_db["races"].insert_one({"name": "Elf"}).inserted_id
    for status in ("Pending", "Approved"):
        test_db["changes"].insert_one({
            "target_collection": "races", "target": race, "change_type": "Update", "status": status,
            "before_requested_data": {"name": "Elf"}, "after_requested_data": {"name": "High Elf"},
            "request_reason": "Rename", "time_requested": datetime.datetime(2026, 12, 1),
            "requester": ObjectId(), "ai_reviewed": True,
        })
    return test_db


def _table(flask_app, view, *args, admin=True):
    """(headers, cells of the only row, html) of a change list page."""
    routes = importlib.import_module("routes.change_routes")
    with flask_app.test_request_context("/"):
        g.user = {"id": "1", "_id": ObjectId(), "is_admin": admin}
        g.view_access_level = 10 if admin else 1
        g.is_non_player_admin = admin
        g.is_non_player_rp_mod = g.is_rp_mod = False
        html = getattr(routes, view)(*args)
    table = html[html.index('<table class="info-table changes-table">'):]
    table = table[:table.index("</table>")]
    headers = re.findall(r"<th[^>]*>(.*?)</th>", table)
    row = re.findall(r"<tr>(.*?)</tr>", table, re.S)[1]
    return headers, re.findall(r"<td[^>]*>(.*?)</td>", row, re.S), html


def _text(cell):
    return " ".join(re.sub(r"<(?!br)[^>]+>", " ", cell).split())


PENDING = ["ID", "Target", "Changes", "Reason", "Time", "User"]


@pytest.mark.parametrize("view, args", [
    ("pending_change_list", ()),
    ("data_type_pending_changes", ("races",)),
    ("item_pending_changes", ("races", "Elf")),
])
def test_pending_lists(db, flask_app, view, args):
    headers, cells, _ = _table(flask_app, view, *args)
    assert headers == PENDING + ["Actions"]
    assert len(cells) == len(headers)
    assert _text(cells[1]) == "races:<br> Elf AI-reviewed"
    assert re.search(r'<div class="stacked-buttons">\s*<button[^>]*/approve"[^>]*>Approve</button>\s*'
                     r'<button[^>]*/deny"[^>]*>Deny</button>\s*</div>', cells[-1])


def test_non_admin_has_no_actions_column(db, flask_app):
    headers, cells, _ = _table(flask_app, "pending_change_list", admin=False)
    assert headers == PENDING
    assert len(cells) == len(headers)


def test_archived_list_keeps_its_columns(db, flask_app):
    headers, cells, _ = _table(flask_app, "archived_change_list")
    assert headers == ["ID", "Target Collection", "Target", "Change Type", "Status", "Changes", "Reason", "Time", "User"]
    assert [_text(c) for c in cells[1:5]] == ["races", "Elf", "Update", "Approved AI-reviewed"]
