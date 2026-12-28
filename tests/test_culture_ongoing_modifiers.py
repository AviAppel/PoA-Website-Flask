"""
Tests for cultures' new "modifiers" (Ongoing Modifiers) field -- the same
scope-based modifier system religions just got (see
test_religion_ongoing_modifiers.py) -- reaching every nation that has that
culture as its primary_culture, via nations.json's
external_calculation_requirements. Also covers the pre-existing
"external_modifiers" field, which wasn't wired to primary_culture before
either (religions.json's external_modifiers->primary_religion link
pre-dates this; cultures.json's never had an equivalent).
"""
from unittest.mock import MagicMock, patch
from bson import ObjectId

import mongomock

import calculations.field_calculations as fc
from app_core import category_data

NATIONS_SCHEMA = category_data["nations"]["schema"]


def _collect(db, entity_doc, schema, target_data_type):
    fake_mongo = MagicMock()
    fake_mongo.db = db
    with patch.object(fc, "mongo", fake_mongo):
        return fc.collect_external_requirements(entity_doc, schema, target_data_type)


def _totals(result):
    collected = {}
    for entry in result:
        for k, v in entry.items():
            collected[k] = collected.get(k, 0) + v
    return collected


class TestCultureOngoingModifiersReachPrimaryNation:
    def _setup(self, culture_doc_extra):
        client = mongomock.MongoClient()
        db = client["test"]
        culture_id = ObjectId()
        db["cultures"].insert_one({"_id": culture_id, "name": "Steppe Riders", **culture_doc_extra})
        nation_id = ObjectId()
        db["nations"].insert_one({"_id": nation_id, "name": "TestNation", "primary_culture": str(culture_id)})
        return db, db["nations"].find_one({"_id": nation_id})

    def test_unscoped_ongoing_modifier_reaches_nation(self):
        db, nation_doc = self._setup({
            "modifiers": [{"key": "land_attack", "value": 2, "duration": -1, "source": "Culture"}],
        })
        totals = _totals(_collect(db, nation_doc, NATIONS_SCHEMA, "nation"))
        assert totals.get("land_attack") == 2

    def test_mechanical_modifier_reaches_nation(self):
        db, nation_doc = self._setup({
            "external_modifiers": [{"type": "nation", "modifier": "karma", "value": 3}],
        })
        totals = _totals(_collect(db, nation_doc, NATIONS_SCHEMA, "nation"))
        assert totals.get("karma") == 3

    def test_both_modifier_types_combine(self):
        db, nation_doc = self._setup({
            "external_modifiers": [{"type": "nation", "modifier": "karma", "value": 3}],
            "modifiers": [{"key": "land_attack", "value": 2, "duration": -1, "source": "Culture"}],
        })
        totals = _totals(_collect(db, nation_doc, NATIONS_SCHEMA, "nation"))
        assert totals.get("karma") == 3
        assert totals.get("land_attack") == 2

    def test_no_culture_modifiers_contributes_nothing(self):
        db, nation_doc = self._setup({})
        totals = _totals(_collect(db, nation_doc, NATIONS_SCHEMA, "nation"))
        assert totals == {}


class TestCultureNationsScope:
    """The new "culture_nations" scope_definitions.json entry (target_type
    "nation") is honored the same way religion_nations is."""

    def _setup(self, modifier_extra):
        client = mongomock.MongoClient()
        db = client["test"]
        culture_id = ObjectId()
        db["cultures"].insert_one({
            "_id": culture_id, "name": "Steppe Riders",
            "modifiers": [{"key": "karma", "value": 4, "scope": "culture_nations", **modifier_extra}],
        })
        nation_id = ObjectId()
        db["nations"].insert_one({"_id": nation_id, "name": "TestNation", "primary_culture": str(culture_id)})
        return db, db["nations"].find_one({"_id": nation_id})

    def test_explicitly_scoped_modifier_reaches_nation(self):
        db, nation_doc = self._setup({})
        totals = _totals(_collect(db, nation_doc, NATIONS_SCHEMA, "nation"))
        assert totals.get("karma") == 4
