"""
Tests for scripts/run_production_tick.py's main() -- the entry point a
Heroku one-off dyno runs to execute a tick in isolation from the web dyno
(see helpers/tick_helpers.py's _launch_tick_dyno and
tests/test_tick_dyno_isolation.py). Covers picking the right target
function from the pending request's "kind", consuming (deleting) that
request so a re-run doesn't double-fire, and exiting cleanly when there's
nothing queued.
"""
from unittest.mock import patch

import pytest

import scripts.run_production_tick as rpt


class TestRunProductionTickMain:
    def test_no_pending_request_exits_without_running_anything(self, mock_mongo):
        with patch.object(rpt, "mongo", mock_mongo), \
             patch.object(rpt, "_run_tick_guarded") as mock_guarded:
            with pytest.raises(SystemExit):
                rpt.main()
        mock_guarded.assert_not_called()

    def test_tick_kind_dispatches_to_tick_with_its_form_data(self, mock_mongo):
        mock_mongo.db.tick_status.insert_one({
            "_id": "pending_request", "kind": "tick", "form_data": {"run_Nation Income Tick": "on"},
        })
        with patch.object(rpt, "mongo", mock_mongo), \
             patch.object(rpt, "_run_tick_guarded") as mock_guarded:
            rpt.main()
        mock_guarded.assert_called_once_with(rpt.tick, {"run_Nation Income Tick": "on"}, "Tick")

    def test_era_tick_kind_dispatches_to_era_tick(self, mock_mongo):
        mock_mongo.db.tick_status.insert_one({
            "_id": "pending_request", "kind": "era_tick", "form_data": {},
        })
        with patch.object(rpt, "mongo", mock_mongo), \
             patch.object(rpt, "_run_tick_guarded") as mock_guarded:
            rpt.main()
        mock_guarded.assert_called_once_with(rpt.era_tick, {}, "Era tick")

    def test_pending_request_is_consumed_not_left_for_a_re_run(self, mock_mongo):
        mock_mongo.db.tick_status.insert_one({
            "_id": "pending_request", "kind": "tick", "form_data": {},
        })
        with patch.object(rpt, "mongo", mock_mongo), patch.object(rpt, "_run_tick_guarded"):
            rpt.main()
        assert mock_mongo.db.tick_status.find_one({"_id": "pending_request"}) is None
