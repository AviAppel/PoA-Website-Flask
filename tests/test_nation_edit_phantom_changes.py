"""
A player's change request that only added a progress quest also listed
"advanced_numerals: cost: 6.0 -> None" for a dozen technologies and
"Scout Ship: 0 -> None" for every naval and support unit. Submitting the edit
page must record only what was actually edited:

- a number stored as a decimal (6.0) goes into a whole-number box as "6.0",
  which WTForms' IntegerField can't read back, so it came back as None
- the page only has boxes for units the nation can recruit now. With none, the
  section came back as {}, recorded as clearing every stored count
"""
import importlib
from html.parser import HTMLParser

import pytest
from bson import ObjectId
from flask import g
from werkzeug.datastructures import MultiDict

nation_routes = importlib.import_module("routes.nation_routes")


class _FormReader(HTMLParser):
    """The (name, value) pairs a browser would submit from the page."""

    def __init__(self):
        super().__init__()
        self.fields, self.select, self.options, self.textarea = [], None, [], None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        name = a.get("name")
        if tag == "input" and name and "disabled" not in a:
            if a.get("type") in ("checkbox", "radio"):
                if "checked" in a:
                    self.fields.append((name, a.get("value") or "on"))
            elif a.get("type") not in ("submit", "button", "file", "image"):
                self.fields.append((name, a.get("value") or ""))
        elif tag == "select":
            self.select, self.options = name, []
        elif tag == "option" and self.select:
            self.options.append((a.get("value") or "", "selected" in a))
        elif tag == "textarea" and name:
            self.textarea = [name, ""]

    def handle_data(self, data):
        if self.textarea:
            self.textarea[1] += data

    def handle_endtag(self, tag):
        if tag == "select" and self.select:
            if self.options:
                chosen = [v for v, selected in self.options if selected] or [self.options[0][0]]
                self.fields.append((self.select, chosen[-1]))
            self.select = None
        elif tag == "textarea" and self.textarea:
            self.fields.append((self.textarea[0], self.textarea[1].lstrip("\r\n")))
            self.textarea = None


@pytest.fixture
def db(flask_app, test_db, monkeypatch):
    from app_core import category_data, discord, mongo
    if "nation_routes" not in flask_app.blueprints:
        from routes import register_routes
        register_routes(flask_app, mongo, discord)
    monkeypatch.setattr(mongo, "db", test_db)
    for name, entry in category_data.items():
        if isinstance(entry, dict) and "database" in entry:
            monkeypatch.setitem(entry, "database", test_db[name])
    monkeypatch.setattr("flask_wtf.csrf.validate_csrf", lambda *a, **k: None)
    test_db["players"].insert_one({"id": "1", "name": "Avi"})
    yield test_db
    import forms  # these classes are shared, so take the test's boxes off again
    for cls in (forms.JobAssignmentDict, forms.NavalUnitAssignmentDict):
        for name in [n for n in vars(cls) if n.startswith("phantom_test_")]:
            delattr(cls, name)


def _nation(db, **fields):
    from app_core import category_data
    from calculations.field_calculations import calculate_all_fields
    nation = {"_id": ObjectId(), "name": "Octofor", "temperament": "Neutral", "modifiers": []}
    calculated, breakdowns = calculate_all_fields(
        dict(nation), category_data["nations"]["schema"], "nation", return_breakdowns=True)
    nation.update(calculated)
    nation.update({"breakdowns": breakdowns, "job_details": {}, "land_unit_details": {},
                   "naval_unit_details": {}, "support_unit_details": {}, **fields})
    db["nations"].insert_one(nation)
    return nation


def _as_player(flask_app, view, path, **kwargs):
    with flask_app.test_request_context(path, **kwargs):
        g.user = {"id": "1", "is_admin": False}
        g.view_access_level = 10
        g.is_non_player_admin = True
        g.is_non_player_rp_mod = g.is_rp_mod = False
        return view("Octofor")


