"""Scan the website-bugs and feature-request Discord forum channels for new
threads, consolidate each one into a suggestion (or merge it into an
existing open suggestion the model judges as the same issue), and upsert
the result into mongo.db.suggestions for admin review at /admin/suggestions.

Run daily (see the Heroku Scheduler setup needed to actually run this in
production — a separate, explicit step). Run from the project root:
    python scripts/scan_discord_suggestions.py

Requires env vars: MONGO_URI, DISCORD_BOT_TOKEN, DISCORD_GUILD_ID,
DISCORD_BUGS_CHANNEL_ID, DISCORD_FEATURE_REQUEST_CHANNEL_ID,
ANTHROPIC_API_KEY.

Per-channel progress (which threads have already been ingested) is tracked
in mongo.db.discord_scan_state, one document per channel, keyed by
last_seen_thread_id — only advanced after every new thread in a scan has
been successfully upserted, so a crash partway through a run is safely
retried in full next time rather than silently skipping threads.
"""
import os
import traceback
from datetime import datetime, timezone

import anthropic
from bson import ObjectId
from dotenv import load_dotenv

load_dotenv(override=True)

from app_core import mongo
from helpers.discord_fetch_helpers import list_forum_threads, fetch_channel_messages_since

SUGGESTION_MODEL = os.getenv("AI_REVIEW_MODEL", "claude-sonnet-5-5")

# Statuses still considered "live" for duplicate-matching purposes — a
# rejected or plan-rejected suggestion shouldn't silently reabsorb a new
# report of the same thing (a human already looked at it and said no).
_OPEN_STATUSES = [
    "Pending Review", "Investigating", "Plan Pending Review",
    "Approved", "Agent Running", "PR Created", "Done",
]

_CHANNELS = [
    {"env": "DISCORD_BUGS_CHANNEL_ID", "category": "Bug"},
    {"env": "DISCORD_FEATURE_REQUEST_CHANNEL_ID", "category": "Feature Request"},
]

_CONSOLIDATE_TOOL_NAME = "submit_suggestion_consolidation"
_CONSOLIDATE_TOOL_SCHEMA = {
    "name": _CONSOLIDATE_TOOL_NAME,
    "description": "Decide whether a Discord forum thread describes a new suggestion or the same issue as one already open.",
    "input_schema": {
        "type": "object",
        "properties": {
            "decision": {
                "type": "string",
                "enum": ["new", "duplicate"],
                "description": "\"duplicate\" only if an existing open suggestion listed below describes the same underlying bug/request, not just a similar area.",
            },
            "duplicate_of_id": {
                "type": "string",
                "description": "The exact id of the matching existing suggestion, copied verbatim. Required when decision is \"duplicate\", otherwise omit.",
            },
            "title": {
                "type": "string",
                "description": "A short, clear title for the suggestion. Required when decision is \"new\".",
            },
            "description": {
                "type": "string",
                "description": "A concise consolidated description of the bug/request, written from the thread's content — not a transcript of it. Required when decision is \"new\".",
            },
        },
        "required": ["decision"],
    },
}

_anthropic_client = None


def _get_anthropic_client():
    global _anthropic_client
    if _anthropic_client is None:
        api_key = os.getenv("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set")
        workspace_id = os.getenv("ANTHROPIC_WORKSPACE_ID")
        default_headers = {"anthropic-workspace-id": workspace_id} if workspace_id else None
        _anthropic_client = anthropic.Anthropic(api_key=api_key, default_headers=default_headers)
    return _anthropic_client


def _build_thread_text(thread_name, messages):
    lines = [f"Thread title: {thread_name}"]
    for msg in messages:
        lines.append(f"  [{msg.get('author') or 'unknown'}] {msg.get('content') or '(empty message)'}")
    return "\n".join(lines)


def _build_prompt(category, thread_name, messages, open_suggestions):
    parts = [
        f"A new Discord forum post was made in the \"{category}\" channel.",
        _build_thread_text(thread_name, messages),
    ]

    if open_suggestions:
        lines = ["Existing open suggestions in this category (check for a match before creating a new one):"]
        for s in open_suggestions:
            lines.append(f"  - id: {s['_id']}\n    title: {s.get('title')}\n    description: {s.get('description')}")
        parts.append("\n".join(lines))
    else:
        parts.append("There are no existing open suggestions in this category yet.")

    parts.append(
        "If this thread describes the same underlying issue as one of the suggestions listed above, "
        "respond with decision \"duplicate\" and that suggestion's exact id. Otherwise respond with "
        "decision \"new\" and a clear title + consolidated description for it. "
        f"Respond ONLY by calling the {_CONSOLIDATE_TOOL_NAME} tool."
    )
    return "\n\n".join(parts)


def consolidate_thread(category, thread_name, messages, open_suggestions):
    """Call the model once for one thread. Raises on any API/parsing
    failure — the caller treats that thread as not-yet-processed and
    leaves it for the next scan rather than guessing at a result."""
    client = _get_anthropic_client()
    prompt = _build_prompt(category, thread_name, messages, open_suggestions)
    response = client.messages.create(
        model=SUGGESTION_MODEL,
        max_tokens=1024,
        tools=[_CONSOLIDATE_TOOL_SCHEMA],
        messages=[{"role": "user", "content": prompt}],
    )
    for block in response.content:
        if getattr(block, "type", None) == "tool_use":
            return block.input
    raise ValueError("Model response contained no tool_use block")


