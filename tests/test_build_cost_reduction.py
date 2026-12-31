"""
The Cost Reduction modifier (build_cost_reduction) lowers what a nation's
districts, cities or both cost, for one resource or all of them. Reductions,
including the race traits' district_cost / city_cost, add up to at most 50%
off each resource.
"""
import re

import pytest

import calculations.field_calculations as fc
from app_core import category_data, json_data
from tests.test_nation_edit_phantom_changes import (  # noqa: F401 (db is a fixture)
    _as_player, _nation, _submit, db, nation_routes,
)

QUARRY = {"key": "quarry", "display_name": "Quarry", "category": "industry", "tier": 1, "modifiers": [],
          "cost": {"wood": 10, "money": 500, "iron": 3}, "synergies": [], "upgrades": []}


def _mod(value, build_type="district", resource="all"):
    return {"modifier_type": "build_cost_reduction", "build_type": build_type, "resource": resource,
            "value": value, "scope": "nation_self", "duration": -1, "source": "Test"}


def _calculated(*modifiers, **fields):
    nation = {"name": "Testland", "modifiers": list(modifiers), "districts": [], "jobs": {}, **fields}
    return fc.calculate_all_fields(nation, category_data["nations"]["schema"], "nation")


@pytest.fixture
def world(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(nation_routes, "_DISTRICT_CACHE", {})
    monkeypatch.setattr(fc, "_get_cached_district_defs_by_key", lambda: {"quarry": QUARRY})
    db["district_defs"].insert_one(dict(QUARRY))
    db["district_categories"].insert_one({"key": "industry", "display_name": "Industry"})
    return db


class TestReducedCost:
    COST = {"wood": 10, "money": 500, "iron": 3}

    def _cost(self, *modifiers, build_type="district"):
        return fc.build_cost(_calculated(*modifiers), build_type, self.COST)

    def test_no_modifier_changes_nothing(self, db):  # noqa: F811
        assert self._cost() == self.COST

    def test_one_resource(self, db):  # noqa: F811
        assert self._cost(_mod(0.2, resource="wood")) == {"wood": 8, "money": 500, "iron": 3}

    def test_all_covers_every_resource_and_rounds_up(self, db):  # noqa: F811
        assert self._cost(_mod(0.2)) == {"wood": 8, "money": 400, "iron": 3}  # iron 2.4

    @pytest.mark.parametrize("build_type, district, city", [
        ("district", 8, 10), ("city", 10, 8), ("both", 8, 8)])
    def test_type(self, db, build_type, district, city):  # noqa: F811
        mod = _mod(0.2, build_type)
        assert self._cost(mod)["wood"] == district
        assert self._cost(mod, build_type="city")["wood"] == city

    def test_sources_add_up_to_at_most_half_for_each_resource(self, db):  # noqa: F811
        mods = [_mod(0.3), _mod(0.1, "both"), _mod(0.4, resource="wood")]
        assert self._cost(*mods) == {"wood": 5, "money": 300, "iron": 2}

    def test_a_cost_increase_offsets_reductions_before_the_cap(self, db):  # noqa: F811
        assert self._cost(_mod(0.6), _mod(-0.2))["money"] == 300

    def test_race_traits_share_the_cap(self):
        def cost(**totals):
            nation = {"build_cost_reductions": fc.collect_build_cost_reductions(totals)}
            return [fc.build_cost(nation, t, {"money": 100})["money"] for t in ("district", "city")]
        assert cost(district_cost=-0.3, city_cost=-0.2) == [70, 80]      # Industrious
        assert cost(district_cost=0.2, city_cost=0.1) == [120, 110]      # Clumsy
        assert cost(district_cost=-0.3, city_cost=-0.2, both_all_cost_reduction=0.4) == [50, 50]

    def test_nation_without_saved_reductions(self):
        assert fc.build_cost(None, "district", {"wood": 4}) == {"wood": 4}
        assert fc.build_cost({"name": "Old"}, "city", None) == {}


def test_industrious_primary_race_reaches_the_nation(db):  # noqa: F811
    race = db["races"].insert_one({"name": "Dwarves", "positive_trait": "Industrious", "negative_trait": "None"})
    reductions = _calculated(primary_race=str(race.inserted_id))["build_cost_reductions"]
    assert reductions == {"district": {"all": 0.3}, "city": {"all": 0.2}}


def test_a_district_can_give_the_reduction(world, monkeypatch):
    giver = {**QUARRY, "modifiers": [_mod(0.2, "both", "stone")]}
    monkeypatch.setattr(fc, "_get_cached_district_defs_by_key", lambda: {"quarry": giver})
    nation = _calculated(districts=[{"_id": "q", "def_key": "quarry", "node": "", "upgrades": []}])
    assert fc.build_cost(nation, "district", {"stone": 10}) == {"stone": 8}


def test_resource_choices_are_all_general_and_unique_resources():
    fields = {f["key"]: f for f in json_data["modifier_types"]["build_cost_reduction"]["extra_fields"]}
    expected = [r["key"] for r in json_data["general_resources"] + json_data["unique_resources"]]
    assert [o["key"] for o in fields["resource"]["options"]] == ["all"] + expected


def test_edit_page_saves_and_shows_the_modifier(world, flask_app):
    _nation(world, modifiers=[_mod(0.2, "both", "stone")])
    html = _as_player(flask_app, nation_routes.edit_nation, "/nations/edit/Octofor")
    html = html if isinstance(html, str) else html.get_data(as_text=True)
    for value in ("both", "stone"):
        assert re.search(rf'<option value="{value}" selected>', html)
    after = _submit(flask_app, world, {"modifiers-0-build_type": "city", "modifiers-0-resource": "iron"})[1]
    saved = after["modifiers"][0]
    assert (saved["build_type"], saved["resource"]) == ("city", "iron")


def test_nation_page_shows_old_and_new_cost(world, flask_app):
    _nation(world, districts=[{"_id": "q", "def_key": "quarry", "node": "", "upgrades": []}],
            build_cost_reductions={"district": {"wood": 0.2}})
    html = _as_player(flask_app, nation_routes.nation_item, "/nations/item/Octofor")
    html = html if isinstance(html, str) else html.get_data(as_text=True)
    assert '<s class="muted">10</s> 8 Wood' in html and "500 Money" in html


def test_district_editor_keeps_the_type():
    from routes.district_def_routes import _ALL_EXTRA_KEYS
    assert "build_type" in _ALL_EXTRA_KEYS


def test_ai_plans_use_the_reduced_costs(monkeypatch):
    import helpers.ai_decision_helpers as ai
    monkeypatch.setitem(json_data, "cities", {"big": {"display_name": "Big", "cost": {"stone": 10, "money": 100}}})
    monkeypatch.setattr(ai, "_estimate_city_pop_cap", lambda city_type, *a: 9 if city_type == "big" else 1)
    nation = {"city_slots": 1, "cities": [{"type": "generic", "name": "Old"}], "technologies": {},
              "build_cost_reductions": {"city": {"all": 0.2, "stone": 0.2}}}
    plan = ai._select_best_city(nation, {}, world_city_coords=set())
    assert plan["cost"] == {"stone": 6, "money": 80}