def _submit(flask_app, db, edit=None):
    """Open the edit page, change `edit`'s boxes, submit, and return the
    recorded (before, after)."""
    reader = _FormReader()
    reader.feed(_as_player(flask_app, nation_routes.edit_nation, "/nations/edit/Octofor"))
    data = MultiDict(reader.fields)
    for name, value in (edit or {}).items():
        data.setlist(name, [value])
    response = _as_player(flask_app, nation_routes.nation_edit_request,
                          "/nations/edit/Octofor/request", method="POST", data=data)
    assert getattr(response, "status_code", None) == 302, "the edit page was shown again instead of saving"
    change = db["changes"].find_one()
    return change["before_requested_data"], change["after_requested_data"]


def test_only_the_new_quest_is_recorded(db, flask_app):
    _nation(db,
            technologies={"advanced_numerals": {"researched": False, "investing": 0, "cost": 6.0},
                          "common_law": {"researched": True, "investing": 0, "cost": 4.0}},
            naval_units={"Scout Ship": 0, "Siege Ship": 0}, support_units={"Medieval Siege Weapon": 0})
    before, after = _submit(flask_app, db, {
        "progress_quests-0-quest_name": "Counter Counterfeits", "progress_quests-0-current_progress": "12",
        "progress_quests-0-required_progress": "20", "progress_quests-0-slot": "no_slot"})
    assert after["progress_quests"][0]["quest_name"] == "Counter Counterfeits"
    for field in ("technologies", "naval_units", "support_units", "land_units", "jobs"):
        assert field not in after, (before.get(field), after[field])


def test_calculated_tech_costs_are_whole_numbers():
    from helpers.change_helpers import _update_tech_costs
    nation = {"technology_cost_modifier": 1.0, "technologies": {
        "advanced_numerals": {"cost": 6.0}, "common_law": {"cost": 9.0, "cost_manually_set": True}}}
    _update_tech_costs(nation)
    whole = nation["technologies"]["advanced_numerals"]["cost"]
    assert isinstance(whole, int)
    nation["technology_cost_modifier"] = 1.5  # a fraction rounds up
    _update_tech_costs(nation)
    assert nation["technologies"]["advanced_numerals"]["cost"] == whole + 1
    assert nation["technologies"]["common_law"]["cost"] == 9


def test_tech_without_a_record_is_added_only_when_edited(db, flask_app):
    _nation(db, technologies={"common_law": {"researched": True, "investing": 0, "cost": 4}})
    after = _submit(flask_app, db, {"technologies-advanced_numerals-investing": "2"})[1]
    assert list(after["technologies"]) == ["advanced_numerals"]
    assert after["technologies"]["advanced_numerals"]["investing"] == 2


def test_real_tech_and_unit_edits_are_still_recorded(db, flask_app):
    _nation(db,
            technologies={"advanced_numerals": {"researched": False, "investing": 0, "cost": 6.0}},
            naval_unit_details={"phantom_test_galley": {"display_name": "Galley"}},
            naval_units={"phantom_test_galley": 3, "Scout Ship": 2})
    before, after = _submit(flask_app, db, {
        "technologies-advanced_numerals-investing": "2", "naval_units-phantom_test_galley": "0"})
    assert after["technologies"] == {"advanced_numerals": {"investing": 2}}
    assert (before["naval_units"], after["naval_units"]) == ({"phantom_test_galley": 3}, {"phantom_test_galley": 0})


def test_units_without_a_box_keep_their_count(db, flask_app):
    """Form classes keep the boxes of every nation edited since the site
    started, so another nation's units must not come back as 0 here."""
    from app_core import category_data
    from forms import form_generator
    with flask_app.test_request_context():
        form_generator.get_form("nations", category_data["nations"]["schema"], item={
            "naval_unit_details": {"phantom_test_frigate": {}}, "job_details": {"phantom_test_job": {}}})
    _nation(db, naval_units={"phantom_test_frigate": 5}, jobs={"phantom_test_job": 4})
    after = _submit(flask_app, db)[1]
    assert "naval_units" not in after and "jobs" not in after


@pytest.mark.parametrize("text, value", [("6", 6), ("6.0", 6), ("-3.0", -3), ("6.5", None), ("abc", None), ("", None)])
def test_whole_number_boxes(text, value):
    from forms import IntegerField, Form

    class Box(Form):
        n = IntegerField()
    result = Box(MultiDict({"n": text})).n.data
    assert result == value and not isinstance(result, float)
