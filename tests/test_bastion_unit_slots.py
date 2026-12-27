"""
The Bastion district has three unit slots. Each picked unit name gets +1
damage, retaliation, HP, morale and speed, and costs 25% less to recruit, to
the nearest whole number, while the Bastion's synergy is active.
"""
import pytest

import calculations.field_calculations as fc
from tests.test_nation_edit_phantom_changes import (  # noqa: F401 (db is a fixture)
    _as_player, _nation, _submit, db, nation_routes,
)

BASTION = {"key": "bastion", "display_name": "Bastion", "category": "warfare", "tier": 3,
           "modifiers": [], "synergies": [{"requirement": "iron", "modifiers": [], "node_active": True}]}
BARRACKS = {"key": "barracks", "display_name": "Barracks", "category": "warfare", "tier": 2, "modifiers": []}
FORGE = {"key": "forge", "display_name": "Forge", "category": "warfare", "tier": 1, "modifiers": []}


def _unit(name, era="Classical", cost=None, **fields):
    stats = {"hp": 8, "morale": 3, "damage": 2, "retaliation_damage": 1, "speed": 2, "armor": 1, **fields}
    doc = {"name": name, "era": era, "unit_type": "Land", "unit_class": "Melee", "melee": True, "attack": 0, "defense": 0}
    doc.update(stats)
    doc.update({f"has_{s}": True for s in stats})
    if cost is not None:
        doc.update(has_recruitment_cost=True, recruitment_cost=cost)
    return doc


