"""
Tests for routes/hex_map_routes.py's post_map_to_discord -- the manual
"retry posting the current map image to Discord" action, for when the
automatic post inside tick_helpers.give_tick_summary failed or was skipped
(missing screenshotone/Discord env vars, a transient failure, etc.) and an
admin wants to retry it without waiting for the next tick.
"""
import importlib
from unittest.mock import patch

hmr = importlib.import_module("routes.hex_map_routes")


class TestPostMapToDiscord:
    def _run(self, flask_app):
        with flask_app.test_request_context("/api/hex-map/post-map-to-discord", method="POST"):
            return hmr.post_map_to_discord.__wrapped__()

    def test_success_returns_ok_json(self, flask_app):
        with patch("helpers.map_export_helpers.post_map_image_to_discord", return_value={"ok": True}):
            response = self._run(flask_app)
        assert response.status_code == 200
        assert response.get_json() == {"ok": True, "message": "Posted to Discord"}

    def test_failure_returns_502_with_reason(self, flask_app):
        with patch("helpers.map_export_helpers.post_map_image_to_discord",
                   return_value={"ok": False, "error": "missing_access_key"}):
            response, status_code = self._run(flask_app)
        assert status_code == 502
        body = response.get_json()
        assert body["ok"] is False
        assert "missing_access_key" in body["message"]
