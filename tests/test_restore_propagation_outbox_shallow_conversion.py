"""
Regression test for app_core.restore_mongodb's handling of
propagation_outbox.

Context (2026-12-29 incident): a real restore spent most of its time on
propagation_outbox even though it only holds ~1,700 documents, because
each entry carries a full snapshot of the changed object in
"changed_object" (~94KB average) and restore_mongodb ran every document
through the DEEP recursive ObjectId converter -- recursing into that
whole blob on every entry. propagation_outbox was added to
_SHALLOW_ONLY_COLLECTIONS (same treatment "changes" already gets for its
before_data/after_data blobs) so only top-level reference fields
(_id, changed_object_id) get converted, and "changed_object"'s own
nested fields are restored exactly as they were in the backup -- which
every known reader of that blob already tolerates (e.g.
get_dependent_objects explicitly re-wraps whatever type a field value
happens to be with ObjectId(...) when it actually needs one).
"""
import json
import os
import tempfile
import zipfile
from unittest.mock import patch

from bson import ObjectId

import app_core


class FakeCollection:
    def __init__(self):
        self.docs = []
        self.insert_calls = []
        self.dropped = False

    def drop(self):
        self.dropped = True
        self.docs = []

    def insert_many(self, batch, ordered=False):
        self.insert_calls.append(list(batch))
        self.docs.extend(batch)


class FakeDB:
    def __init__(self):
        self.collections = {}

    def list_collection_names(self):
        return list(self.collections.keys())

    def __getitem__(self, name):
        return self.collections.setdefault(name, FakeCollection())


class FakeClient:
    def __init__(self, db):
        self._db = db

    def __getitem__(self, name):
        return self._db


def _restore_single_collection(collection_name, docs):
    tmp_dir = tempfile.mkdtemp()
    try:
        zip_path = os.path.join(tmp_dir, "backup.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr(f"testdb/{collection_name}.json", json.dumps(docs))

        fake_db = FakeDB()
        with patch.dict(os.environ, {"MONGO_URI": "mongodb://localhost/testdb"}), \
             patch("pymongo.MongoClient", return_value=FakeClient(fake_db)):
            success, message = app_core.restore_mongodb(backup_path=zip_path)
        return success, message, fake_db.collections[collection_name].docs
    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)


class TestPropagationOutboxShallowConversion:
    def test_top_level_changed_object_id_is_converted_to_objectid(self):
        changed_object_id = str(ObjectId())
        docs = [{
            "_id": str(ObjectId()),
            "status": "pending",
            "changed_data_type": "nation",
            "changed_object_id": changed_object_id,
            "changed_object": {"name": "Testland"},
        }]
        success, message, restored = _restore_single_collection("propagation_outbox", docs)

        assert success is True, message
        assert isinstance(restored[0]["_id"], ObjectId)
        assert isinstance(restored[0]["changed_object_id"], ObjectId)
        assert restored[0]["changed_object_id"] == ObjectId(changed_object_id)

    def test_nested_fields_inside_changed_object_are_left_as_strings(self):
        nested_ref_id = str(ObjectId())
        docs = [{
            "_id": str(ObjectId()),
            "status": "pending",
            "changed_data_type": "nation",
            "changed_object_id": str(ObjectId()),
            # A snapshot of a nation document -- its OWN _id and a
            # reference-style field, both 24-char hex strings. Before the
            # fix, the deep converter would turn both into ObjectId;
            # restore should now leave them exactly as backed up.
            "changed_object": {"_id": nested_ref_id, "primary_culture_id": nested_ref_id, "name": "Testland"},
        }]
        success, message, restored = _restore_single_collection("propagation_outbox", docs)

        assert success is True, message
        blob = restored[0]["changed_object"]
        assert blob["_id"] == nested_ref_id and isinstance(blob["_id"], str)
        assert blob["primary_culture_id"] == nested_ref_id and isinstance(blob["primary_culture_id"], str)

    def test_non_id_fields_are_unaffected(self):
        docs = [{
            "_id": str(ObjectId()),
            "status": "pending",
            "reason": "Dependency update",
            "attempts": 2,
            "changed_object": {"resource_storage": {"wood": 12}},
        }]
        success, message, restored = _restore_single_collection("propagation_outbox", docs)

        assert success is True, message
        assert restored[0]["status"] == "pending"
        assert restored[0]["reason"] == "Dependency update"
        assert restored[0]["attempts"] == 2
        assert restored[0]["changed_object"] == {"resource_storage": {"wood": 12}}


class TestChangesCollectionShallowConversionUnaffected:
    """Regression guard: extending _SHALLOW_ID_FIELDS/_SHALLOW_ONLY_COLLECTIONS
    for propagation_outbox must not change the existing "changes" behavior."""

    def test_target_is_still_converted_but_nested_blob_fields_are_not(self):
        target_id = str(ObjectId())
        nested_id = str(ObjectId())
        docs = [{
            "_id": str(ObjectId()),
            "target": target_id,
            "before_data": {"_id": nested_id, "name": "Old"},
            "after_data": {"_id": nested_id, "name": "New"},
        }]
        success, message, restored = _restore_single_collection("changes", docs)

        assert success is True, message
        assert isinstance(restored[0]["target"], ObjectId)
        assert restored[0]["target"] == ObjectId(target_id)
        assert restored[0]["before_data"]["_id"] == nested_id and isinstance(restored[0]["before_data"]["_id"], str)
