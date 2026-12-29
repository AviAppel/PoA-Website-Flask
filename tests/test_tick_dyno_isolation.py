"""
Tests for running the tick on its own Heroku one-off dyno (helpers/
tick_helpers.py's _launch_tick_dyno/run_tick_async/run_era_tick_async,
plus scripts/run_production_tick.py) instead of a background Thread inside
the same web dyno that also serves live traffic -- added after a real
incident where that thread's memory, piled on top of concurrent request
traffic across 3 gunicorn workers, got the whole web dyno OOM-killed
mid-tick (stuck on "Recalculating Nations" with no heartbeat for 45+
minutes, see tick_status.last_result for that run).

_launch_tick_dyno must fall back cleanly (return False) whenever dyno
isolation isn't actually available -- missing Heroku API credentials
(local dev, tests) or a failed API call -- so run_tick_async/
run_era_tick_async can fall back to the old in-process Thread rather than
silently dropping the tick request.
"""
from unittest.mock import patch, MagicMock

import helpers.tick_helpers as th


def _fake_response(status_code, json_body=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body or {}
    resp.text = text
    return resp


class TestLaunchTickDynoFallsBackWithoutCredentials:
    def test_missing_both_env_vars_returns_false(self):
        with patch.dict("os.environ", {}, clear=False):
            for var in ("HEROKU_API_KEY", "HEROKU_APP_NAME"):
                th.os.environ.pop(var, None)
            launched, message = th._launch_tick_dyno("tick", {"run_Nation Income Tick": "on"})
        assert launched is False
        assert "not configured" in message

    def test_missing_api_key_only_returns_false(self):
        with patch.dict("os.environ", {"HEROKU_APP_NAME": "path-of-ages-production"}, clear=False):
            th.os.environ.pop("HEROKU_API_KEY", None)
            launched, message = th._launch_tick_dyno("tick", {})
        assert launched is False


class TestLaunchTickDynoWithCredentials:
    def _env(self):
        return patch.dict("os.environ", {
            "HEROKU_API_KEY": "fake-token",
            "HEROKU_APP_NAME": "path-of-ages-production",
        }, clear=False)

    def test_success_queues_request_and_returns_dyno_name(self, mock_mongo):
        with self._env(), \
             patch.object(th, "mongo", mock_mongo), \
             patch("requests.post", return_value=_fake_response(201, {"name": "run.1234"})) as mock_post:
            launched, message = th._launch_tick_dyno("tick", {"run_Nation Income Tick": "on"})

        assert launched is True
        assert "run.1234" in message
        # The pending request was actually queued for the dyno script to pick up.
        doc = mock_mongo.db.tick_status.find_one({"_id": "pending_request"})
        assert doc["kind"] == "tick"
        assert doc["form_data"] == {"run_Nation Income Tick": "on"}
        # The API call used the configured app/token and a size override.
        _, kwargs = mock_post.call_args
        assert "path-of-ages-production" in mock_post.call_args[0][0]
        assert kwargs["headers"]["Authorization"] == "Bearer fake-token"
        assert kwargs["json"]["command"] == "python scripts/run_production_tick.py"

    def test_era_tick_kind_is_stored_on_the_pending_request(self, mock_mongo):
        with self._env(), \
             patch.object(th, "mongo", mock_mongo), \
             patch("requests.post", return_value=_fake_response(201, {"name": "run.5678"})):
            th._launch_tick_dyno("era_tick", {})

        doc = mock_mongo.db.tick_status.find_one({"_id": "pending_request"})
        assert doc["kind"] == "era_tick"

    def test_heroku_api_error_status_returns_false(self, mock_mongo):
        with self._env(), \
             patch.object(th, "mongo", mock_mongo), \
             patch("requests.post", return_value=_fake_response(422, text="Invalid dyno size")):
            launched, message = th._launch_tick_dyno("tick", {})
        assert launched is False
        assert "422" in message

    def test_requests_exception_returns_false(self, mock_mongo):
        with self._env(), \
             patch.object(th, "mongo", mock_mongo), \
             patch("requests.post", side_effect=ConnectionError("boom")):
            launched, message = th._launch_tick_dyno("tick", {})
        assert launched is False
        assert "boom" in message

    def test_mongo_write_failure_returns_false_without_calling_heroku(self, mock_mongo):
        broken_mongo = MagicMock()
        broken_mongo.db.tick_status.update_one.side_effect = Exception("mongo down")
        with self._env(), patch.object(th, "mongo", broken_mongo), patch("requests.post") as mock_post:
            launched, message = th._launch_tick_dyno("tick", {})
        assert launched is False
        mock_post.assert_not_called()


class TestRunTickAsyncDynoVsThreadFallback:
    def test_uses_dyno_result_when_launch_succeeds(self):
        with patch.object(th, "_launch_tick_dyno", return_value=(True, "Tick dyno run.1 launched.")), \
             patch("threading.Thread") as mock_thread_cls:
            result = th.run_tick_async({})
        assert result == "Tick dyno run.1 launched."
        mock_thread_cls.assert_not_called()

    def test_falls_back_to_thread_when_launch_fails(self):
        with patch.object(th, "_launch_tick_dyno", return_value=(False, "not configured")):
            fake_thread = MagicMock()
            with patch("threading.Thread", return_value=fake_thread) as mock_thread_cls:
                result = th.run_tick_async({})
        mock_thread_cls.assert_called_once()
        assert fake_thread.daemon is True
        fake_thread.start.assert_called_once()
        assert "background" in result

    def test_era_tick_uses_dyno_result_when_launch_succeeds(self):
        with patch.object(th, "_launch_tick_dyno", return_value=(True, "Era tick dyno run.2 launched.")):
            result = th.run_era_tick_async({})
        assert result == "Era tick dyno run.2 launched."

    def test_era_tick_falls_back_to_thread_when_launch_fails(self):
        with patch.object(th, "_launch_tick_dyno", return_value=(False, "not configured")):
            fake_thread = MagicMock()
            with patch("threading.Thread", return_value=fake_thread) as mock_thread_cls:
                result = th.run_era_tick_async({})
        mock_thread_cls.assert_called_once()
        assert "background" in result
