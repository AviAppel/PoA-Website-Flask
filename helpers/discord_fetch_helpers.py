"""Fetches the content of a single Discord message by URL, via the REST API
directly (no gateway/websocket client needed — see helpers/ai_review_helpers.py,
the only caller, which only ever needs to read specific messages by ID, never
listen for events).

Requires a Discord bot application invited to the relevant server with
`View Channel` + `Read Message History` on whatever channels players post RP
justification in, and the "Message Content" privileged intent enabled — none
of that can be done from code; see the plan doc for the one-time setup.
"""
import os
import re
from time import sleep

import requests

from app_core import DISCORD_LINK_PATTERN

# app_core.DISCORD_LINK_PATTERN matches the whole URL as one group; this adds
# capturing groups for guild/channel/message so a message can actually be
# fetched (format_discord_link, the only existing consumer of that pattern,
# never needed to pull the IDs back out — it just displays the matched URL).
_DISCORD_MESSAGE_URL_RE = re.compile(
    r'https://(?:ptb\.|canary\.)?discord\.com/channels/(\d+)/(\d+)/(\d+)'
)

DISCORD_API_BASE = "https://discord.com/api/v10"

# A single bounded retry on a 429 — this runs from a background worker with
# no user waiting on it, so there's no reason to retry harder than this;
# a message that's still rate-limited after one wait is picked up again on
# the worker's next poll (or via the manual "Request AI Review" re-trigger)
# rather than blocking this call indefinitely.
_MAX_RATE_LIMIT_RETRIES = 1
_MAX_RATE_LIMIT_WAIT_SECONDS = 10


def _parse_discord_message_url(url):
    match = _DISCORD_MESSAGE_URL_RE.search(url or "")
    if not match:
        return None
    guild_id, channel_id, message_id = match.groups()
    return {"guild_id": guild_id, "channel_id": channel_id, "message_id": message_id}


def _parse_retry_after_seconds(response):
    """Discord's rate-limit responses carry retry_after (seconds, float) in
    the JSON body; the standard Retry-After header is a fallback for
    anything that doesn't follow that shape."""
    try:
        body = response.json()
        if isinstance(body, dict) and "retry_after" in body:
            return float(body["retry_after"])
    except ValueError:
        pass
    try:
        return float(response.headers.get("Retry-After", 1))
    except (TypeError, ValueError):
        return 1.0


def fetch_discord_message(url, bot_token=None, timeout=10):
    """Fetch one Discord message's content by its channels/{guild}/{channel}/{message}
    URL. Always returns a dict, never raises — every failure mode (a
    malformed URL, a missing bot token, a deleted message, a channel the bot
    can't see, a network error, an un-parseable response) is a "can't judge
    this" signal for the caller, not an exception that should abort a whole
    review batch.

    Returns `{"url", "ok": True, "content", "author", "timestamp", "attachments"}`
    on success, or `{"url", "ok": False, "error": "<reason>"}` on failure —
    `error` is one of: invalid_url, missing_token, not_found, forbidden,
    rate_limited, request_failed, invalid_response.
    """
    parsed = _parse_discord_message_url(url)
    if parsed is None:
        return {"url": url, "ok": False, "error": "invalid_url"}

    token = bot_token or os.getenv("DISCORD_BOT_TOKEN")
    if not token:
        return {"url": url, "ok": False, "error": "missing_token"}

    endpoint = f"{DISCORD_API_BASE}/channels/{parsed['channel_id']}/messages/{parsed['message_id']}"
    headers = {"Authorization": f"Bot {token}"}

    attempt = 0
    while True:
        try:
            response = requests.get(endpoint, headers=headers, timeout=timeout)
        except requests.RequestException:
            return {"url": url, "ok": False, "error": "request_failed"}

        if response.status_code == 200:
            break
        if response.status_code == 429 and attempt < _MAX_RATE_LIMIT_RETRIES:
            wait_seconds = min(_parse_retry_after_seconds(response), _MAX_RATE_LIMIT_WAIT_SECONDS)
            sleep(wait_seconds)
            attempt += 1
            continue
        if response.status_code == 429:
            return {"url": url, "ok": False, "error": "rate_limited"}
        if response.status_code in (403, 401):
            return {"url": url, "ok": False, "error": "forbidden"}
        if response.status_code == 404:
            return {"url": url, "ok": False, "error": "not_found"}
        return {"url": url, "ok": False, "error": "request_failed"}

    try:
        data = response.json()
    except ValueError:
        return {"url": url, "ok": False, "error": "invalid_response"}

    return {
        "url": url,
        "ok": True,
        "content": data.get("content", ""),
        "author": (data.get("author") or {}).get("username"),
        "timestamp": data.get("timestamp"),
        # content_type (Discord's own, e.g. "image/png") carried through
        # alongside each url so a caller can pick out image attachments —
        # see helpers/ai_review_helpers.py's _collect_image_blocks — without
        # guessing from the filename/extension.
        "attachments": [
            {"url": a["url"], "content_type": a.get("content_type")}
            for a in data.get("attachments", []) if a.get("url")
        ],
    }


