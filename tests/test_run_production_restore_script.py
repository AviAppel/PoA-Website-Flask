"""
Tests for scripts/run_production_restore.py's main() -- the entry point a
Heroku one-off dyno runs to execute a database restore in isolation from
the web dyno (see app_core.py's _launch_restore_dyno and
tests/test_restore_dyno_isolation.py). Covers CLI arg parsing/dispatch
to restore_mongodb, re-creating indexes only on success, and exiting
with a non-zero status on failure so the dyno's own exit code reflects it.
"""
import sys
from unittest.mock import patch

import pytest

import scripts.run_production_restore as rpr


class TestRunProductionRestoreMain:
    def test_s3_args_are_passed_through_to_restore_mongodb(self):
        with patch.object(sys, "argv", ["run_production_restore.py", "--s3-key", "backups/foo.zip", "--s3-bucket", "my-bucket"]), \
             patch.object(rpr, "restore_mongodb", return_value=(True, "ok")) as mock_restore, \
             patch.object(rpr, "ensure_mongo_indexes") as mock_indexes:
            rpr.main()
        mock_restore.assert_called_once_with(
            backup_path=None, backup_date=None, s3_key="backups/foo.zip", s3_bucket="my-bucket",
        )
        mock_indexes.assert_called_once()

    def test_backup_path_arg_is_passed_through(self):
        with patch.object(sys, "argv", ["run_production_restore.py", "--backup-path", "backups/x.zip"]), \
             patch.object(rpr, "restore_mongodb", return_value=(True, "ok")) as mock_restore, \
             patch.object(rpr, "ensure_mongo_indexes"):
            rpr.main()
        mock_restore.assert_called_once_with(
            backup_path="backups/x.zip", backup_date=None, s3_key=None, s3_bucket=None,
        )

    def test_failure_does_not_rebuild_indexes_and_exits_nonzero(self):
        with patch.object(sys, "argv", ["run_production_restore.py", "--backup-path", "backups/x.zip"]), \
             patch.object(rpr, "restore_mongodb", return_value=(False, "boom")), \
             patch.object(rpr, "ensure_mongo_indexes") as mock_indexes:
            with pytest.raises(SystemExit):
                rpr.main()
        mock_indexes.assert_not_called()

    def test_success_exits_cleanly(self):
        with patch.object(sys, "argv", ["run_production_restore.py", "--backup-path", "backups/x.zip"]), \
             patch.object(rpr, "restore_mongodb", return_value=(True, "ok")), \
             patch.object(rpr, "ensure_mongo_indexes"):
            rpr.main()  # must not raise
