"""
Regression tests for phantom changes in player-submitted change requests.

Report: a player's nation edit request listed changes they never made,
e.g. "Medieval Light Archers: None -> 0" for every unit, "Primary Race:
None -> None" and "District type: None -> ''". The edit form fills every
field it renders, so a field the nation document has no value for comes
back as the form's empty value: 0 from a unit's number box, "" from a
"None" dropdown option, False from a checkbox. The reverse also happens:
a stored 0 left blank in a number box comes back as None. Both sides
mean "no value", but keep_only_differences compares with !=, so each was
recorded as a change.

request_change now ignores those empty-value round trips for Update
requests. Real changes involving empty values (5 -> 0, "Elf" -> "",
None -> 3) are still recorded.
"""
import pytest
from unittest.mock import patch
from bson import ObjectId

import helpers.change_helpers as ch

DISCORD_ID = "discord_user_regular"


@pytest.fixture
def patch_helpers(mock_mongo, fake_category_data):
    with patch("helpers.change_helpers.mongo", mock_mongo), \
         patch("helpers.change_helpers.category_data", fake_category_data), \
         patch("helpers.change_helpers._calculate_and_attach_fields",
               side_effect=lambda data_type, obj: obj), \
         patch("helpers.change_helpers.propagate_updates", return_value=None):
        yield


@pytest.fixture
def db(test_db):
    test_db["players"].insert_one({"name": "RegularUser", "id": DISCORD_ID, "is_admin": False})
    return test_db


def _request(db, flask_app, before, after, change_type="Update"):
    nation_id = db["nations"].insert_one({"name": "N"}).inserted_id
    with flask_app.test_request_context("/"):
        from flask import g
        g.user = {"id": DISCORD_ID}
        change_id = ch.request_change("nations", nation_id, change_type, before, after, "reason")
    change = db["changes"].find_one({"_id": change_id})
    return change["before_requested_data"], change["after_requested_data"]


class TestRoundTripDetection:
    @pytest.mark.parametrize("before, after", [
        (None, 0), (0, None), (None, ""), ("", None), (None, False), (False, None),
        ("", 0), (0, ""), (None, 0.0),
    ])
    def test_empty_round_trips(self, before, after):
        assert ch._is_empty_value_round_trip(before, after)

    @pytest.mark.parametrize("before, after", [
        (5, 0), (0, 5), (None, 3), ("Elf", ""), ("", "Elf"), (True, None), (None, True),
        (0, False), (False, 0),  # neither side unset: leave as is
        (None, None), (0, 0), ("", ""),  # no difference at all
        (None, []), (None, {}),  # containers are handled by the normal diff
    ])
    def test_not_round_trips(self, before, after):
        assert not ch._is_empty_value_round_trip(before, after)


class TestRequestChangeIgnoresEmptyRoundTrips:
    def test_reported_nation_edit_records_only_the_real_change(self, db, patch_helpers, flask_app):
        """The reported request: unrecruited units submitted as 0, an unset
        primary race and district types submitted as "", alongside the one
        field the player actually changed."""
        before = {
            "name": "The Vyssafian Guard",
            "primary_race": None,
            "pop_race": "Elf",
            "land_units": {"Elite Infantry": 4},
            "naval_units": {},
            "districts": [
                {"_id": "6b618166", "node": "iron"},
                {"_id": "ba9f21ba", "type": None, "node": ""},
            ],
        }
        after = {
            "name": "The Vyssafian Guard",
            "primary_race": "",
            "pop_race": "Human",
            "land_units": {"Elite Infantry": 4, "Medieval Light Archers": 0, "Salamandra Phoenix": 0},
            "naval_units": {"Scout Ship": 0, "Transport Ship": 0},
            "districts": [
                {"_id": "6b618166", "type": "", "node": "iron"},
                {"_id": "ba9f21ba", "type": "", "node": ""},
            ],
        }
        new_before, new_after = _request(db, flask_app, before, after)
        assert new_before == {"pop_race": "Elf"}
        assert new_after == {"pop_race": "Human"}

    def test_stored_zero_left_blank_is_not_a_change(self, db, patch_helpers, flask_app):
        new_before, new_after = _request(
            db, flask_app,
            {"land_units": {"Archers": 0, "Infantry": 2}},
            {"land_units": {"Archers": None, "Infantry": 2}},
        )
        assert new_before == {} and new_after == {}

    def test_unticked_checkbox_for_a_missing_flag_is_not_a_change(self, db, patch_helpers, flask_app):
        new_before, new_after = _request(db, flask_app, {"name": "N"}, {"name": "N", "is_vassal": False})
        assert new_before == {} and new_after == {}

    def test_real_changes_involving_empty_values_are_kept(self, db, patch_helpers, flask_app):
        new_before, new_after = _request(
            db, flask_app,
            {"land_units": {"Archers": 5, "Infantry": None}, "primary_race": "Elf", "money": 0},
            {"land_units": {"Archers": 0, "Infantry": 3}, "primary_race": "", "money": 250},
        )
        assert new_before == {"land_units": {"Archers": 5, "Infantry": None}, "primary_race": "Elf", "money": 0}
        assert new_after == {"land_units": {"Archers": 0, "Infantry": 3}, "primary_race": "", "money": 250}

    def test_real_change_inside_a_list_item_still_shows_without_the_phantom_ones(self, db, patch_helpers, flask_app):
        before = {"districts": [
            {"_id": "a1", "node": "iron"},
            {"_id": "b2", "type": "forge", "node": ""},
        ]}
        after = {"districts": [
            {"_id": "a1", "type": "", "node": "iron"},
            {"_id": "b2", "type": "farm", "node": ""},
        ]}
        new_before, new_after = _request(db, flask_app, before, after)
        assert new_before["districts"] == [{"_id": "a1", "node": "iron"}, {"_id": "b2", "type": "forge", "node": ""}]
        assert new_after["districts"] == [{"_id": "a1", "node": "iron"}, {"_id": "b2", "type": "farm", "node": ""}]

    def test_other_units_are_not_wiped_when_only_new_unit_boxes_are_submitted(self, db, patch_helpers, flask_app):
        """If the form only had boxes for units the nation lacks, the result
        must be "no change", not a replacement of land_units with {}."""
        new_before, new_after = _request(
            db, flask_app,
            {"land_units": {"Archers": 5}},
            {"land_units": {"Phoenix": 0}},
        )
        assert new_before == {} and new_after == {}

    def test_add_requests_are_unchanged(self, db, patch_helpers, flask_app):
        _, new_after = _request(db, flask_app, {}, {"name": "New", "money": 0, "notes": ""}, change_type="Add")
        assert new_after == {"name": "New", "money": 0, "notes": ""}
