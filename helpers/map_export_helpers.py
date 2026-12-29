"""Captures the same image the map page's "Download Map Image" button
produces, then posts it to Discord automatically after every tick.

There is no server-side renderer for that image — it's a client-side
Canvas composite (political colors, roads, nodes, buildings, plus the DZI
satellite background), built by static/js/hex-map.js's
renderMapImageDataUrl and otherwise only ever reachable via a user's own
browser clicking the download button. Rather than reimplementing that
rendering in Python, this drives an external headless-browser screenshot
service (screenshotone.com) against a dedicated "?export_map=1" mode on
the map page (see templates/map.html): that mode runs the exact same
client-side rendering, then leaves the result as a plain <img
id="map-export-image"> in the page for the service to screenshot, instead
of triggering a download.

Requires SCREENSHOTONE_ACCESS_KEY (https://screenshotone.com) and an
app base URL the service can reach from the public internet (APP_BASE_URL,
falling back to HEROKU_APP_NAME — see _default_app_base_url).
"""
import os

import requests

SCREENSHOTONE_API_BASE = "https://api.screenshotone.com/take"

# Default render width for the auto-posted image: smaller than the manual
# download button's 6000px default (meant for a full-resolution save),
# since this is only ever viewed inside a Discord embed. Keeps the
# screenshot request and the Discord upload both comfortably fast and well
# under Discord's 25MB default attachment limit.
_DEFAULT_EXPORT_WIDTH = 2200

# Generous enough to cover DZI background tile fetches + icon loads on a
# large map (see hex-map.js's renderMapImageDataUrl) without re-tuning
# every time the map grows — bounded, not unbounded, so a genuinely stuck
# render fails cleanly instead of hanging the tick's background thread.
_CAPTURE_TIMEOUT_SECONDS = 90


def _default_app_base_url():
    """APP_BASE_URL if set (needed for a custom domain); otherwise built
    from HEROKU_APP_NAME, which tick_helpers.py's dyno-isolation code
    already relies on being set in production. Returns None if neither is
    configured — the caller treats that as "can't reach this app from the
    public internet, so don't try.\""""
    base_url = os.getenv("APP_BASE_URL")
    if base_url:
        return base_url.rstrip("/")
    app_name = os.getenv("HEROKU_APP_NAME")
    if app_name:
        return f"https://{app_name}.herokuapp.com"
    return None


def capture_map_image(app_base_url=None, width=_DEFAULT_EXPORT_WIDTH, timeout=_CAPTURE_TIMEOUT_SECONDS):
    """Returns (image_bytes, error): error is None on success, and
    image_bytes is None whenever error is set.

    error is a short human-readable reason: missing_access_key,
    missing_base_url, request_failed, or "screenshotone.com returned
    <status>: <detail>" (covers both a real failure and a wait_for_selector
    timeout — the latter happens whenever the map page shows
    #map-export-error instead of #map-export-image, e.g. the game hasn't
    reached the hex-map era yet).
    """
    access_key = os.getenv("SCREENSHOTONE_ACCESS_KEY")
    if not access_key:
        return None, "missing_access_key"

    app_base_url = app_base_url or _default_app_base_url()
    if not app_base_url:
        return None, "missing_base_url"

    target_url = f"{app_base_url}/map?export_map=1&width={width}"
    params = {
        "access_key": access_key,
        "url": target_url,
        "selector": "#map-export-image",
        "wait_for_selector": "#map-export-image",
        "format": "jpg",
        "image_quality": 92,
        "timeout": timeout,
        "cache": "false",
    }
    try:
        response = requests.get(SCREENSHOTONE_API_BASE, params=params, timeout=timeout + 10)
    except requests.RequestException as e:
        return None, f"request_failed: {e}"

    if response.status_code != 200:
        try:
            detail = response.json().get("error_message") or response.text[:300]
        except ValueError:
            detail = response.text[:300]
        return None, f"screenshotone.com returned {response.status_code}: {detail}"

    return response.content, None


def _current_session_number():
    """Same source/field base_routes.py's "/" and "/map" routes already
    read to label "the current session" for display — so the number in
    the Discord message always matches what the map page itself would
    call the current session, including for a manual retry (not just
    the automatic post-tick call). Returns None if global_modifiers
    doesn't exist yet (shouldn't happen past the very first tick)."""
    from app_core import mongo
    global_modifiers = mongo.db.global_modifiers.find_one({"name": "global_modifiers"})
    return global_modifiers.get("session_counter") if global_modifiers else None


def post_map_image_to_discord(channel_id=None, bot_token=None, app_base_url=None, width=_DEFAULT_EXPORT_WIDTH):
    """Capture the current map image and post it to Discord, with a
    message naming the current session number. Always returns a dict,
    never raises — same "can't post this, don't abort the tick"
    philosophy as helpers/discord_post_helpers.py.

    Returns {"ok": True} on success, or {"ok": False, "error": "<reason>"}
    — error is either one of capture_map_image's reasons, "missing_channel"
    (channel_id not given and DISCORD_MAP_CHANNEL_ID not set), or one of
    post_discord_file's reasons.
    """
    channel_id = channel_id or os.getenv("DISCORD_MAP_CHANNEL_ID")
    if not channel_id:
        return {"ok": False, "error": "missing_channel"}

    image_bytes, error = capture_map_image(app_base_url=app_base_url, width=width)
    if error:
        return {"ok": False, "error": error}

    session_number = _current_session_number()
    content = f"**Map — Session {session_number}**" if session_number is not None else "**Map**"

    from helpers.discord_post_helpers import post_discord_file
    return post_discord_file(channel_id, image_bytes, "poa-map.jpg", content=content, bot_token=bot_token)
