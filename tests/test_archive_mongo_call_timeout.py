"""
Regression tests for helpers/archive_helpers.py's per-call Mongo timeouts.

Context: a 2026-12-15 incident hung for 14.5+ hours on batch 1/8 of
archive_old_changes with no exception ever raised -- tick_status.running
stayed True forever because the hang never reached _run_tick_guarded's
except block. The per-batch find/delete_many and the migration
update_many had no timeout of their own (unlike the backlog id scan's
max_time_ms, and unlike app_core.upload_to_s3's own ThreadPoolExecutor
ceiling, added after a similar 2026-12-09 S3 hang). _run_with_timeout now
wraps every such call in the same hard wall-clock pattern, and records
which specific call was in flight via _set_archive_progress first -- so
the next hang is both caught quickly and localized precisely.
"""
import time
from unittest.mock import patch, MagicMock
from bson import ObjectId

import helpers.archive_helpers as ah


def _old_change(cutoff, status="Approved"):
    return {
        "_id": ObjectId(), "status": status, "session_number": cutoff - 1,
        "last_modified_time": "2026-01-01 00:00:00",
    }


class TestRunWithTimeout:
    def test_fast_call_returns_normally(self):
        assert ah._run_with_timeout("label", 5, lambda: 42) == 42

    def test_hung_call_raises_timeout_instead_of_blocking_forever(self):
        def _hang():
            time.sleep(0.3)

        start = time.monotonic()
        try:
            ah._run_with_timeout("the hung step", 0.05, _hang)
            assert False, "expected a TimeoutError"
        except TimeoutError as e:
            elapsed = time.monotonic() - start
            assert "the hung step" in str(e)
            assert "did not finish within 0.05 seconds" in str(e)
            assert elapsed < 2, "must not wait for the stuck worker thread"

    def test_records_progress_label_before_running(self, mock_mongo):
        with patch("helpers.archive_helpers.mongo", mock_mongo):
            ah._run_with_timeout("doing the thing", 5, lambda: None)

        doc = mock_mongo.db.tick_status.find_one({"_id": "current"})
        assert doc["current_item_label"] == "doing the thing"


class TestArchiveOldChangesMongoCallsAreBounded:
    def test_a_hung_batch_find_raises_a_labeled_timeout(self, mock_mongo):
        current_session = 20
        cutoff = current_session - ah.ARCHIVE_AFTER_N_SESSIONS
        mock_mongo.db.changes.insert_one(_old_change(cutoff))

        real_find = mock_mongo.db.changes.find

        def hanging_find(filter=None, *args, **kwargs):
            if filter and "$in" in filter.get("_id", {}):
                time.sleep(0.3)
            return real_find(filter, *args, **kwargs)

        with patch("helpers.archive_helpers.mongo", mock_mongo), \
             patch.object(mock_mongo.db.changes, "find", side_effect=hanging_find), \
             patch.object(ah, "_MONGO_BATCH_CALL_TIMEOUT_SECONDS", 0.05):
            try:
                ah.archive_old_changes(current_session)
                assert False, "expected the hung batch read to raise TimeoutError"
            except TimeoutError as e:
                assert "reading from MongoDB" in str(e)
                assert "batch 1/1" in str(e)

    def test_a_hung_delete_many_raises_a_labeled_timeout(self, mock_mongo):
        current_session = 20
        cutoff = current_session - ah.ARCHIVE_AFTER_N_SESSIONS
        mock_mongo.db.changes.insert_one(_old_change(cutoff))

        real_delete_many = mock_mongo.db.changes.delete_many

        def hanging_delete_many(*args, **kwargs):
            time.sleep(0.3)
            return real_delete_many(*args, **kwargs)

        with patch("helpers.archive_helpers.mongo", mock_mongo), \
             patch("helpers.archive_helpers.upload_to_s3", return_value=(True, "ok")), \
             patch("builtins.open", MagicMock()), \
             patch("os.remove"), \
             patch.object(mock_mongo.db.changes, "delete_many", side_effect=hanging_delete_many), \
             patch.object(ah, "_MONGO_BATCH_CALL_TIMEOUT_SECONDS", 0.05):
            try:
                ah.archive_old_changes(current_session)
                assert False, "expected the hung delete_many to raise TimeoutError"
            except TimeoutError as e:
                assert "deleting 1 docs from MongoDB" in str(e)

    def test_a_hung_migration_update_many_raises_a_labeled_timeout(self, mock_mongo):
        mock_mongo.db.changes.insert_one({
            "_id": ObjectId(), "status": "Approved", "last_modified_time": "2026-01-01 00:00:00",
        })

        real_update_many = mock_mongo.db.changes.update_many

        def hanging_update_many(*args, **kwargs):
            time.sleep(0.3)
            return real_update_many(*args, **kwargs)

        with patch("helpers.archive_helpers.mongo", mock_mongo), \
             patch.object(mock_mongo.db.changes, "update_many", side_effect=hanging_update_many), \
             patch.object(ah, "_MONGO_UNBOUNDED_CALL_TIMEOUT_SECONDS", 0.05):
            try:
                ah.archive_old_changes(current_session=20)
                assert False, "expected the hung migration step to raise TimeoutError"
            except TimeoutError as e:
                assert "stamping legacy changes with session_number" in str(e)

    def test_normal_run_still_succeeds_with_the_real_timeouts_in_place(self, mock_mongo):
        """Sanity check that wrapping every call in a timeout doesn't change
        behavior for the ordinary, healthy case."""
        current_session = 20
        cutoff = current_session - ah.ARCHIVE_AFTER_N_SESSIONS
        mock_mongo.db.changes.insert_one(_old_change(cutoff))

        with patch("helpers.archive_helpers.mongo", mock_mongo), \
             patch("helpers.archive_helpers.upload_to_s3", return_value=(True, "ok")), \
             patch("builtins.open", MagicMock()), \
             patch("os.remove"):
            message = ah.archive_old_changes(current_session)

        assert "Archived 1 changes" in message
        assert mock_mongo.db.changes.count_documents({}) == 0
