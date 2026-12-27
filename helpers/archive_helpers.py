import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from bson import json_util
from app_core import mongo, upload_to_s3, _S3_SMALL_FILE_UPLOAD_TIMEOUT_SECONDS, send_storage_warning_email

# Number of sessions (ticks) of non-pending changes to retain.
# Changes approved/denied more than this many sessions ago will be
# exported to S3 and deleted from MongoDB on each tick.
#
# Kept low deliberately: `changes` is the largest collection in the DB by
# far (each non-pending change is a full before/after document snapshot,
# tens of KB each) and its size directly drives how long the nightly
# backup's dump phase takes — every session's worth left unarchived is
# ~2,000+ extra documents the backup has to read. At 20 this collection
# was on track to grow to ~4x its size at 5. Archived changes are still
# searchable via the admin "Archived Change Search" tool, so this is a
# storage/backup-speed tradeoff, not a data-loss one.
ARCHIVE_AFTER_N_SESSIONS = 5

# Caps how many documents a single archive_old_changes call will export,
# oldest-eligible-session first. Without this, a backlog that's grown
# large (e.g. from several prior ticks failing to reach/complete this step
# — exactly what happened leading up to this) makes one run's export file
# arbitrarily large, which in turn makes the S3 upload arbitrarily slow —
# indistinguishable from a true hang on a heartbeat with no progress
# logging inside this function. Same bounded-cost-per-run idea as
# tick_helpers.py's _COMMIT_CHUNK_SIZE: any backlog bigger than this just
# takes a few more ticks to fully clear, instead of one tick paying for
# all of it (and risking never finishing at all).
_ARCHIVE_MAX_DOCS_PER_RUN = 2000

# How many full change documents are read from Mongo / written to a file /
# uploaded to S3 / deleted at once within a single archive_old_changes
# call. On 2026-11-30 the "reading backlog from MongoDB" step — which used
# to materialize up to _ARCHIVE_MAX_DOCS_PER_RUN full before/after document
# snapshots into one Python list before writing anything — froze exactly
# when the dyno restarted (tick_status's heartbeat stopped updating within
# 3 minutes of the dyno's recorded boot time), almost certainly an R14 OOM
# kill: a hard process kill never reaches the try/except in
# _run_tick_guarded that would otherwise mark the tick failed, so
# tick_status was left claiming running=True indefinitely. Processing in
# small batches — mirroring scripts/archive_old_changes.py's manual
# equivalent, which already used this pattern for the same memory reason —
# bounds how much of the backlog is ever held in memory at once, and means
# a crash mid-run only loses the one in-flight batch instead of starting
# the whole backlog over from scratch next time (every earlier batch was
# already uploaded and deleted).
_ARCHIVE_BATCH_SIZE = 250

# Hard wall-clock ceilings for the individual Mongo calls in this module
# that had no timeout at all before 2026-12-15: the per-batch find and
# delete_many, and the one-time migration update_many. pymongo's own
# socketTimeoutMS (180s, see app_core.py's MongoClient config) bounds a
# single socket read/write, but the 2026-12-15 incident hung for 14.5+
# hours on batch 1/8 with no exception ever raised -- stuck earlier in the
# run than the 2026-12-09 S3-upload incident, which turned out to be a
# stuck worker thread/future inside boto3's TransferManager rather than a
# plain socket hang (see app_core.upload_to_s3's own comment). Given the
# driver can apparently wedge the same way, these calls get the identical
# ThreadPoolExecutor + future.result(timeout=...) hard ceiling, one layer
# below socketTimeoutMS, so a genuinely-stuck call fails cleanly and
# visibly (propagating out of archive_old_changes into _run_tick_guarded's
# except block, which classifies and reports it) instead of pinning the
# tick's background thread -- and tick_status.running -- indefinitely.
#
# Two tiers: the per-batch calls only ever touch <= _ARCHIVE_BATCH_SIZE
# documents, so 90s is already generous; the backlog id scan and the
# migration update_many can legitimately touch the whole collection, so
# they get a longer ceiling matching the backlog scan's own existing
# max_time_ms server-side budget below.
_MONGO_BATCH_CALL_TIMEOUT_SECONDS = 90
_MONGO_UNBOUNDED_CALL_TIMEOUT_SECONDS = 300


