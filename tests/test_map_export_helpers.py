"""Tests for helpers/map_export_helpers.py -- capturing the map page's
"?export_map=1" render via screenshotone.com and posting it to Discord
after every tick. Mirrors test_discord_post_helpers.py's "must never raise"
philosophy: a failure here must surface as {"ok": False, ...}, not an
exception, since it runs after the tick has already fully committed.
"""
import os
from unittest.mock import patch, MagicMock

import requests

import helpers.map_export_helpers as meh


def _fake_response(status_code, content=b"", json_body=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = content
    resp.text = text
    resp.json.return_value = json_body if json_body is not None else {}
    if json_body is None:
        resp.json.side_effect = ValueError("no json body")
    return resp


class TestDefaultAppBaseUrl:
    def test_prefers_explicit_app_base_url(self):
        with patch.dict(os.environ, {"APP_BASE_URL": "https://example.com/", "HEROKU_APP_NAME": "poa"}, clear=False):
            assert meh._default_app_base_url() == "https://example.com"

    def test_falls_back_to_heroku_app_name(self):
        with patch.dict(os.environ, {"HEROKU_APP_NAME": "path-of-ages-production"}, clear=False):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("APP_BASE_URL", None)
                assert meh._default_app_base_url() == "https://path-of-ages-production.herokuapp.com"

    def test_none_when_neither_is_set(self, monkeypatch):
        monkeypatch.delenv("APP_BASE_URL", raising=False)
        monkeypatch.delenv("HEROKU_APP_NAME", raising=False)
        assert meh._default_app_base_url() is None


class TestCaptureMapImage:
    def test_missing_access_key(self, monkeypatch):
        monkeypatch.delenv("SCREENSHOTONE_ACCESS_KEY", raising=False)
        image_bytes, error = meh.capture_map_image(app_base_url="https://example.com")
        assert image_bytes is None
        assert error == "missing_access_key"

    def test_missing_base_url(self, monkeypatch):
        monkeypatch.setenv("SCREENSHOTONE_ACCESS_KEY", "key")
        monkeypatch.delenv("APP_BASE_URL", raising=False)
        monkeypatch.delenv("HEROKU_APP_NAME", raising=False)
        image_bytes, error = meh.capture_map_image()
        assert image_bytes is None
        assert error == "missing_base_url"

    def test_successful_capture_returns_image_bytes(self, monkeypatch):
        monkeypatch.setenv("SCREENSHOTONE_ACCESS_KEY", "key")
        with patch.object(meh.requests, "get", return_value=_fake_response(200, content=b"\xff\xd8\xff")) as mock_get:
            image_bytes, error = meh.capture_map_image(app_base_url="https://example.com", width=1500)

        assert error is None
        assert image_bytes == b"\xff\xd8\xff"
        params = mock_get.call_args.kwargs["params"]
        assert params["access_key"] == "key"
        assert params["url"] == "https://example.com/map?export_map=1&width=1500"
        assert params["selector"] == "#map-export-image"
        assert params["wait_for_selector"] == "#map-export-image"

    def test_non_200_surfaces_error_message_from_json_body(self, monkeypatch):
        monkeypatch.setenv("SCREENSHOTONE_ACCESS_KEY", "key")
        with patch.object(
            meh.requests, "get",
            return_value=_fake_response(422, json_body={"error_message": "selector not found"}),
        ):
            image_bytes, error = meh.capture_map_image(app_base_url="https://example.com")
        assert image_bytes is None
        assert "422" in error and "selector not found" in error

    def test_non_200_falls_back_to_raw_text_when_not_json(self, monkeypatch):
        monkeypatch.setenv("SCREENSHOTONE_ACCESS_KEY", "key")
        with patch.object(meh.requests, "get", return_value=_fake_response(500, json_body=None, text="oops")):
            image_bytes, error = meh.capture_map_image(app_base_url="https://example.com")
        assert image_bytes is None
        assert "500" in error and "oops" in error

    def test_network_error_never_raises(self, monkeypatch):
        monkeypatch.setenv("SCREENSHOTONE_ACCESS_KEY", "key")
        with patch.object(meh.requests, "get", side_effect=requests.ConnectionError("boom")):
            image_bytes, error = meh.capture_map_image(app_base_url="https://example.com")
        assert image_bytes is None
        assert error.startswith("request_failed")


class TestCurrentSessionNumber:
    def test_reads_session_counter_from_global_modifiers(self, mock_mongo):
        mock_mongo.db.global_modifiers.insert_one({"name": "global_modifiers", "session_counter": 42})
        with patch("app_core.mongo", mock_mongo):
            assert meh._current_session_number() == 42

    def test_none_when_global_modifiers_does_not_exist(self, mock_mongo):
        with patch("app_core.mongo", mock_mongo):
            assert meh._current_session_number() is None


class TestPostMapImageToDiscord:
    def test_missing_channel(self, monkeypatch):
        monkeypatch.delenv("DISCORD_MAP_CHANNEL_ID", raising=False)
        result = meh.post_map_image_to_discord()
        assert result == {"ok": False, "error": "missing_channel"}

    def test_capture_failure_is_returned_without_posting(self, monkeypatch):
        monkeypatch.setenv("DISCORD_MAP_CHANNEL_ID", "999")
        with patch.object(meh, "capture_map_image", return_value=(None, "missing_access_key")), \
             patch("helpers.discord_post_helpers.post_discord_file") as mock_post_file:
            result = meh.post_map_image_to_discord()
        assert result == {"ok": False, "error": "missing_access_key"}
        mock_post_file.assert_not_called()

    def test_successful_capture_posts_the_file_with_session_number_in_content(self, monkeypatch):
        monkeypatch.setenv("DISCORD_MAP_CHANNEL_ID", "999")
        with patch.object(meh, "capture_map_image", return_value=(b"\xff\xd8\xff", None)), \
             patch.object(meh, "_current_session_number", return_value=42), \
             patch("helpers.discord_post_helpers.post_discord_file", return_value={"ok": True}) as mock_post_file:
            result = meh.post_map_image_to_discord(bot_token="tok")
        assert result == {"ok": True}
        mock_post_file.assert_called_once_with(
            "999", b"\xff\xd8\xff", "poa-map.jpg", content="**Map — Session 42**", bot_token="tok",
        )

    def test_unknown_session_number_still_posts_with_generic_content(self, monkeypatch):
        monkeypatch.setenv("DISCORD_MAP_CHANNEL_ID", "999")
        with patch.object(meh, "capture_map_image", return_value=(b"bytes", None)), \
             patch.object(meh, "_current_session_number", return_value=None), \
             patch("helpers.discord_post_helpers.post_discord_file", return_value={"ok": True}) as mock_post_file:
            meh.post_map_image_to_discord()
        assert mock_post_file.call_args.kwargs["content"] == "**Map**"

    def test_explicit_channel_overrides_env(self, monkeypatch):
        monkeypatch.setenv("DISCORD_MAP_CHANNEL_ID", "999")
        with patch.object(meh, "capture_map_image", return_value=(b"bytes", None)), \
             patch.object(meh, "_current_session_number", return_value=1), \
             patch("helpers.discord_post_helpers.post_discord_file", return_value={"ok": True}) as mock_post_file:
            meh.post_map_image_to_discord(channel_id="other-channel")
        assert mock_post_file.call_args.args[0] == "other-channel"
