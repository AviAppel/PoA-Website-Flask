"""
Tests for religions' new "modifiers" (Ongoing Modifiers) field -- the same
scope-based modifier system already used by regions/wonders -- reaching every
nation that has that religion as its primary_religion, via nations.json's
external_calculation_requirements (mirrors how primary_religion's existing
"external_modifiers" already apply, see test_wonder_active_toggle_modifiers.py
for the analogous wonder-side pattern).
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


class TestReligionOngoingModifiersReachPrimaryNation:
    def _setup(self, religion_doc_extra):
        client = mongomock.MongoClient()
        db = client["test"]
        religion_id = ObjectId()
        db["religions"].insert_one({"_id": religion_id, "name": "Sun Worship", **religion_doc_extra})
        nation_id = ObjectId()
        db["nations"].insert_one({"_id": nation_id, "name": "TestNation", "primary_religion": str(religion_id)})
        return db, db["nations"].find_one({"_id": nation_id})

    def test_unscoped_ongoing_modifier_reaches_nation(self):
        db, nation_doc = self._setup({
            "modifiers": [{"key": "stability_gain_chance", "value": 5, "duration": -1, "source": "Religion"}],
        })
        totals = _totals(_collect(db, nation_doc, NATIONS_SCHEMA, "nation"))
        assert totals.get("stability_gain_chance") == 5

    def test_existing_mechanical_modifier_still_reaches_nation(self):
        db, nation_doc = self._setup({
            "external_modifiers": [{"type": "nation", "modifier": "karma", "value": 3}],
        })
        totals = _totals(_collect(db, nation_doc, NATIONS_SCHEMA, "nation"))
        assert totals.get("karma") == 3

    def test_both_modifier_types_combine(self):
        db, nation_doc = self._setup({
            "external_modifiers": [{"type": "nation", "modifier": "karma", "value": 3}],
            "modifiers": [{"key": "stability_gain_chance", "value": 5, "duration": -1, "source": "Religion"}],
        })
        totals = _totals(_collect(db, nation_doc, NATIONS_SCHEMA, "nation"))
        assert totals.get("karma") == 3
        assert totals.get("stability_gain_chance") == 5

    def test_no_religion_modifiers_contributes_nothing(self):
        db, nation_doc = self._setup({})
        totals = _totals(_collect(db, nation_doc, NATIONS_SCHEMA, "nation"))
        assert totals == {}


class TestReligionNationsScope:
    """The new "religion_nations" scope_definitions.json entry (target_type
    "nation") is honored the same way region_nations/nation_vassals already
    are: an explicitly-scoped modifier reaches a nation target and is
    filtered out for any other target_data_type."""

    def _setup(self, modifier_extra):
        client = mongomock.MongoClient()
        db = client["test"]
        religion_id = ObjectId()
        db["religions"].insert_one({
            "_id": religion_id, "name": "Sun Worship",
            "modifiers": [{"key": "karma", "value": 4, "scope": "religion_nations", **modifier_extra}],
        })
        nation_id = ObjectId()
        db["nations"].insert_one({"_id": nation_id, "name": "TestNation", "primary_religion": str(religion_id)})
        return db, db["nations"].find_one({"_id": nation_id})

    def test_explicitly_scoped_modifier_reaches_nation(self):
        db, nation_doc = self._setup({})
        totals = _totals(_collect(db, nation_doc, NATIONS_SCHEMA, "nation"))
        assert totals.get("karma") == 4