def fetch_discord_messages(urls, bot_token=None, timeout=10):
    """fetch_discord_message for every URL in `urls`, in order. One failed
    fetch never drops the others — each result dict says for itself whether
    it succeeded (see fetch_discord_message)."""
    return [fetch_discord_message(url, bot_token=bot_token, timeout=timeout) for url in urls]


# ---------------------------------------------------------------------------
# Forum-channel scanning (scripts/scan_discord_suggestions.py) — the
# website-bugs/feature-request channels are Discord Forum channels, where
# each post is its own thread rather than a message in a flat stream.
# GET .../messages against the forum channel ID itself returns nothing
# useful; the thread has to be discovered first (list_forum_threads), then
# read as its own channel (fetch_channel_messages_since, which also works
# against a plain text channel).
# ---------------------------------------------------------------------------

def _discord_api_get(endpoint, bot_token=None, timeout=10, params=None):
    """Shared GET helper for the functions below: the same single-retry-
    on-429 behavior as fetch_discord_message, factored out because each of
    list_forum_threads/fetch_channel_messages_since makes several calls
    (active threads, paginated archived-thread pages, paginated message
    pages) rather than just one.

    Returns (ok, data_or_error) — the parsed JSON body on success, or one
    of fetch_discord_message's existing `error` strings on failure.
    """
    token = bot_token or os.getenv("DISCORD_BOT_TOKEN")
    if not token:
        return False, "missing_token"

    headers = {"Authorization": f"Bot {token}"}
    attempt = 0
    while True:
        try:
            response = requests.get(endpoint, headers=headers, params=params, timeout=timeout)
        except requests.RequestException:
            return False, "request_failed"

        if response.status_code == 200:
            break
        if response.status_code == 429 and attempt < _MAX_RATE_LIMIT_RETRIES:
            wait_seconds = min(_parse_retry_after_seconds(response), _MAX_RATE_LIMIT_WAIT_SECONDS)
            sleep(wait_seconds)
            attempt += 1
            continue
        if response.status_code == 429:
            return False, "rate_limited"
        if response.status_code in (403, 401):
            return False, "forbidden"
        if response.status_code == 404:
            return False, "not_found"
        return False, "request_failed"

    try:
        return True, response.json()
    except ValueError:
        return False, "invalid_response"


# Bounds the worst case of a forum whose archive never stops paginating —
# one scan per channel per day should never need more than a handful of
# pages even for a very active forum.
_MAX_ARCHIVED_THREAD_PAGES = 10


