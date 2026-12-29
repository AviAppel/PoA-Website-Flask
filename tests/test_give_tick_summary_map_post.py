"""Tests for give_tick_summary's (helpers/tick_helpers.py) auto-post of the
current map image to Discord, added alongside the player-summary post --
runs for both tick() and era_tick() (which has no sections at all), and a
failure here must never raise or stop give_tick_summary from returning its
usual full_summary_path, since the tick has already fully committed by
this point.
"""
import os
from unittest.mock import patch

import helpers.tick_helpers as th


class TestGiveTickSummaryMapPost:
    def test_not_called_when_discord_map_channel_id_is_unset(self, mock_mongo, tmp_path, monkeypatch):
        monkeypatch.delenv("DISCORD_MAP_CHANNEL_ID", raising=False)
        with patch("helpers.tick_helpers.mongo", mock_mongo), \
             patch("helpers.tick_helpers.os.getcwd", return_value=str(tmp_path)), \
             patch("helpers.map_export_helpers.post_map_image_to_discord") as mock_post:
            th.give_tick_summary("player summary", "full summary")
        mock_post.assert_not_called()

    def test_called_when_discord_map_channel_id_is_set(self, mock_mongo, tmp_path, monkeypatch):
        monkeypatch.setenv("DISCORD_MAP_CHANNEL_ID", "999")
        with patch("helpers.tick_helpers.mongo", mock_mongo), \
             patch("helpers.tick_helpers.os.getcwd", return_value=str(tmp_path)), \
             patch("helpers.map_export_helpers.post_map_image_to_discord", return_value={"ok": True}) as mock_post:
            th.give_tick_summary("player summary", "full summary")
        mock_post.assert_called_once()

    def test_runs_even_with_no_sections_eg_era_tick(self, mock_mongo, tmp_path, monkeypatch):
        monkeypatch.setenv("DISCORD_MAP_CHANNEL_ID", "999")
        with patch("helpers.tick_helpers.mongo", mock_mongo), \
             patch("helpers.tick_helpers.os.getcwd", return_value=str(tmp_path)), \
             patch("helpers.map_export_helpers.post_map_image_to_discord", return_value={"ok": True}) as mock_post:
            th.give_tick_summary("player summary", "full summary", player_tick_summary_sections=None)
        mock_post.assert_called_once()

    def test_a_failed_post_does_not_raise_or_change_the_return_value(self, mock_mongo, tmp_path, monkeypatch):
        monkeypatch.setenv("DISCORD_MAP_CHANNEL_ID", "999")
        with patch("helpers.tick_helpers.mongo", mock_mongo), \
             patch("helpers.tick_helpers.os.getcwd", return_value=str(tmp_path)), \
             patch("helpers.map_export_helpers.post_map_image_to_discord",
                   return_value={"ok": False, "error": "missing_access_key"}):
            full_summary_path = th.give_tick_summary("player summary", "full summary")
        assert full_summary_path.endswith(".txt")
        assert os.path.exists(full_summary_path)

    def test_an_exception_inside_the_poster_does_not_propagate(self, mock_mongo, tmp_path, monkeypatch):
        monkeypatch.setenv("DISCORD_MAP_CHANNEL_ID", "999")
        with patch("helpers.tick_helpers.mongo", mock_mongo), \
             patch("helpers.tick_helpers.os.getcwd", return_value=str(tmp_path)), \
             patch("helpers.map_export_helpers.post_map_image_to_discord", side_effect=Exception("boom")):
            full_summary_path = th.give_tick_summary("player summary", "full summary")
        assert os.path.exists(full_summary_path)
