"""Standalone entrypoint for helpers.archive_helpers.check_and_alert_database_storage,
for running on a schedule independent of the session tick (e.g. via Heroku
Scheduler) -- ticks are triggered manually by an admin, so storage could
otherwise climb unnoticed between ticks (every non-pending player change
request grows the `changes` collection, tick or no tick).

Run from the project root: python scripts/check_database_storage.py
"""
from helpers.archive_helpers import check_and_alert_database_storage


def main():
    print(check_and_alert_database_storage())


if __name__ == "__main__":
    main()
