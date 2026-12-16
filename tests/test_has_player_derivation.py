"""
Regression tests for the "Player" temperament removal: nations.has_player
(calculations/field_calculations.py's _build_nation_calc_cache /
calculate_all_fields) replaces the old temperament=="Player" sentinel as
the single source of truth for "this nation has a real player", derived
from the same two conditions routes/admin_tool_routes.py's
_get_player_nation_ids already used: a ruling character with a linked
player account, or the nation's own "players" array (direct player
attribution without a ruling character).

Also covers: "Player" is fully gone from the AI-personality roll machinery
(app_core.py's temperament_enum/base_temperament_odds/
cultural_trait_temperament_modifiers), and temperament_tick/
reset_all_temperaments skip any nation with has_player=True regardless of
its actual temperament value.
"""
from unittest.mock import patch
from bson import ObjectId

import calculations.field_calculations as fc
import helpers.tick_helpers as th
from app_core import temperament_enum, base_temperament_odds, cultural_trait_temperament_modifiers


def _cache_patches(test_db):
    return (
        patch.object(fc, "mongo", type("M", (), {"db": test_db})()),
        patch.object(fc, "category_data", {
            "pops": {"database": test_db["pops"]},
            "characters": {"database": test_db["characters"], "schema": {"properties": {}}},
            "races": {"database": test_db["races"]},
        }),
    )


class TestHasPlayerDerivedFromRulingCharacter:
    def test_true_when_a_ruling_character_has_a_linked_player(self, test_db):
        nation_id = ObjectId()
        test_db["characters"].insert_one({
            "_id": ObjectId(), "ruling_nation_org": str(nation_id), "player": str(ObjectId()),
        })
        p1, p2 = _cache_patches(test_db)
        with p1, p2:
            cache = fc._build_nation_calc_cache({"_id": nation_id, "name": "Test Nation"})
        assert cache["has_player"] is True

    def test_false_when_a_ruling_character_has_no_player(self, test_db):
        nation_id = ObjectId()
        test_db["characters"].insert_one({
            "_id": ObjectId(), "ruling_nation_org": str(nation_id), "player": "",
        })
        p1, p2 = _cache_patches(test_db)
        with p1, p2:
            cache = fc._build_nation_calc_cache({"_id": nation_id, "name": "Test Nation"})
        assert cache["has_player"] is False

    def test_false_with_no_rulers_and_no_direct_players(self, test_db):
        nation_id = ObjectId()
        p1, p2 = _cache_patches(test_db)
        with p1, p2:
            cache = fc._build_nation_calc_cache({"_id": nation_id, "name": "Test Nation"})
        assert cache["has_player"] is False


class TestHasPlayerDerivedFromDirectPlayersArray:
    def test_true_from_the_nations_own_players_array_with_no_ruling_character(self, test_db):
        nation_id = ObjectId()
        p1, p2 = _cache_patches(test_db)
        with p1, p2:
            cache = fc._build_nation_calc_cache({
                "_id": nation_id, "name": "Test Nation", "players": ["some-player-id"],
            })
        assert cache["has_player"] is True

    def test_false_when_players_array_is_empty(self, test_db):
        nation_id = ObjectId()
        p1, p2 = _cache_patches(test_db)
        with p1, p2:
            cache = fc._build_nation_calc_cache({
                "_id": nation_id, "name": "Test Nation", "players": [],
            })
        assert cache["has_player"] is False


class TestPlayerSentinelRemovedFromRollMachinery:
    def test_player_not_in_temperament_enum(self):
        assert "Player" not in temperament_enum

    def test_player_not_in_base_temperament_odds(self):
        assert "Player" not in base_temperament_odds

    def test_player_not_in_any_cultural_trait_modifier(self):
        for trait, modifiers in cultural_trait_temperament_modifiers.items():
            assert "Player" not in modifiers, f"{trait} still has a Player entry"


class TestTemperamentRollsSkipPlayerNations:
    def test_temperament_tick_skips_a_has_player_nation_regardless_of_temperament(self):
        old_nation = {"has_player": True, "temperament": "Aggressive", "name": "Testland"}
        new_nation = dict(old_nation)
        result = th.temperament_tick(old_nation, new_nation, {})
        assert result == ""
        assert new_nation["temperament"] == "Aggressive"

    def test_reset_all_temperaments_skips_a_has_player_nation_regardless_of_temperament(self):
        old_nation = {"has_player": True, "temperament": "Curious", "name": "Testland"}
        new_nation = dict(old_nation)
        result = th.reset_all_temperaments(old_nation, new_nation, {})
        assert result == ""
        assert new_nation["temperament"] == "Curious"

    def test_temperament_tick_still_runs_for_a_non_player_nation(self, test_db):
        old_nation = {
            "has_player": False, "temperament": "Neutral", "name": "Testland",
            "sessions_since_temperament_change": 1, "primary_culture": "",
        }
        new_nation = dict(old_nation)
        with patch.object(th, "mongo", type("M", (), {"db": test_db})()), \
             patch.object(th, "random") as fake_random:
            fake_random.random.return_value = 0.0  # always below the change chance
            th.temperament_tick(old_nation, new_nation, {})
        assert "temperament_roll" in new_nation
