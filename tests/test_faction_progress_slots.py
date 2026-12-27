"""
Factions have three 1-progress quest slots, like characters, merchants and
mercenaries. Factions saved before this have no stored slot count, and must be
able to use the slots without being recalculated first.
"""
import importlib
import re

import pytest
from bson import ObjectId
from flask import g
from wtforms.validators import ValidationError

from app_core import category_data
from calculations.field_calculations import calculate_all_fields
from forms import form_generator
from tests.test_nation_edit_phantom_changes import db  # noqa: F401 (fixture)

SCHEMA = category_data["factions"]["schema"]


def _quests(*slots):
    return [{"_id": f"q{i}", "quest_name": f"Quest {i}", "slot": slot, "link": "x", "bonus_progress_per_tick": 0,
             "current_progress": 0, "required_progress": 10} for i, slot in enumerate(slots)]


def _faction(db, *slots, **fields):  # noqa: F811
    faction = {"_id": ObjectId(), "name": "The Guild", "control": "Minor", "progress_quests": _quests(*slots), **fields}
    db["factions"].insert_one(faction)
    return faction


def test_three_slots_of_one_progress(db):  # noqa: F811
    result = calculate_all_fields(_faction(db, "1_progress_slot", "no_slot"), SCHEMA, "faction")
    assert result["1_progress_slots"] == 3
    assert [q["total_progress_per_tick"] for q in result["progress_quests"]] == [1, 0]


@pytest.mark.parametrize("stored", [{}, {"1_progress_slots": 3}])
def test_a_fourth_quest_does_not_fit(db, flask_app, stored):  # noqa: F811
    faction = _faction(db, *["1_progress_slot"] * 3, **stored)
    with flask_app.test_request_context("/factions/edit/The%20Guild"):
        g.user = {"id": "1", "is_admin": True}
        form_generator.get_form("factions", SCHEMA, item=faction).validate_progress_quests(None)
        faction["progress_quests"] = _quests(*["1_progress_slot"] * 4)
        with pytest.raises(ValidationError, match="Available: 3, Used: 4"):
            form_generator.get_form("factions", SCHEMA, item=faction).validate_progress_quests(None)


@pytest.mark.parametrize("stored, counts", [({}, "[0,3,0,0,0]"), ({"1_progress_slots": 2}, "[0,2,0,0,0]")])
def test_edit_page_offers_the_slot(db, flask_app, stored, counts):  # noqa: F811
    _faction(db, "1_progress_slot", **stored)
    routes = importlib.import_module("routes.data_item_routes")
    with flask_app.test_request_context("/factions/edit/The%20Guild"):
        g.user = {"id": "1", "is_admin": True}
        g.view_access_level, g.is_non_player_admin = 10, True
        g.is_non_player_rp_mod = g.is_rp_mod = False
        html = routes.data_item_edit("factions", "The Guild")
    assert re.search(r'<option selected value="1_progress_slot">', html)
    assert "ENTITY_PROGRESS_SLOT_COUNTS=" + counts in re.sub(r"\s", "", html)