def _get_watermark(channel_id):
    doc = mongo.db.discord_scan_state.find_one({"_id": channel_id})
    return (doc or {}).get("last_seen_thread_id")


def _set_watermark(channel_id, last_seen_thread_id):
    mongo.db.discord_scan_state.update_one(
        {"_id": channel_id},
        {"$set": {"last_seen_thread_id": last_seen_thread_id, "updated_at": datetime.now(timezone.utc)}},
        upsert=True,
    )


def _source_messages_snapshot(channel_id, thread, messages):
    return [
        {
            "thread_id": thread["id"],
            "thread_name": thread["name"],
            "url": f"https://discord.com/channels/{os.getenv('DISCORD_GUILD_ID')}/{thread['id']}/{m['id']}",
            "author": m.get("author"),
            "content": m.get("content"),
            "timestamp": m.get("timestamp"),
        }
        for m in messages
    ]


def scan_channel(channel_id, category):
    """Process every new thread in one forum channel. Returns a summary
    dict. Never lets one bad thread (a Discord fetch failure, a model
    error) abort the rest — it's just skipped and retried on the next
    scan, same spirit as helpers/ai_review_helpers.py's per-item handling."""
    result = list_forum_threads(channel_id, guild_id=os.getenv("DISCORD_GUILD_ID"))
    if not result.get("ok"):
        print(f"[scan_discord_suggestions] {category}: failed to list threads ({result.get('error')})")
        return {"category": category, "error": result.get("error")}

    watermark = _get_watermark(channel_id)
    watermark_int = int(watermark) if watermark else 0
    new_threads = sorted(
        (t for t in result["threads"] if int(t["id"]) > watermark_int),
        key=lambda t: int(t["id"]),
    )

    if not new_threads:
        return {"category": category, "created": 0, "merged": 0, "failed": 0}

    created, merged, failed = 0, 0, 0
    max_processed_id = watermark_int

    for thread in new_threads:
        msg_result = fetch_channel_messages_since(thread["id"])
        if not msg_result.get("ok") or not msg_result["messages"]:
            print(f"[scan_discord_suggestions] thread {thread['id']} ({thread['name']}): "
                  f"failed to fetch messages ({msg_result.get('error', 'empty thread')})")
            failed += 1
            continue

        messages = msg_result["messages"]
        open_suggestions = list(mongo.db.suggestions.find(
            {"category": category, "status": {"$in": _OPEN_STATUSES}},
            {"title": 1, "description": 1},
        ))

        try:
            verdict = consolidate_thread(category, thread["name"], messages, open_suggestions)
        except Exception as e:
            traceback.print_exc()
            print(f"[scan_discord_suggestions] thread {thread['id']} ({thread['name']}): model call failed ({e})")
            failed += 1
            continue

        snapshot = _source_messages_snapshot(channel_id, thread, messages)
        now = datetime.now(timezone.utc)

        if verdict.get("decision") == "duplicate" and verdict.get("duplicate_of_id"):
            try:
                existing = mongo.db.suggestions.find_one({"_id": ObjectId(verdict["duplicate_of_id"])})
            except Exception:
                existing = None
            if existing:
                mongo.db.suggestions.update_one(
                    {"_id": existing["_id"]},
                    {
                        "$push": {"source_messages": {"$each": snapshot}, "source_thread_ids": thread["id"]},
                        "$set": {"updated_at": now},
                    },
                )
                merged += 1
            else:
                # The model named an id that doesn't exist (likely stale/typo'd) —
                # fall back to creating a new suggestion rather than dropping the thread.
                _insert_suggestion(channel_id, category, thread, verdict, snapshot, now)
                created += 1
        else:
            _insert_suggestion(channel_id, category, thread, verdict, snapshot, now)
            created += 1

        max_processed_id = max(max_processed_id, int(thread["id"]))

    # Only advance the watermark past threads that were actually ingested
    # (created or merged) -- a thread that merely failed is left below the
    # new watermark too, since max_processed_id only tracks successes, so
    # it's naturally retried on the next run.
    if max_processed_id > watermark_int:
        _set_watermark(channel_id, str(max_processed_id))

    return {"category": category, "created": created, "merged": merged, "failed": failed}


def _insert_suggestion(channel_id, category, thread, verdict, snapshot, now):
    mongo.db.suggestions.insert_one({
        "title": verdict.get("title") or thread["name"],
        "description": verdict.get("description") or "",
        "category": category,
        "status": "Pending Review",
        "source_channel_id": channel_id,
        "source_thread_ids": [thread["id"]],
        "source_messages": snapshot,
        "created_at": now,
        "updated_at": now,
    })


def main():
    for channel in _CHANNELS:
        channel_id = os.getenv(channel["env"])
        if not channel_id:
            print(f"[scan_discord_suggestions] {channel['env']} not set, skipping {channel['category']}")
            continue
        summary = scan_channel(channel_id, channel["category"])
        print(f"[scan_discord_suggestions] {summary}")


if __name__ == "__main__":
    main()
