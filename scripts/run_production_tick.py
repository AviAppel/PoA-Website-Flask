"""Entry point for running a tick on its own Heroku one-off dyno, isolated
from the web dyno's memory (see helpers/tick_helpers.py's
_launch_tick_dyno). Reads the pending request a web admin queued (which
tick function, which steps) from Mongo, then runs it through the exact same
_run_tick_guarded path the old in-process background thread used, so
tick_status heartbeats, the change-approval lockout, and error reporting
all behave identically regardless of which process actually ran the tick.

Run from the project root: python scripts/run_production_tick.py
"""
import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
os.chdir(_PROJECT_ROOT)

from app_core import app, mongo
from helpers.tick_helpers import tick, era_tick, _run_tick_guarded

_TARGETS = {"tick": (tick, "Tick"), "era_tick": (era_tick, "Era tick")}


def main():
    with app.app_context():
        request_doc = mongo.db.tick_status.find_one_and_delete({"_id": "pending_request"})
        if not request_doc:
            print("No pending tick request found in tick_status -- nothing to run.")
            sys.exit(1)

        kind = request_doc.get("kind", "tick")
        target, label = _TARGETS.get(kind, _TARGETS["tick"])
        form_data = request_doc.get("form_data", {})

        print(f"Running {label} (dyno-isolated) with form_data keys: {list(form_data.keys())}")
        _run_tick_guarded(target, form_data, label)
        print(f"{label} finished.")


if __name__ == "__main__":
    main()
