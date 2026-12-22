"""A region's Prosperity can be set to "None": Saviors and Ravagers there get
no prosperity effects, including the Frigid Caps' Flaming Ravager ones."""
import pytest
from werkzeug.datastructures import MultiDict

from app_core import category_data
from calculations import field_calculations as fc
from forms import form_generator
from helpers import change_helpers, tick_helpers
from helpers.form_helpers import validate_form_with_jsonschema


@pytest.fixture
def db(flask_app, test_db, monkeypatch):
    from app_core import mongo
    monkeypatch.setattr(mongo, "db", test_db)
    for name, entry in category_data.items():
        if isinstance(entry, dict) and "database" in entry:
            monkeypatch.setitem(entry, "database", test_db[name])
    return test_db


def _nation(db, role, prosperity, region="Vale"):
    region_id = db["regions"].insert_one({"name": region, "prosperity": prosperity}).inserted_id
    return {"prosperity_role": role, "region": str(region_id)}


@pytest.mark.parametrize("role", ["Savior", "Ravager"])
def test_none_has_no_effects(db, role):
    assert fc.collect_prosperity_modifiers(_nation(db, role, "Hopeful"))
    assert fc.collect_prosperity_modifiers(_nation(db, role, "None")) == {}


def test_none_has_no_flaming_ravager_effects(db):
    region = fc.FLAMING_RAVAGER_REGION
    assert fc.collect_flaming_ravager_modifiers(_nation(db, "Ravager", "Hopeful", region))
    nation = _nation(db, "Ravager", "None", region)
    assert fc.collect_flaming_ravager_modifiers(nation) == {}
    assert fc.collect_flaming_ravager_terrain_modifiers(nation, {"hazardous_land": 50}) == {}


def test_none_resets_the_hopeful_session_count(db):
    db["regions"].insert_one({"name": fc.FLAMING_RAVAGER_REGION, "prosperity": "None", "hopeful_session_count": 2})
    assert tick_helpers.region_renaissance_tick() == ""
    assert db["regions"].find_one()["hopeful_session_count"] == 0


def test_edit_form_offers_and_accepts_none(db, flask_app):
    schema = category_data["regions"]["schema"]
    region = {"name": "Vale", "prosperity": "Hopeful"}
    with flask_app.test_request_context():
        form = form_generator.get_form("regions", schema, item=region,
                                       formdata=MultiDict({"name": "Vale", "prosperity": "None"}))
        assert ("None", "None") in form.prosperity.choices
        assert form.prosperity.data == "None"
        assert form.prosperity.validate(form)
    valid, error = validate_form_with_jsonschema(None, schema, data={"name": "Vale", "prosperity": "None"}, partial=True)
    assert valid, error


@pytest.mark.parametrize("old, new", [("Hopeful", "None"), ("None", "Hopeful")])
def test_change_to_and_from_none_is_recorded(old, new):
    before, after = {"prosperity": old}, {"prosperity": new}
    change_helpers._ignore_empty_value_round_trips(before, after)
    assert change_helpers.keep_only_differences(before, after, "Update") == ({"prosperity": old}, {"prosperity": new})
