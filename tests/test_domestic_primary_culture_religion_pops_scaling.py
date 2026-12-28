"""
Tests for "per_x_domestic_primary_culture_pops" / "per_x_domestic_primary_religion_pops" --
counts of THIS nation's own pops matching its own primary_culture/primary_religion.

Distinct from the existing "_world" variants (primary_culture_pop_count/
primary_religion_pop_count in _build_nation_calc_cache), which count ALL
pops worldwide sharing that culture/religion, regardless of which nation
they belong to.
"""
from unittest.mock import patch
from bson import ObjectId

import mongomock

import calculations.field_calculations as fc
import calculations.scaling_methods as sm
from app_core import category_data

HUMAN = str(ObjectId())
ELVEN = str(ObjectId())
SUN_CULT = str(ObjectId())
MOON_CULT = str(ObjectId())


def _build_calc_cache(nation_overrides, own_pops, foreign_pops=None):
    client = mongomock.MongoClient()
    db = client["test"]
    nation_id = ObjectId()
    nation_doc = {"_id": nation_id, "name": "Testland", "modifiers": []}
    nation_doc.update(nation_overrides)
    db["nations"].insert_one(nation_doc)
    for pop in own_pops:
        db["pops"].insert_one({"nation": str(nation_id), **pop})
    for pop in foreign_pops or []:
        db["pops"].insert_one({"nation": str(ObjectId()), **pop})

    fake_mongo = type("FakeMongo", (), {"db": db})()
    with patch.object(fc, "mongo", fake_mongo), \
         patch("calculations.field_calculations.category_data", {
             **category_data,
             "pops": {**category_data["pops"], "database": db["pops"]},
             "races": {**category_data["races"], "database": db["races"]},
         }):
        nation_doc = db["nations"].find_one({"_id": nation_id})
        return fc._build_nation_calc_cache(nation_doc)


class TestDomesticPrimaryCultureReligionPopCountCache:
    def test_counts_only_own_pops_matching_primary_culture(self):
        cache = _build_calc_cache(
            {"primary_culture": HUMAN, "primary_religion": SUN_CULT},
            [{"race": "r1", "culture": HUMAN, "religion": SUN_CULT}] * 3
            + [{"race": "r1", "culture": ELVEN, "religion": SUN_CULT}],
        )
        assert cache["domestic_primary_culture_pop_count"] == 3

    def test_counts_only_own_pops_matching_primary_religion(self):
        cache = _build_calc_cache(
            {"primary_culture": HUMAN, "primary_religion": SUN_CULT},
            [{"race": "r1", "culture": HUMAN, "religion": SUN_CULT}] * 2
            + [{"race": "r1", "culture": HUMAN, "religion": MOON_CULT}],
        )
        assert cache["domestic_primary_religion_pop_count"] == 2

    def test_excludes_other_nations_pops_sharing_the_same_primary_identity(self):
        """Unlike primary_culture_pop_count (worldwide), foreign pops sharing
        this nation's primary culture/religion must not be counted."""
        cache = _build_calc_cache(
            {"primary_culture": HUMAN, "primary_religion": SUN_CULT},
            [{"race": "r1", "culture": HUMAN, "religion": SUN_CULT}],
            foreign_pops=[{"race": "r1", "culture": HUMAN, "religion": SUN_CULT}] * 5,
        )
        assert cache["domestic_primary_culture_pop_count"] == 1
        assert cache["domestic_primary_religion_pop_count"] == 1
        assert cache["primary_culture_pop_count"] == 6
        assert cache["primary_religion_pop_count"] == 6

    def test_no_primary_set_counts_zero(self):
        cache = _build_calc_cache(
            {},
            [{"race": "r1", "culture": HUMAN, "religion": SUN_CULT}],
        )
        assert cache["domestic_primary_culture_pop_count"] == 0
        assert cache["domestic_primary_religion_pop_count"] == 0


class TestDomesticPrimaryPopsScalingMethods:
    def test_registered_in_scaling_methods(self):
        assert sm.SCALING_METHODS.get("per_x_domestic_primary_culture_pops") is sm.per_x_domestic_primary_culture_pops
        assert sm.SCALING_METHODS.get("per_x_domestic_primary_religion_pops") is sm.per_x_domestic_primary_religion_pops

    def test_reads_domestic_primary_culture_pop_count_from_calc_cache(self):
        target = {"_calc_cache": {"domestic_primary_culture_pop_count": 10}}
        assert sm.per_x_domestic_primary_culture_pops(target, scaling_x=1) == 10
        assert sm.per_x_domestic_primary_culture_pops(target, scaling_x=5) == 2

    def test_reads_domestic_primary_religion_pop_count_from_calc_cache(self):
        target = {"_calc_cache": {"domestic_primary_religion_pop_count": 10}}
        assert sm.per_x_domestic_primary_religion_pops(target, scaling_x=1) == 10
        assert sm.per_x_domestic_primary_religion_pops(target, scaling_x=5) == 2

    def test_missing_cache_defaults_to_zero(self):
        assert sm.per_x_domestic_primary_culture_pops({}, scaling_x=1) == 0
        assert sm.per_x_domestic_primary_religion_pops({}, scaling_x=1) == 0