def list_forum_threads(forum_channel_id, guild_id=None, bot_token=None, timeout=10):
    """List every thread (active + archived-public) under a Discord Forum
    channel — each thread is one forum post.

    Always returns a dict, never raises: `{"ok": True, "threads": [...]}`
    or `{"ok": False, "error": "<reason>"}` (same error vocabulary as
    fetch_discord_message). Each thread dict has `id`, `name`,
    `parent_id`, `archived`, `last_message_id`.

    `guild_id` defaults to DISCORD_GUILD_ID — required for the active-
    threads lookup, which is a guild-wide endpoint (Discord has no
    per-channel "active threads" endpoint); archived-thread listing is
    channel-scoped and doesn't need it. If no guild_id is available,
    active (not-yet-archived) threads are simply skipped — this only
    misses threads created very recently/still being discussed, which a
    later scan picks up once they archive or are re-run with a guild id.
    """
    guild_id = guild_id or os.getenv("DISCORD_GUILD_ID")
    threads_by_id = {}

    if guild_id:
        ok, data = _discord_api_get(f"{DISCORD_API_BASE}/guilds/{guild_id}/threads/active", bot_token, timeout)
        if not ok:
            return {"ok": False, "error": data}
        for thread in data.get("threads", []):
            if thread.get("parent_id") == str(forum_channel_id):
                threads_by_id[thread["id"]] = thread

    before = None
    for _ in range(_MAX_ARCHIVED_THREAD_PAGES):
        params = {"limit": 100}
        if before:
            params["before"] = before
        ok, data = _discord_api_get(
            f"{DISCORD_API_BASE}/channels/{forum_channel_id}/threads/archived/public",
            bot_token, timeout, params=params,
        )
        if not ok:
            return {"ok": False, "error": data}
        page_threads = data.get("threads", [])
        for thread in page_threads:
            threads_by_id[thread["id"]] = thread
        if not data.get("has_more") or not page_threads:
            break
        before = (page_threads[-1].get("thread_metadata") or {}).get("archive_timestamp")
        if not before:
            break

    threads = [
        {
            "id": t["id"],
            "name": t.get("name", ""),
            "parent_id": t.get("parent_id"),
            "archived": (t.get("thread_metadata") or {}).get("archived", False),
            "last_message_id": t.get("last_message_id"),
        }
        for t in threads_by_id.values()
    ]
    return {"ok": True, "threads": threads}


# Bounds the worst case of a single thread/channel with an unexpectedly
# long backlog — a scan is daily and threads are short discussions, so 5
# pages (500 messages) is far more than any realistic forum post ever needs.
_MAX_MESSAGE_PAGES = 5


def fetch_channel_messages_since(channel_id, after_message_id=None, bot_token=None, timeout=10, limit=100):
    """Fetch every message in a channel/thread newer than
    `after_message_id` (Discord's `after` query param), walking forward
    page by page — Discord always returns a page in descending
    (newest-first) order regardless of `after`/`before`, so catching up
    past one page's worth of backlog means re-querying with `after` set to
    the newest id seen so far. `after_message_id=None` fetches just the
    most recent `limit` messages (a brand-new thread with no prior
    watermark) rather than its entire history.

    Always returns a dict, never raises: `{"ok": True, "messages": [...]}`
    (ascending by id — oldest first, ready to feed to a model in
    chronological order) or `{"ok": False, "error": "<reason>"}`.
    """
    endpoint = f"{DISCORD_API_BASE}/channels/{channel_id}/messages"
    collected = []
    cursor = after_message_id
    for _ in range(_MAX_MESSAGE_PAGES):
        params = {"limit": limit}
        if cursor:
            params["after"] = cursor
        ok, data = _discord_api_get(endpoint, bot_token, timeout, params=params)
        if not ok:
            return {"ok": False, "error": data}
        if not data:
            break
        collected.extend(data)
        if len(data) < limit:
            break
        cursor = max((m["id"] for m in data), key=int)

    collected.sort(key=lambda m: int(m["id"]))
    messages = [
        {
            "id": m["id"],
            "content": m.get("content", ""),
            "author": (m.get("author") or {}).get("username"),
            "timestamp": m.get("timestamp"),
            "attachments": [
                {"url": a["url"], "content_type": a.get("content_type")}
                for a in m.get("attachments", []) if a.get("url")
            ],
        }
        for m in collected
    ]
    return {"ok": True, "messages": messages}