def _run_with_timeout(label, timeout_seconds, func, *args, **kwargs):
    """Run one blocking Mongo call with a hard wall-clock ceiling,
    recording `label` as the archive-progress heartbeat first.

    This is the actual payoff for future incidents: if this hangs again,
    tick_status.last_result will name the exact call that was in flight
    (e.g. "archiving batch 1/8: deleting 250 docs from MongoDB") instead of
    only "stuck somewhere in Archiving Old Changes" -- which is as far as
    the 2026-12-15 incident could ever be pinned down after the fact.

    Deliberately not `with ThreadPoolExecutor(...)`: that blocks on exit
    until the stuck worker finishes, defeating the point entirely.
    shutdown(wait=False) lets this return as soon as the ceiling is hit;
    the one leaked worker thread, if the call truly never returns, is
    harmless and goes away on the next dyno restart (same trade-off
    app_core.upload_to_s3 already makes).
    """
    _set_archive_progress(label)
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(func, *args, **kwargs)
        try:
            return future.result(timeout=timeout_seconds)
        except TimeoutError:
            raise TimeoutError(f"{label} did not finish within {timeout_seconds} seconds")
    finally:
        executor.shutdown(wait=False)


def _set_archive_progress(label):
    """Best-effort heartbeat update so a hang inside this function shows
    which sub-step it's actually in (read / write / upload / delete)
    instead of leaving tick_status stuck on the bare "Archiving Old
    Changes" step with no further detail — the exact blind spot that made
    this function indistinguishable from "just slow" vs. "truly hung" when
    it was first instrumented only from the outside. Mirrors
    tick_helpers.py's _log_tick_item_progress fields directly rather than
    importing it, to avoid a circular import (tick_helpers imports this
    module)."""
    try:
        mongo.db.tick_status.update_one(
            {"_id": "current"},
            {"$set": {
                "current_item_label": label,
                "current_item_updated_at": datetime.now(timezone.utc),
            }},
            upsert=True,
        )
    except Exception:
        pass


# Atlas-enforced cap for the current (shared M0) cluster tier -- see the
# 2026-12-27 incident this is a direct response to: dataSize is the metric
# Atlas measures a shared-tier cluster's quota against (confirmed against
# the "over your space quota" error, which fired while dataSize was still
# under storageSize+indexSize's own accounting). Override via env var if
# the cluster tier ever changes rather than editing this.
MONGO_STORAGE_QUOTA_MB = float(os.getenv("MONGO_STORAGE_QUOTA_MB", "512"))

# Warn well before the hard cap: Atlas doesn't just slow down near the
# limit, it blocks ALL writes (including the deletes this module's own
# archiving relies on) the moment the cluster goes over, so 90% is meant
# to leave real runway to react rather than being a last-minute alert.
MONGO_STORAGE_WARNING_THRESHOLD = float(os.getenv("MONGO_STORAGE_WARNING_THRESHOLD", "0.9"))


def check_and_alert_database_storage():
    """Check current Mongo storage usage against MONGO_STORAGE_QUOTA_MB and
    email a warning (helpers.archive_helpers -> app_core.send_storage_warning_email)
    the first time usage crosses MONGO_STORAGE_WARNING_THRESHOLD.

    The warning fires once per crossing: a `storage_warning_sent` flag on
    global_modifiers is set once it's actually been emailed, and cleared
    again once usage drops back under the threshold -- so a tick-by-tick
    usage level sitting right at the line doesn't re-send an email every
    single tick. If sending the email itself fails, the flag is left
    unset so the next tick retries rather than silently giving up.

    Called once per tick (see helpers/tick_helpers.py's tick()) -- the
    same cadence archive_old_changes already runs on, so a tick that's
    actively trimming the backlog also re-checks whether that was enough.
    Returns a short string for the tick summary; never raises (a failure
    here should never be allowed to fail an otherwise-successful tick).
    """
    try:
        stats = mongo.db.command("dbStats")
        used_mb = stats["dataSize"] / (1024 * 1024)
        pct = used_mb / MONGO_STORAGE_QUOTA_MB
        summary = f"Database Storage: {used_mb:.1f} MB / {MONGO_STORAGE_QUOTA_MB:.0f} MB ({pct * 100:.0f}%)."

        gm = mongo.db.global_modifiers.find_one({"name": "global_modifiers"}, {"storage_warning_sent": 1}) or {}
        already_sent = bool(gm.get("storage_warning_sent"))

        if pct >= MONGO_STORAGE_WARNING_THRESHOLD:
            if already_sent:
                summary += " (Already alerted this crossing.)"
            else:
                success, message = send_storage_warning_email(used_mb, MONGO_STORAGE_QUOTA_MB, pct)
                mongo.db.global_modifiers.update_one(
                    {"name": "global_modifiers"}, {"$set": {"storage_warning_sent": success}}, upsert=True,
                )
                summary += " Alert email sent." if success else f" Alert email FAILED to send ({message})."
        elif already_sent:
            mongo.db.global_modifiers.update_one(
                {"name": "global_modifiers"}, {"$unset": {"storage_warning_sent": ""}},
            )

        return summary
    except Exception as e:
        return f"Database storage check failed: {e}"


