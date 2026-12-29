"""Entry point for running a database restore on its own Heroku one-off
dyno, isolated from the web dyno (see app_core.py's _launch_restore_dyno).
Mirrors scripts/run_production_tick.py's isolation approach, but takes its
parameters as plain CLI args rather than a Mongo-queued request, since a
restore only ever has a couple of simple string params (unlike a tick's
many checkbox options).

Run from the project root:
    python scripts/run_production_restore.py --s3-key KEY --s3-bucket BUCKET
    python scripts/run_production_restore.py --backup-path PATH
"""
import argparse
import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
os.chdir(_PROJECT_ROOT)

from app_core import app, restore_mongodb, ensure_mongo_indexes


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backup-path", default=None)
    parser.add_argument("--backup-date", default=None)
    parser.add_argument("--s3-key", default=None)
    parser.add_argument("--s3-bucket", default=None)
    args = parser.parse_args()

    with app.app_context():
        success, message = restore_mongodb(
            backup_path=args.backup_path,
            backup_date=args.backup_date,
            s3_key=args.s3_key,
            s3_bucket=args.s3_bucket,
        )
        if success:
            ensure_mongo_indexes()
        print(f"Restore completed with {'success' if success else 'failure'}: {message}")
        if not success:
            sys.exit(1)


if __name__ == "__main__":
    main()