@pytest.fixture
def world(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(nation_routes, "_DISTRICT_CACHE", {})
    monkeypatch.setattr(fc, "_unit_cache_local", type("Cache", (), {})())
    monkeypatch.setattr(fc, "_get_cached_district_defs_by_key",
                        lambda: {d["key"]: d for d in (BASTION, BARRACKS, FORGE)})
    db["district_defs"].insert_many([dict(d) for d in (BASTION, BARRACKS, FORGE)])
    db["district_categories"].insert_one({"key": "warfare", "display_name": "Warfare"})
    db["units"].insert_many([
        _unit("Light Infantry", cost=30), _unit("Light Infantry", era="Medieval", cost=50),
        _unit("Pikemen", cost=10), _unit("airship"), _unit("Slowpoke", speed=1, retaliation_damage=0),
        {"name": "General", "unit_class": "Ruler Unit", "unit_type": "Land"},
    ])
    return db


def _districts(*picks, support=True, node="iron", key="bastion"):
    bastion = {"_id": "b", "def_key": key, "node": node, "upgrades": []}
    bastion.update({f"unit_slot_{i}": p for i, p in enumerate(picks, 1)})
    return [bastion] + ([{"_id": "k", "def_key": "barracks", "upgrades": []}, {"_id": "f", "def_key": "forge", "upgrades": []}] if support else [])


def _details(districts, discount=0, **nation):
    mods = {"unit_recruitment_discount": discount}
    tagged = [{"label": "Law", "modifiers": mods}] if discount else []
    return fc.calculate_unit_details(
        {"name": "Testland", "districts": districts, **nation}, "land", mods, {}, {}, {}, {}, {}, tagged_sources=tagged)


STATS = ("damage", "retaliation_damage", "hp", "morale", "speed", "armor")


def _bonus(unit):
    return [unit["effective_stats"][s] - unit["base_stats"][s] for s in STATS]


class TestStats:
    def test_only_the_picked_era_gets_the_bonus(self, world):
        units = _details(_districts("Medieval Light Infantry"))
        assert _bonus(units["Medieval Light Infantry"]) == [1, 1, 1, 1, 1, 0]
        assert _bonus(units["Classical Light Infantry"]) == [0] * 6
        assert units["Classical Light Infantry"]["recruitment_cost"] == {"money": 30}
        assert _bonus(units["Pikemen"]) == [0] * 6
        assert units["Medieval Light Infantry"]["stat_breakdown"]["hp"] == [{"label": "Bastion (Chosen Unit)", "value": 1}]

    def test_eras_that_differ_in_unit_type_are_told_apart(self, world):
        """Support units are loaded separately, so there "Pikemen" has no era."""
        world["units"].insert_one({**_unit("Pikemen", era="Medieval"), "support": True})
        assert "Classical Pikemen" in nation_routes._bastion_unit_choices()
        fc._unit_cache_local.__dict__.clear()
        assert _bonus(_details(_districts("Classical Pikemen"))["Pikemen"]) == [1, 1, 1, 1, 1, 0]
        assert _bonus(_details(_districts("Medieval Pikemen"))["Pikemen"]) == [0] * 6

    def test_the_same_name_twice_counts_once(self, world):
        assert _bonus(_details(_districts("Pikemen", "Pikemen", ""))["Pikemen"]) == [1, 1, 1, 1, 1, 0]

    def test_all_three_slots_count(self, world):
        units = _details(_districts("Pikemen", "airship", "Classical Light Infantry"))
        assert all(units[u]["effective_stats"]["hp"] == 9 for u in ("Pikemen", "airship", "Classical Light Infantry"))

    def test_existing_double_the_base_cap_still_applies(self, world):
        assert _bonus(_details(_districts("Slowpoke"))["Slowpoke"]) == [1, 0, 1, 1, 1, 0]

    def test_nothing_without_the_supporting_districts(self, world):
        pikemen = _details(_districts("Pikemen", support=False))["Pikemen"]
        assert _bonus(pikemen) == [0] * 6 and pikemen["recruitment_cost"] == {"money": 10}

    def test_leftover_picks_on_another_district_do_nothing(self, world):
        assert _bonus(_details(_districts("Pikemen", key="forge"))["Pikemen"]) == [0] * 6


class TestRecruitCost:
    def test_quarter_off_to_the_nearest_whole_number(self, world):
        units = _details(_districts("Pikemen", "Classical Light Infantry", "Medieval Light Infantry"))
        assert units["Pikemen"]["recruitment_cost"] == {"money": 8}                     # 7.5
        assert units["Classical Light Infantry"]["recruitment_cost"] == {"money": 23}   # 22.5
        assert units["Medieval Light Infantry"]["recruitment_cost"] == {"money": 38}    # 37.5
        world["units"].update_one({"name": "Pikemen"}, {"$set": {"recruitment_cost": 11}})
        fc._unit_cache_local.__dict__.clear()
        assert _details(_districts("Pikemen"))["Pikemen"]["recruitment_cost"] == {"money": 8}  # 8.25, not 9

    def test_full_price_without_the_synergy(self, world):
        pikemen = _details(_districts("Pikemen", node=""))["Pikemen"]
        assert pikemen["recruitment_cost"] == {"money": 10} and _bonus(pikemen)[0] == 1

    def test_unpicked_units_keep_their_price(self, world):
        assert _details(_districts("airship"))["Pikemen"]["recruitment_cost"] == {"money": 10}

    def test_adds_to_other_discounts_up_to_the_cap(self, world):
        units = _details(_districts("Medieval Light Infantry"), discount=0.4)
        picked = units["Medieval Light Infantry"]
        assert picked["recruitment_cost"] == {"money": 25} and picked["recruitment_discount"] == 0.5
        labels = [row["label"] for row in picked["recruitment_cost_breakdown"]]
        assert "Bastion (Chosen Unit) Synergy" in labels and "Cap" in labels
        assert units["Pikemen"]["recruitment_cost"] == {"money": 6}

    def test_the_tile_decides_the_synergy(self, world):
        cache = {"_calc_cache": {"district_node_map": {"b": "iron"}}}
        assert _details(_districts("Pikemen", node=""), **cache)["Pikemen"]["recruitment_cost"] == {"money": 8}

    def test_nomads_need_iron_anywhere_in_territory(self, world):
        def cost(nodes):
            return fc.calculate_unit_details(
                {"districts": _districts("Pikemen", node=""), "_calc_cache": {"territory_node_counts": nodes}},
                "land", {}, {}, {}, {}, {"nomadic": 1}, {}, tagged_sources=[])["Pikemen"]["recruitment_cost"]["money"]
        assert (cost({"iron": 1}), cost({"wood": 1})) == (8, 10)


def _edit_page(flask_app):
    return _as_player(flask_app, nation_routes.edit_nation, "/nations/edit/Octofor")


class TestEditPage:
    def _start(self, world, *picks, key="bastion", **extra):
        _nation(world, district_slots=3, districts=[{**d, **(extra if d["_id"] == "b" else {})} for d in _districts(*picks, key=key)])

    def test_dropdowns_list_every_unit_in_order(self, world, flask_app):
        self._start(world, "Pikemen")
        html = _edit_page(flask_app)
        box = html.split('name="districts-0-unit_slot_1"')[1].split("</select>")[0]
        names = [part.split('"')[0] for part in box.split('<option value="')[1:]]
        assert names == ["", "airship", "Classical Light Infantry", "Medieval Light Infantry", "Pikemen", "Slowpoke"]
        assert '<option value="Pikemen" selected>' in box
        assert 'name="districts-0-unit_slot_3"' in html
        assert 'name="districts-1-unit_slot_1"' not in html

    def test_a_removed_unit_stays_picked(self, world, flask_app):
        self._start(world, "Old Unit")
        assert '<option value="Old Unit" selected>Old Unit (no longer exists)</option>' in _edit_page(flask_app)

    def test_picking_a_unit_records_only_that(self, world, flask_app):
        self._start(world)
        after = _submit(flask_app, world, {"districts-0-unit_slot_2": "Pikemen"})[1]
        assert [d for d in after["districts"] if any(k.startswith("unit_slot") for k in d)] == [
            {**after["districts"][0], "unit_slot_2": "Pikemen"}]
        assert "unit_slot_1" not in after["districts"][0]

    def test_clearing_a_unit_is_recorded(self, world, flask_app):
        self._start(world, "Pikemen", "airship")
        after = _submit(flask_app, world, {"districts-0-unit_slot_1": ""})[1]
        assert after["districts"][0]["unit_slot_1"] == ""

    def test_an_unrelated_edit_leaves_units_alone(self, world, flask_app):
        self._start(world, "Pikemen")
        assert "unit_slot" not in str(_submit(flask_app, world, {"infamy": "3"})[1])

    def test_replacing_the_bastion_clears_its_units(self, world, flask_app):
        self._start(world, "Pikemen")
        after = _submit(flask_app, world, {"districts-0-def_key": "forge", "districts-0-unit_slot_1": "Pikemen"})[1]
        assert after["districts"][0]["unit_slot_1"] == ""


def _card(flask_app, district, pending=None, node="iron", dd=BASTION):
    from flask import render_template_string
    with flask_app.test_request_context("/"):
        from flask import g
        g.user = None
        html = render_template_string(
            '{% from "_district_macros.html" import district_card with context %}'
            '{{ district_card(dd, node, [], district_instance=d, pend_district=p) }}', dd=dd, node=node, d=district, p=pending)
    return " ".join(html.split())


class TestCard:
    def test_shows_the_three_units(self, world, flask_app):
        html = _card(flask_app, _districts("Pikemen", "airship")[0])
        assert "1. <span class=\"dc-upg-name\">Pikemen</span>" in html
        assert "2. <span class=\"dc-upg-name\">airship</span>" in html
        assert "3. <span class=\"muted\">None</span>" in html

    def test_shows_requested_units(self, world, flask_app):
        html = _card(flask_app, _districts("Pikemen")[0], pending=_districts("airship")[0])
        assert '<span class="current-value">Pikemen</span> → <span class="pending-value">airship</span>' in html

    def test_other_districts_have_no_unit_slots(self, world, flask_app):
        html = _card(flask_app, {"def_key": "forge"}, dd=FORGE)
        assert "Units (" not in html and "Chosen Units" not in html
