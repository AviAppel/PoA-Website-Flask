"""
Tests for routes/admin_tool_routes.py's download_database_backup -- lets an
admin download one of the S3-stored full-database backup zips (listed on
the Database Management page) straight from the website, via a short-lived
presigned S3 URL rather than proxying the (potentially large) zip's bytes
through this Flask process.
"""
import importlib
import os
from unittest.mock import patch, MagicMock

import pytest

# See tests/test_assimilation_tool.py for why this must come from
# sys.modules rather than `import routes.admin_tool_routes` directly --
# routes/__init__.py rebinds that package attribute to the Blueprint object.
atr = importlib.import_module("routes.admin_tool_routes")

_ENV = {
    "S3_BUCKET_NAME": "test-bucket",
    "AWS_ACCESS_KEY_ID": "test-key",
    "AWS_SECRET_ACCESS_KEY": "test-secret",
}


@pytest.fixture(autouse=True)
def _ensure_routes_registered(flask_app):
    """url_for("admin_tool_routes.*") (used by the route's own redirects)
    is only wired up by app.py's top-level register_routes(app, mongo,
    discord) -- the flask_app fixture imports app_core.app directly, which
    never runs that. Same pattern as test_nation_ownership_direct_attribution.py."""
    if "admin_tool_routes" not in flask_app.blueprints:
        from app_core import mongo, discord
        from routes import register_routes
        register_routes(flask_app, mongo, discord)


class TestDownloadDatabaseBackup:
    def _run(self, flask_app, s3_key):
        from flask import get_flashed_messages
        with flask_app.test_request_context(
            "/database_management/download", query_string={"s3_key": s3_key}
        ):
            response = atr.download_database_backup.__wrapped__()
            return response, get_flashed_messages(with_categories=True)

    def test_redirects_to_a_presigned_url(self, flask_app):
        fake_client = MagicMock()
        fake_client.generate_presigned_url.return_value = "https://s3.example.com/signed"
        with patch.dict(os.environ, _ENV, clear=False), \
             patch("boto3.client", return_value=fake_client):
            response, messages = self._run(flask_app, "backups/mongodb_backup_20261201_000000.zip")

        assert response.status_code == 302
        assert response.location == "https://s3.example.com/signed"
        fake_client.generate_presigned_url.assert_called_once_with(
            "get_object",
            Params={"Bucket": "test-bucket", "Key": "backups/mongodb_backup_20261201_000000.zip"},
            ExpiresIn=60,
        )
        assert messages == []

    @pytest.mark.parametrize("bad_key", [
        "tick_summaries/mongodb_backup_20261201_000000.zip",  # wrong prefix
        "backups/mongodb_backup_20261201_000000.txt",  # wrong extension
        "backups/some_other_file.zip",  # not a db backup
        "",
    ])
    def test_rejects_keys_outside_the_backup_listing_shape(self, flask_app, bad_key):
        fake_client = MagicMock()
        with patch.dict(os.environ, _ENV, clear=False), \
             patch("boto3.client", return_value=fake_client):
            response, messages = self._run(flask_app, bad_key)

        assert response.status_code == 302
        fake_client.generate_presigned_url.assert_not_called()
        assert any("Invalid backup file" in m for _, m in messages)

    def test_missing_s3_config_flashes_and_redirects(self, flask_app, monkeypatch):
        for var in ("S3_BUCKET_NAME", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
            monkeypatch.delenv(var, raising=False)
        response, messages = self._run(flask_app, "backups/mongodb_backup_20261201_000000.zip")
        assert response.status_code == 302
        assert any("S3 is not configured" in m for _, m in messages)

    def test_s3_error_flashes_and_redirects(self, flask_app):
        fake_client = MagicMock()
        fake_client.generate_presigned_url.side_effect = Exception("boom")
        with patch.dict(os.environ, _ENV, clear=False), \
             patch("boto3.client", return_value=fake_client):
            response, messages = self._run(flask_app, "backups/mongodb_backup_20261201_000000.zip")
        assert response.status_code == 302
        assert any("Error generating backup download link" in m for _, m in messages)