def archive_old_changes(current_session):
    """Export old non-pending changes to S3 then delete them from MongoDB.

    Called automatically at the end of each tick.  Returns a short summary
    string suitable for appending to the tick summary.
    """
    # Migration step: stamp session_number = current_session - 1 on any
    # existing non-pending changes that predate this feature.  This means
    # they will survive ARCHIVE_AFTER_N_SESSIONS more ticks before being
    # archived rather than being swept up immediately.
    _run_with_timeout(
        "stamping legacy changes with session_number",
        _MONGO_UNBOUNDED_CALL_TIMEOUT_SECONDS,
        mongo.db.changes.update_many,
        {"status": {"$ne": "Pending"}, "session_number": {"$exists": False}},
        {"$set": {"session_number": current_session - 1}},
    )

    cutoff = current_session - ARCHIVE_AFTER_N_SESSIONS
    # Projected to _id only: this read's whole job is deciding WHICH
    # documents are eligible, not fetching their (potentially large) full
    # before/after bodies — that happens per-batch below instead, so this
    # step's own memory footprint stays tiny regardless of how big the
    # backlog has grown.
    #
    # allow_disk_use: a backlog grown large enough (e.g. from prior ticks
    # failing to fully archive it) can make this sort exceed MongoDB's
    # 32MB in-memory sort limit outright (QueryExceededMemoryLimitNoDiskUseAllowed)
    # rather than just running slowly — a real production failure, not a
    # hypothetical one. The session_number index above (see
    # app_core.ensure_mongo_indexes) should make this unnecessary once
    # built, but costs nothing when the index already covers the sort.
    #
    # max_time_ms: bounds how long MongoDB itself spends executing this
    # query. It does NOT bound this process's own memory use while
    # materializing the result (that's what the _id-only projection and
    # the per-batch loop below are for) — conflating the two is what let
    # the 2026-11-30 OOM happen even with this already in place.
    def _fetch_eligible_ids():
        return [d["_id"] for d in mongo.db.changes.find(
            {"status": {"$ne": "Pending"}, "session_number": {"$lt": cutoff}}, {"_id": 1},
        ).sort("session_number", 1).limit(_ARCHIVE_MAX_DOCS_PER_RUN).allow_disk_use(True).max_time_ms(300000)]

    ids = _run_with_timeout(
        "reading backlog from MongoDB", _MONGO_UNBOUNDED_CALL_TIMEOUT_SECONDS, _fetch_eligible_ids,
    )
    if not ids:
        return "No changes to archive."

    timestamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
    archived_total = 0
    batch_num = 0
    total_batches = -(-len(ids) // _ARCHIVE_BATCH_SIZE)  # ceil division
    last_s3_key = None

    for start in range(0, len(ids), _ARCHIVE_BATCH_SIZE):
        batch_num += 1
        batch_ids = ids[start:start + _ARCHIVE_BATCH_SIZE]
        docs = _run_with_timeout(
            f"archiving batch {batch_num}/{total_batches} "
            f"({archived_total}/{len(ids)} changes done): reading from MongoDB",
            _MONGO_BATCH_CALL_TIMEOUT_SECONDS,
            lambda: list(mongo.db.changes.find({"_id": {"$in": batch_ids}})),
        )
        if not docs:
            continue

        filename = f"changes_archive_{timestamp}_session-{current_session}_batch{batch_num:04d}.json"
        tmp_path = os.path.join(os.getcwd(), filename)

        # Explicit UTF-8: without it, open() defaults to the OS's preferred
        # locale encoding — a legacy codepage on Windows — which can't
        # represent every character an archived change might contain and
        # raises UnicodeEncodeError (see the same fix in tick_helpers.py's
        # give_tick_summary).
        with open(tmp_path, 'w', encoding='utf-8') as f:
            f.write(json_util.dumps(docs, indent=2))

        s3_key = f"backups/{filename}"
        _set_archive_progress(f"archiving batch {batch_num}/{total_batches}: uploading to S3")
        success, message = upload_to_s3(tmp_path, s3_key, timeout_seconds=_S3_SMALL_FILE_UPLOAD_TIMEOUT_SECONDS)
        os.remove(tmp_path)

        if not success:
            return (
                f"Archive upload failed on batch {batch_num}/{total_batches} ({message}). "
                f"{archived_total}/{len(ids)} changes archived so far; the rest "
                f"were NOT deleted and remain for the next tick."
            )

        doc_ids = [d["_id"] for d in docs]
        _run_with_timeout(
            f"archiving batch {batch_num}/{total_batches}: deleting {len(doc_ids)} docs from MongoDB",
            _MONGO_BATCH_CALL_TIMEOUT_SECONDS,
            mongo.db.changes.delete_many,
            {"_id": {"$in": doc_ids}},
        )
        archived_total += len(docs)
        last_s3_key = s3_key

    return f"Archived {archived_total} changes to S3 across {batch_num} file(s), e.g. {last_s3_key}."
