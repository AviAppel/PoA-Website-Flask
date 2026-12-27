"""
Editing a nation listed changes to modifiers nobody touched: the session tick
stores "Isolated Diplomatic Stance" with only a few details, and the edit form
submitted its defaults for the rest ("scaling: None → flat").
"""
import pytest

from helpers.change_helpers import _ignore_filled_in_modifier_defaults
from tests.test_nation_edit_phantom_changes import _nation, _submit, db  # noqa: F401

STANCE = {"_id": "abc123", "field": "stability_gain_chance", "value": 0.2, "duration": -1,
          "source": "Isolated Diplomatic Stance"}
FILLED_IN = {"scaling": "flat", "scaling_x": 1.0, "scope": "nation_self",
             "condition_scaling_x": 1.0, "condition_operator": ">="}


def test_untouched_modifier_is_not_recorded(db, flask_app):
    _nation(db, modifiers=[dict(STANCE)])
    before, after = _submit(flask_app, db)
    assert "modifiers" not in before and "modifiers" not in after


def test_an_edited_value_is_the_only_thing_recorded(db, flask_app):
    _nation(db, modifiers=[dict(STANCE)])
    before, after = _submit(flask_app, db, {"modifiers-0-value": "0.3"})
    [old], [new] = before["modifiers"], after["modifiers"]
    assert {k for k in {**old, **new} if old.get(k) != new.get(k)} == {"value"}
    assert new["value"] == 0.3


def test_a_new_condition_is_recorded_in_full(db, flask_app):
    _nation(db, modifiers=[dict(STANCE)])
    _, after = _submit(flask_app, db, {"modifiers-0-condition_scaling": "per_x_active_wars"})
    [new] = after["modifiers"]
    assert (new["condition_scaling"], new["condition_operator"], new["condition_scaling_x"]) == (
        "per_x_active_wars", ">=", 1)


def _filled_in(data_type, before=STANCE, list_name="modifiers", **submitted):
    after = {**before, **FILLED_IN, **submitted}
    _ignore_filled_in_modifier_defaults(data_type, {list_name: [before]}, {list_name: [after]})
    return {k: v for k, v in after.items() if k not in before or before[k] != v}


def test_other_choices_are_still_recorded():
    assert _filled_in("nations") == {}
    assert _filled_in("nations", scope="nation_vassals") == {"scope": "nation_vassals"}
    assert _filled_in("nations", scaling="per_x_active_wars") == {"scaling": "per_x_active_wars", "scaling_x": 1}


@pytest.mark.parametrize("data_type", ["artifacts", "wonders"])
def test_scope_is_recorded_where_a_missing_one_means_not_applied(data_type):
    assert _filled_in(data_type) == {"scope": "nation_self"}
    assert _filled_in("nations", list_name="external_modifiers") == {"scope": "nation_self"}


def test_going_back_to_a_default_is_recorded():
    before = {**STANCE, "scope": "nation_vassals", "scaling": "per_x_active_wars", "scaling_x": 2,
              "condition_operator": "<", "condition_scaling_x": 3}
    assert _filled_in("nations", before) == FILLED_IN


def test_a_new_modifier_keeps_its_defaults():
    new = {**STANCE, **FILLED_IN}
    after = {"modifiers": [dict(new)]}
    _ignore_filled_in_modifier_defaults("nations", {"modifiers": []}, after)
    assert after["modifiers"] == [new]
