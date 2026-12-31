"""
Changes to a nation's districts name the district, instead of showing its
item ID and key.
"""
import html
import importlib
import re

import pytest

import calculations.field_calculations as fc

DEFS = {
    "forge": {"key": "forge", "display_name": "Forge"},
    "war_college": {"key": "war_college", "display_name": "War College"},
}


def _district(item_id, def_key="", **fields):
    return {"_id": item_id, "type": "", "def_key": def_key, "node": "", "upgrades": [], **fields}


@pytest.fixture
def preview(flask_app, monkeypatch):
    monkeypatch.setattr(fc, "_get_cached_district_defs_by_key", lambda: DEFS)
    from app_core import category_data
    importlib.import_module("routes.change_routes")  # registers the macro's helper functions
    template = flask_app.jinja_env.from_string(
        '{% from "macros/pagination.html" import render_changes_preview %}'
        '{{ render_changes_preview(before, after, schema, {}, 10) }}')

    def render(before, after, field="districts", data_type="nations"):
        page = template.render(before={field: before}, after={field: after},
                               schema=category_data[data_type]["schema"])
        return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", page)).split())
    return render


def test_added_district_is_named(preview):
    text = preview([], [_district("23277315", "war_college", node="iron")])
    assert "Added: + War College node: iron" in text
    assert "23277315" not in text and "war_college" not in text


def test_added_empty_slot_says_so(preview):
    text = preview([_district("a", "forge")], [_district("a", "forge"), _district("37de4a73")])
    assert "Added: + Empty slot" in text
    assert "37de4a73" not in text


def test_removed_district_is_named(preview):
    text = preview([_district("a", "forge"), _district("b", "war_college")], [_district("a", "forge")])
    assert "Removed: - War College" in text


def test_filled_and_replaced_slots_show_both_names(preview):
    text = preview([_district("a"), _district("b", "forge")],
                   [_district("a", "forge"), _district("b", "war_college")])
    assert "~ Forge district: Empty slot → Forge" in text
    assert "~ War College district: Forge → War College" in text
    assert "def_key" not in text


def test_other_details_of_a_named_district_are_kept(preview):
    text = preview([_district("a", "forge", node="iron")], [_district("a", "forge", node="wood")])
    assert "~ Forge node: iron → wood" in text and "district:" not in text


def test_two_of_the_same_district_added_with_new_ids(preview):
    """With no matching IDs, a second Forge still counts as added."""
    text = preview([_district("a", "forge")], [_district("b", "forge"), _district("c", "forge")])
    assert text.count("+ Forge") == 2 and text.count("- Forge") == 1


def test_districts_without_ids(preview):
    before, after = _district("a"), _district("b", "forge")
    del before["_id"], after["_id"]
    text = preview([before], [after, dict(after)])
    assert "Item 1: district: Empty slot → Forge" in text
    assert "Item 2: district: Forge" in text


def test_deleted_definition_falls_back_to_the_key(preview):
    assert "+ Old Shrine" in preview([], [_district("a", "old_shrine")])


def test_legacy_district_type_is_named(preview):
    """Mercenary and merchant districts have a type and no def_key."""
    from app_core import json_data
    key, definition = next(iter(json_data["mercenary_districts"].items()))
    text = preview([], [{"_id": "a", "type": key}], data_type="mercenaries")
    assert f"+ {definition['display_name']}" in text


def test_other_lists_keep_their_labels(preview):
    text = preview([], [{"_id": "a", "name": "Harbor Watch", "type": "harbor"}], field="cities")
    assert "+ Harbor Watch name: Harbor Watch type: harbor" in text
    text = preview([], [{"_id": "b", "field": "strength", "value": 2}], field="modifiers")
    assert "+ strength" in text and "Empty slot" not in text
