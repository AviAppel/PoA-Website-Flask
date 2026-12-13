"""
Regression test: every nation edit request blanked the nation's district
session counters.

district_duration_tick (helpers/tick_helpers.py) tracks how many sessions
a district has existed with a legacy-format nation modifier, keyed by
"field" and with no modifier_type:

    {"field": "district_sessions_forge", "value": 3, "duration": -1,
     "source": "District: Forge"}

The modifier_table macro (templates/_modifier_macros.html) renders a
blank hidden input for every extra key the row's modifier type doesn't
use, to clear values left from a previously selected type, and "field"
is one of those keys. So the edit form submitted field="" for the
counter, and each nation edit request showed
"field: district_sessions_forge -> ''"; approving one broke the counter.

The macro now keeps the legacy "field" key's value. The other unused
keys are still blanked.
"""
import re

from werkzeug.datastructures import MultiDict
from wtforms import Form, FieldList, FormField

from forms import ModifierForm

COUNTER = {"field": "district_sessions_forge", "value": 3, "duration": -1, "source": "District: Forge"}


class _HolderForm(Form):
    modifiers = FieldList(FormField(ModifierForm), min_entries=0)


def _render(flask_app, modifiers_field):
    """Render the macro the way the nation edit page does (see
    test_modifier_form_legacy_field.py for why the context is passed in)."""
    from flask import render_template_string, g
    from app_core import json_data

    modifier_types = json_data.get("modifier_types", {})
    with flask_app.test_request_context():
        g.user = None
        return render_template_string(
            "{% from '_modifier_macros.html' import modifier_table with context %}"
            "{{ modifier_table(mods, [], field_name='modifiers', "
            "entity_source_type='nation', show_scaling=False) }}",
            mods=modifiers_field,
            modifier_types=modifier_types,
            sorted_modifier_types=sorted(modifier_types.items(), key=lambda x: x[1].get("name", x[0])),
            scope_definitions=json_data.get("scope_definitions", {}),
        )


def _hidden_inputs(html):
    return {
        name: value
        for name, value in re.findall(r'<input type="hidden" name="([^"]+)"[^>]*value="([^"]*)"', html)
    }


def _a_type_without_extra_fields():
    from app_core import json_data
    return next(
        key for key, data in json_data.get("modifier_types", {}).items()
        if not data.get("extra_fields")
    )


class TestModifierTableKeepsLegacyField:
    def test_counter_field_is_rendered_with_its_value(self, flask_app):
        html = _render(flask_app, _HolderForm(data={"modifiers": [COUNTER]}).modifiers)
        hidden = _hidden_inputs(html)
        assert hidden["modifiers-0-field"] == "district_sessions_forge"
        assert hidden["modifiers-0-resource"] == ""

    def test_counter_survives_an_edit_round_trip(self, flask_app):
        """Submit what the page rendered back through the form, as a
        player's edit request does: the counter keeps its field."""
        html = _render(flask_app, _HolderForm(data={"modifiers": [COUNTER]}).modifiers)
        formdata = MultiDict(_hidden_inputs(html))
        formdata["modifiers-0-value"] = "3"
        submitted = _HolderForm(formdata=formdata).data["modifiers"][0]
        assert submitted["field"] == "district_sessions_forge"

    def test_other_unused_keys_are_still_cleared(self, flask_app):
        """A typed modifier with stale keys from an earlier type: those keys
        are still blanked, and it has no "field" to keep."""
        modifier = {"modifier_type": _a_type_without_extra_fields(), "value": 1,
                    "resource": "iron", "job": "miner"}
        hidden = _hidden_inputs(_render(flask_app, _HolderForm(data={"modifiers": [modifier]}).modifiers))
        assert hidden["modifiers-0-resource"] == ""
        assert hidden["modifiers-0-job"] == ""
        assert hidden["modifiers-0-field"] == ""

    def test_dict_mode_keeps_the_field_too(self, flask_app):
        """The macro's plain-dict mode (district definitions) gets the same rule."""
        hidden = _hidden_inputs(_render(flask_app, [COUNTER]))
        assert hidden["modifiers-0-field"] == "district_sessions_forge"
        assert hidden["modifiers-0-resource"] == ""
