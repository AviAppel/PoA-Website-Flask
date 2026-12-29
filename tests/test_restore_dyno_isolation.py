"""
Tests for running a database restore on its own Heroku one-off dyno
(app_core.py's _launch_restore_dyno/restore_mongodb_async, plus
scripts/run_production_restore.py) instead of a background Thread inside
the same web dyno that also serves live traffic -- added after a real
incident where that thread's Mongo/CPU load starved the web dyno's other
gunicorn workers, causing an unrelated request's query to hang past
gunicorn's --timeout and get killed (WORKER TIMEOUT / SIGKILL on
/demographics_overview while a restore was running, 2026-12-29).

Mirrors tests/test_tick_dyno_isolation.py's structure for
helpers/tick_helpers.py's analogous tick-dyno isolation.
"""
from unittest.mock import patch, MagicMock

import app_core


def _fake_response(status_code, json_body=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body or {}
    resp.text = text
    return resp


class TestLaunchRestoreDynoFallsBackWithoutCredentials:
    def test_missing_both_env_vars_returns_false(self):
        with patch.dict("os.environ", {}, clear=False):
            for var in ("HEROKU_API_KEY", "HEROKU_APP_NAME"):
                app_core.os.environ.pop(var, None)
            launched, message = app_core._launch_restore_dyno(backup_path="backups/x.zip")
        assert launched is False
        assert "not configured" in message

    def test_missing_api_key_only_returns_false(self):
        with patch.dict("os.environ", {"HEROKU_APP_NAME": "path-of-ages-production"}, clear=False):
            app_core.os.environ.pop("HEROKU_API_KEY", None)
            launched, message = app_core._launch_restore_dyno(backup_path="backups/x.zip")
        assert launched is False


class TestLaunchRestoreDynoWithCredentials:
    def _env(self):
        return patch.dict("os.environ", {
            "HEROKU_API_KEY": "fake-token",
            "HEROKU_APP_NAME": "path-of-ages-production",
        }, clear=False)

    def test_success_returns_dyno_name_and_builds_s3_command(self):
        with self._env(), \
             patch("requests.post", return_value=_fake_response(201, {"name": "run.1234"})) as mock_post:
            launched, message = app_core._launch_restore_dyno(s3_key="backups/foo.zip", s3_bucket="my-bucket")

        assert launched is True
        assert "run.1234" in message
        _, kwargs = mock_post.call_args
        assert "path-of-ages-production" in mock_post.call_args[0][0]
        assert kwargs["headers"]["Authorization"] == "Bearer fake-token"
        command = kwargs["json"]["command"]
        assert command.startswith("python scripts/run_production_restore.py")
        assert "--s3-key backups/foo.zip" in command
        assert "--s3-bucket my-bucket" in command

    def test_backup_path_command_uses_backup_path_flag(self):
        with self._env(), \
             patch("requests.post", return_value=_fake_response(201, {"name": "run.5678"})) as mock_post:
            app_core._launch_restore_dyno(backup_path="backups/mongodb_backup_20261229.zip")

        command = mock_post.call_args.kwargs["json"]["command"]
        assert "--backup-path backups/mongodb_backup_20261229.zip" in command
        assert "--s3-key" not in command

    def test_backup_path_with_shell_metacharacters_is_quoted(self):
        import shlex
        dangerous_path = "backups/evil; rm -rf /.zip"
        with self._env(), \
             patch("requests.post", return_value=_fake_response(201, {"name": "run.1"})) as mock_post:
            app_core._launch_restore_dyno(backup_path=dangerous_path)

        command = mock_post.call_args.kwargs["json"]["command"]
        # The whole dangerous path must come through as a single quoted token,
        # not as separate unquoted shell words.
        assert f"--backup-path {shlex.quote(dangerous_path)}" in command

    def test_heroku_api_error_status_returns_false(self):
        with self._env(), \
             patch("requests.post", return_value=_fake_response(422, text="Invalid dyno size")):
            launched, message = app_core._launch_restore_dyno(backup_path="backups/x.zip")
        assert launched is False
        assert "422" in message

    def test_requests_exception_returns_false(self):
        with self._env(), \
             patch("requests.post", side_effect=ConnectionError("boom")):
            launched, message = app_core._launch_restore_dyno(backup_path="backups/x.zip")
        assert launched is False
        assert "boom" in message


class TestRestoreMongodbAsyncDynoVsThreadFallback:
    def test_uses_dyno_result_when_launch_succeeds(self):
        # app_core imports Thread directly (`from threading import Thread`),
        # so it must be patched on app_core itself, not the threading module.
        with patch.object(app_core, "_launch_restore_dyno", return_value=(True, "Restore dyno run.1 launched.")), \
             patch.object(app_core, "Thread") as mock_thread_cls:
            success, message = app_core.restore_mongodb_async(backup_path="backups/x.zip")
        assert success is True
        assert message == "Restore dyno run.1 launched."
        mock_thread_cls.assert_not_called()

    def test_falls_back_to_thread_when_launch_fails(self):
        with patch.object(app_core, "_launch_restore_dyno", return_value=(False, "not configured")):
            fake_thread = MagicMock()
            with patch.object(app_core, "Thread", return_value=fake_thread) as mock_thread_cls:
                success, message = app_core.restore_mongodb_async(backup_path="backups/x.zip")
        mock_thread_cls.assert_called_once()
        assert fake_thread.daemon is True
        fake_thread.start.assert_called_once()
        assert success is True
        assert "background" in message
