"""Tests for helpers/archive_helpers.py's check_and_alert_database_storage,
added after the 2026-12-27 incident where the Atlas cluster silently hit
its storage quota and blocked all writes. Covers the threshold crossing,
the once-per-crossing hysteresis (no repeat emails while still over), the
reset once usage drops back under, and a failed send being retried.
"""
from unittest.mock import patch

import helpers.archive_helpers as ah


def _stats(data_mb):
    return {"dataSize": data_mb * 1024 * 1024}


class TestCheckAndAlertDatabaseStorage:
    def test_under_threshold_no_email_no_flag(self, mock_mongo):
        mock_mongo.db.command = lambda *a, **k: _stats(100)
        with patch("helpers.archive_helpers.mongo", mock_mongo), \
             patch("helpers.archive_helpers.send_storage_warning_email") as mock_send:
            summary = ah.check_and_alert_database_storage()

        assert "100.0 MB" in summary
        assert not mock_send.called
        assert mock_mongo.db.global_modifiers.find_one({"name": "global_modifiers"}) is None

    def test_over_threshold_sends_email_and_sets_flag(self, mock_mongo):
        mock_mongo.db.command = lambda *a, **k: _stats(470)  # 470/512 = ~92%
        with patch("helpers.archive_helpers.mongo", mock_mongo), \
             patch("helpers.archive_helpers.send_storage_warning_email", return_value=(True, "ok")) as mock_send:
            summary = ah.check_and_alert_database_storage()

        assert mock_send.called
        assert "Alert email sent" in summary
        gm = mock_mongo.db.global_modifiers.find_one({"name": "global_modifiers"})
        assert gm["storage_warning_sent"] is True

    def test_already_alerted_does_not_resend(self, mock_mongo):
        mock_mongo.db.global_modifiers.insert_one({"name": "global_modifiers", "storage_warning_sent": True})
        mock_mongo.db.command = lambda *a, **k: _stats(470)
        with patch("helpers.archive_helpers.mongo", mock_mongo), \
             patch("helpers.archive_helpers.send_storage_warning_email") as mock_send:
            summary = ah.check_and_alert_database_storage()

        assert not mock_send.called
        assert "Already alerted" in summary

    def test_usage_drops_back_under_clears_flag(self, mock_mongo):
        mock_mongo.db.global_modifiers.insert_one({"name": "global_modifiers", "storage_warning_sent": True})
        mock_mongo.db.command = lambda *a, **k: _stats(100)
        with patch("helpers.archive_helpers.mongo", mock_mongo), \
             patch("helpers.archive_helpers.send_storage_warning_email") as mock_send:
            ah.check_and_alert_database_storage()

        assert not mock_send.called
        gm = mock_mongo.db.global_modifiers.find_one({"name": "global_modifiers"})
        assert "storage_warning_sent" not in gm

    def test_failed_send_leaves_flag_unset_for_retry_next_tick(self, mock_mongo):
        mock_mongo.db.command = lambda *a, **k: _stats(470)
        with patch("helpers.archive_helpers.mongo", mock_mongo), \
             patch("helpers.archive_helpers.send_storage_warning_email", return_value=(False, "smtp down")):
            summary = ah.check_and_alert_database_storage()

        assert "FAILED to send" in summary
        gm = mock_mongo.db.global_modifiers.find_one({"name": "global_modifiers"})
        assert gm["storage_warning_sent"] is False

    def test_dbstats_failure_is_caught_not_raised(self, mock_mongo):
        def _boom(*a, **k):
            raise RuntimeError("connection refused")
        mock_mongo.db.command = _boom
        with patch("helpers.archive_helpers.mongo", mock_mongo):
            summary = ah.check_and_alert_database_storage()

        assert "Database storage check failed" in summary
