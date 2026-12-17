"""
"Player" was removed from the nations temperament enum when has_player
replaced it, but player nations saved before then still store
temperament "Player". Their edit page sends that stored value back (a
hidden input, since temperament is hidden for player nations), so every
save or change request failed with:

    Validation Error: 'Player' is not one of ['Neutral', 'Welcoming', ...]

nation_edit_request and nation_edit_approve now leave a retired
temperament out of the submitted data, which keeps the stored value.
"""
import importlib
import inspect

from app_core import category_data
from helpers.form_helpers import validate_form_with_jsonschema

nation_routes = importlib.import_module("routes.nation_routes")


def _schema():
    return category_data["nations"]["schema"]


def test_player_is_no_longer_an_allowed_temperament(flask_app):
    data = {"name": "Avalon", "temperament": "Player"}
    valid, error = validate_form_with_jsonschema(None, _schema(), data=data, partial=True)
    assert not valid and "'Player' is not one of" in error


def test_retired_temperament_is_dropped_and_then_validates(flask_app):
    data = {"name": "Avalon", "temperament": "Player", "money": 5}
    nation_routes._drop_retired_temperament(data, _schema())
    assert data == {"name": "Avalon", "money": 5}
    valid, error = validate_form_with_jsonschema(None, _schema(), data=data, partial=True)
    assert valid, error


def test_allowed_temperament_is_kept(flask_app):
    data = {"name": "Avalon", "temperament": "Curious"}
    nation_routes._drop_retired_temperament(data, _schema())
    assert data["temperament"] == "Curious"


def test_other_invalid_temperament_still_fails(flask_app):
    data = {"name": "Avalon", "temperament": "Grumpy"}
    nation_routes._drop_retired_temperament(data, _schema())
    valid, _ = validate_form_with_jsonschema(None, _schema(), data=data, partial=True)
    assert not valid


def test_missing_temperament_is_fine(flask_app):
    data = {"name": "Avalon"}
    nation_routes._drop_retired_temperament(data, _schema())
    assert data == {"name": "Avalon"}


def test_both_nation_save_routes_drop_it_before_validating():
    for route in (nation_routes.nation_edit_request, nation_routes.nation_edit_approve):
        src = inspect.getsource(inspect.unwrap(route))
        drop = src.index("_drop_retired_temperament(form_data, schema)")
        assert drop < src.index("validate_form_with_jsonschema("), route.__name__
