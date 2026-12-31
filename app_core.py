# app_core.py
from flask import Flask
from flask_pymongo import PyMongo
from flask_discord import DiscordOAuth2Session
import os
import json
import re
import time
from dotenv import load_dotenv
import subprocess
import datetime
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email.mime.text import MIMEText
from email.utils import formatdate
from email import encoders
import boto3
from threading import Thread
from pymongo import ASCENDING, DESCENDING

load_dotenv(override=True)

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "supersecretkey")

from datetime import timedelta
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)

# Allow negative integers in URL routes (needed for flat-top hex axial coordinates)
from werkzeug.routing import IntegerConverter
from helpers.text_diff_helpers import text_diff
class SignedIntConverter(IntegerConverter):
    regex = r'-?\d+'
app.url_map.converters['signed_int'] = SignedIntConverter

# Discord config
app.config["DISCORD_CLIENT_ID"] = os.getenv("DISCORD_CLIENT_ID")
app.config["DISCORD_CLIENT_SECRET"] = os.getenv("DISCORD_CLIENT_SECRET")
app.config["DISCORD_REDIRECT_URI"] = os.getenv("DISCORD_REDIRECT_URI")

# Mongo config
app.config["MONGO_URI"] = os.getenv("MONGO_URI")
# Explicit, finite timeouts: without socketTimeoutMS, pymongo's default is
# None — unbounded. A socket read/write that never gets a response (a
# silently dropped connection, a NAT/firewall timeout, an Atlas-side reset
# the client doesn't notice) then blocks forever: no exception, no retry,
# nothing to catch. That's exactly what a session tick hung on in
# production (2026-09-17) — a single trade_routes.update_one() sat stuck
# for 8+ minutes on an otherwise-healthy connection.
#
# socketTimeoutMS started at 30s, then had to be raised: a "fetch every
# document in a large collection" read (e.g. all nations, all characters)
# was independently measured taking ~115s+ on this cluster tier even when
# completely healthy (aggregate transfer/server processing cost, not a
# network problem — see helpers/hex_map_helpers.py's cache comment for the
# same phenomenon with hex_map_tiles). At 30s, with_mongo_retry's retries
# were just re-killing that query before it could ever finish, every time
# — confirmed via Atlas's own metrics showing healthy, unremarkable load
# during the "failures." 180s comfortably covers that known-slow case
# while still being bounded, unlike the original unbounded hang.
# connectTimeoutMS/serverSelectionTimeoutMS are pymongo's own defaults,
# set explicitly here for clarity rather than to change behavior.
mongo = PyMongo(
    app,
    socketTimeoutMS=180000,
    connectTimeoutMS=20000,
    serverSelectionTimeoutMS=30000,
    # Same class of bug as the socketTimeoutMS fix above, one layer up the
    # stack: pymongo's own default for waitQueueTimeoutMS is None —
    # unbounded. If every pooled connection is ever simultaneously checked
    # out (concurrent request threads + the propagation outbox worker + the
    # AI review worker, all able to run at once against this one process-
    # wide client), a thread that then needs a connection — e.g. the tick's
    # commit phase, which has no socket open yet when it calls
    # start_session() — blocks forever waiting for one to free up: no
    # exception, no retry, and (since this happens well after the last
    # _log_tick_step call in the commit phase) a tick_status heartbeat stuck
    # forever on whatever step last logged before the commit phase started.
    # Bounded here so pool exhaustion raises a catchable WaitQueueTimeoutError
    # instead of hanging indefinitely with no diagnostic trail.
    waitQueueTimeoutMS=60000,
)
discord = DiscordOAuth2Session(app)

# Number of attempts with_mongo_retry makes before giving up entirely, and
# the pause between them. With socketTimeoutMS at 180s (see the Mongo
# config comment above), 100 attempts is a genuinely large worst-case
# budget — up to ~5 hours if something stays completely broken the whole
# time — before the caller's operation is treated as a real failure.
# Deliberately generous rather than tuned down to a "reasonable" total,
# since a large bulk fetch can legitimately need most of that per-attempt
# ceiling even when healthy; a real, persistent outage will still exhaust
# the budget and report a clean failure well before "forever."
MONGO_RETRY_MAX_ATTEMPTS = 100
MONGO_RETRY_DELAY_SECONDS = 3


def with_mongo_retry(func, *args, description=None, max_attempts=MONGO_RETRY_MAX_ATTEMPTS,
                      delay_seconds=MONGO_RETRY_DELAY_SECONDS, **kwargs):
    """Call func(*args, **kwargs), retrying on any PyMongo error (a dropped
    connection, a hung socket now failing fast instead of hanging forever,
    a transient replica-set election, etc.) instead of letting the first
    failure end whatever this call was part of — a tick, a request,
    anything using the shared `mongo` client.

    Prints a message to the console on every failed attempt. If every
    attempt fails, the final error is made visible somewhere a human will
    see it — flashed if called from inside a Flask request, otherwise left
    to propagate (a tick's own _run_tick_guarded already turns any
    exception escaping the compute phase into a tick summary, so
    re-raising is sufficient there) — and then re-raised so the caller's
    own error handling still runs.

    `func` should be a single, idempotent-enough Mongo operation (a find,
    an update_one/update_many with $set/$addToSet, etc.) — not a whole
    multi-step function with its own side effects (e.g. a random roll),
    since retrying would repeat those too. Wrap just the DB call itself:

        with_mongo_retry(
            mongo.db.trade_routes.update_one,
            {"_id": route_id}, {"$addToSet": {"raid_checked_sessions": session}},
            description="mark trade route as raid-checked",
        )
    """
    from pymongo.errors import PyMongoError

    label = description or getattr(func, "__name__", "MongoDB operation")
    last_error = None
    for attempt in range(1, max_attempts + 1):
        try:
            return func(*args, **kwargs)
        except PyMongoError as e:
            last_error = e
            print(f"[mongo retry] {label} failed (attempt {attempt}/{max_attempts}): {e}")
            if attempt >= max_attempts:
                break
            time.sleep(delay_seconds)

    error_text = f"{label} failed after {max_attempts} attempts and was given up on: {last_error}"
    print(error_text)
    try:
        from flask import has_request_context, flash
        if has_request_context():
            flash(error_text, "error")
    except Exception:
        pass
    raise last_error


@app.template_filter('from_json')
def from_json_filter(value):
    try:
        return json.loads(value) if isinstance(value, str) else (value or [])
    except (json.JSONDecodeError, TypeError):
        return []

# Shared with helpers/change_helpers.py (extract_discord_links), which persists
# the links a change's reason references onto the change document itself —
# see request_change/system_request_change — rather than only formatting them
# at render time the way this filter does.
DISCORD_LINK_PATTERN = r'(https://(?:ptb\.|canary\.)?discord\.com/channels/\d+/\d+/\d+)'


def extract_discord_links(text):
    """Return every Discord message link found in `text`, in order of appearance."""
    if not text:
        return []
    return re.findall(DISCORD_LINK_PATTERN, str(text))


@app.template_filter('format_discord_link')
def format_discord_link(text):
    def replace_link(match):
        full_url = match.group(1)
        # Extract the last part of the URL (message ID) for display
        message_id = full_url.split('/')[-1]
        return f'<a href="{full_url}" target="_blank">Discord Message ({message_id})</a>'

    # Replace Discord links with formatted HTML
    formatted_text = re.sub(DISCORD_LINK_PATTERN, replace_link, str(text))
    return formatted_text


app.add_template_filter(text_diff)


@app.template_filter('summarize_drift_value')
def summarize_drift_value(value, max_len=80):
    """Render a drift-conflict's leaf "live" value (see
    helpers/change_helpers.py's describe_check_no_other_changes_conflicts)
    as a short, human-readable string for the change-review page's warning
    — never the raw repr() of a whole dict/list, which can run to hundreds
    of characters for something as small as a single list item or modifier
    entry. Prefers a natural label (name, etc.) over a full field dump."""
    if value is None:
        return "None"
    if isinstance(value, dict):
        for key in ("name", "modifier_type", "quest_name", "source", "label"):
            if value.get(key):
                text = f"{{{key}: {value[key]!r}, ...}} ({len(value)} fields)"
                break
        else:
            text = repr(value)
    elif isinstance(value, (list, tuple, set)):
        return f"[{len(value)} item{'s' if len(value) != 1 else ''}]"
    else:
        text = repr(value)
    return text if len(text) <= max_len else text[:max_len - 1] + "…"

category_data = {
    "nations": {"pluralName": "Nations", "singularName": "Nation", "database": mongo.db.nations},
    "regions": {"pluralName": "Regions", "singularName": "Region", "database": mongo.db.regions},
    "races": {"pluralName": "Races", "singularName": "Race", "database": mongo.db.races},
    "cultures": {"pluralName": "Cultures", "singularName": "Culture", "database": mongo.db.cultures},
    "religions": {"pluralName": "Religions", "singularName": "Religion", "database": mongo.db.religions},
    "merchants": {"pluralName": "Merchants", "singularName": "Merchant", "database": mongo.db.merchants},
    "mercenaries": {"pluralName": "Mercenaries", "singularName": "Mercenary", "database": mongo.db.mercenaries},
    "factions": {"pluralName": "Factions", "singularName": "Faction", "database": mongo.db.factions},
    "characters": {"pluralName": "Characters", "singularName": "Character", "database": mongo.db.characters},
    "players": {"pluralName": "Players", "singularName": "Player", "database": mongo.db.players},
    "artifacts": {"pluralName": "Artifacts", "singularName": "Artifact", "database": mongo.db.artifacts},
    "spells": {"pluralName": "Spells", "singularName": "Spell", "database": mongo.db.spells},
    "wonders": {"pluralName": "Wonders", "singularName": "Wonder", "database": mongo.db.wonders},
    "markets": {"pluralName": "Markets", "singularName": "Market", "database": mongo.db.markets},
    "market_links": {"pluralName": "Market Links", "singularName": "Market Link", "database": mongo.db.market_links},
    "wars": {"pluralName": "Wars", "singularName": "War", "database": mongo.db.wars},
    "diplo_relations": {"pluralName": "Diplomatic Relations", "singularName": "Diplomatic Relation", "database": mongo.db.diplo_relations},
    "pops": {"pluralName": "Pops", "singularName": "Pop", "database": mongo.db.pops},
    "events": {"pluralName": "Events", "singularName": "Event", "database": mongo.db.events},
    "changes": {"pluralName": "Changes", "singularName": "Change", "database": mongo.db.changes},
    "global_modifiers": {"pluralName": "Global Modifiers", "singularName": "Global Modifiers", "database": mongo.db.global_modifiers},
    "units": {"pluralName": "Units", "singularName": "Unit", "database": mongo.db.units},
    "traits": {"pluralName": "Traits", "singularName": "Trait", "database": mongo.db.traits},
    "trade_routes": {"pluralName": "Trade Routes", "singularName": "Trade Route", "database": mongo.db.trade_routes},
    "titles": {"pluralName": "Titles", "singularName": "Title", "database": mongo.db.titles},
    "hex_map": {"pluralName": "Map Changes", "singularName": "Map Change", "database": mongo.db.hex_map_tiles},
    "diseases": {"pluralName": "Diseases", "singularName": "Disease", "database": mongo.db.diseases},
    "mrp_defs": {"pluralName": "Mech RP Definitions", "singularName": "Mech RP Definition", "database": mongo.db.mrp_defs},
}

def ensure_mongo_indexes():
    index_specs = {
        "nations": [[("name", ASCENDING)]],
        "pops": [[("nation", ASCENDING)], [("disease", ASCENDING)]],
        "diseases": [[("name", ASCENDING)]],
        "characters": [[("ruling_nation_org", ASCENDING)], [("player", ASCENDING)]],
        "diplo_relations": [[("nation_1", ASCENDING)], [("nation_2", ASCENDING)]],
        "wonders":       [[("owner_nation", ASCENDING)]],
        "hex_map_tiles":  [[("q", ASCENDING), ("r", ASCENDING)], [("owner", ASCENDING)]],
        "hex_map_history": [[("session", ASCENDING)]],
        "district_defs":       [[("key", ASCENDING)], [("category", ASCENDING), ("tier", ASCENDING)]],
        "district_categories": [[("key", ASCENDING)]],
        "changes": [
            [("last_modified_time", DESCENDING), ("time_requested", DESCENDING)],
            # Backs archive_helpers.archive_old_changes's
            # {"session_number": {"$lt": cutoff}} filter + its sort on the
            # same field — without this, that sort has to run in-memory
            # over the whole matching backlog, which hit MongoDB's 32MB
            # in-memory sort limit outright once the backlog grew past a
            # few prior ticks failing to fully archive it.
            [("session_number", ASCENDING)],
            # Backs change_routes.py's data_type_pending_changes/
            # data_type_archived_changes ({"target_collection": data_type}
            # plus the same sort as above) — without a target_collection
            # prefix, the planner can pick a plan that sorts the matching
            # subset in memory instead of walking an index in sorted order,
            # which hits the same 32MB limit once a deep page (e.g. a
            # crawler hitting /<data_type>/changes/archived/page/2103) pulls
            # in enough of the backlog.
            [("target_collection", ASCENDING), ("last_modified_time", DESCENDING), ("time_requested", DESCENDING)],
        ],
        "mrp_defs": [[("key", ASCENDING)]],
        "suggestions": [[("status", ASCENDING), ("created_at", DESCENDING)]],
    }

    for collection_name, specs in index_specs.items():
        collection = mongo.db[collection_name]
        for spec in specs:
            try:
                collection.create_index(spec)
            except Exception as e:
                print(f"Index creation failed for {collection_name} {spec}: {e}")

rarity_rankings = {"Mythical": 0, "Legendary": 1, "Great": 2, "Good": 3, "Mundane": 4}

json_files = ["jobs", "tech", "nation_imperial_districts", "mercenary_districts",
                "merchant_production_districts", "merchant_specialty_districts", "merchant_luxury_districts",
                "cities", "terrains", "walls", "positive_titles", "negative_titles", "meta_mods", "modifier_types",
                "scaling_types", "scope_definitions", "war_types", "war_goals", "prestige_tiers"]
json_data = {"general_resources": [
            # color: optional hex string for map node rendering; omit to auto-generate
            {"key": "food",     "name": "Food",     "base_storage": 25, "base_price": 50,  "color": "#00ff00"},
            {"key": "wood",     "name": "Wood",     "base_storage": 15, "base_price": 100,  "color": "#b47e5a"},
            {"key": "stone",    "name": "Stone",    "base_storage": 15, "base_price": 100,  "color": "#96e3ef"},
            {"key": "mounts",   "name": "Mounts",   "base_storage": 15, "base_price": 100,  "color": "#ffeb00"},
            {"key": "research", "name": "Research", "base_storage": 0,                     "color": "#ff00b8", "merchant_ineligible": True},
            {"key": "magic",    "name": "Magic",    "base_storage": 15, "base_price": 125, "color": "#ba00ff"},
        ],
        "unique_resources": [
            {"key": "iron",   "name": "Iron",   "base_storage": 10,  "base_price": 200, "color": "#828282"},
            {"key": "gunpowder", "name": "Gunpowder", "base_storage": 0,  "base_price": 400, "color": "#dfa811"},
        ],
        "luxury_resources": [
            # Luxury resources render as squares on the map; nodes produce 1/session if they are worked by a building
            {"key": "narcotics",       "name": "Narcotics",       "base_storage": 10, "base_price": 400, "color": "#f6092f"},
            {"key": "spices",          "name": "Spices",          "base_storage": 10, "base_price": 400, "color": "#e2620c"},
            {"key": "medicinal_herbs", "name": "Medicinal Herbs", "base_storage": 10, "base_price": 400, "color": "#0b9d11"},
            {"key": "dyes",            "name": "Dyes",            "base_storage": 10, "base_price": 400, "color": "#ff009c"},
            {"key": "magical_crystals","name": "Magical Crystals","base_storage": 10, "base_price": 400, "color": "#00ffcc"},
            {"key": "gold",            "name": "Gold",            "base_storage": 10, "base_price": 600, "color": "#f1c232"},
            {"key": "moonstone",       "name": "Moonstone",       "base_storage": 10, "base_price": 400, "color": "#ead1dc"},
            {"key": "furs",            "name": "Furs",            "base_storage": 10, "base_price": 400, "color": "#fcb893"},
            {"key": "quintessence",    "name": "Quintessence",    "base_storage": 10, "base_price": 400, "color": "#d379ff"},
            {"key": "cocoa",           "name": "Cocoa",           "base_storage": 10, "base_price": 400, "color": "#783200"},
            {"key": "star_iron",       "name": "Star Iron",       "base_storage": 10, "base_price": 400, "color": "#9fc5e8"},
            {"key": "tea",             "name": "Tea",             "base_storage": 10, "base_price": 400, "color": "#b6d7a8"},
            {"key": "breathreef",      "name": "Breathreef",      "base_storage": 10, "base_price": 400, "color": "#3f5fc7"},
        ],
        "slot_types": {
            "no_slot":            {"progress_per_tick": 0, "name": "No Slot"},
            "0_progress_slot":    {"progress_per_tick": 0, "name": "0 Progress Slot"},
            "1_progress_slot":    {"progress_per_tick": 1, "name": "1 Progress Slot"},
            "2_progress_slot":    {"progress_per_tick": 2, "name": "2 Progress Slot"},
            "3_progress_slot":    {"progress_per_tick": 3, "name": "3 Progress Slot"},
            "4_progress_slot":    {"progress_per_tick": 4, "name": "4 Progress Slot"},
            "tier_1_spell_slot":  {"progress_per_tick": 0, "name": "Tier 1 Spell Slot"},
            "tier_2_spell_slot":  {"progress_per_tick": 0, "name": "Tier 2 Spell Slot"},
            "tier_3_spell_slot":  {"progress_per_tick": 0, "name": "Tier 3 Spell Slot"},
        },
        "pops_per_district_slot": 10
}

temperament_enum = ["Neutral", "Welcoming", "Aggressive", "Withdrawn", "Curious", "Supremacist", "Zealous"]

base_temperament_odds = {
    "Neutral": 0.15,
    "Welcoming": 0.2,
    "Aggressive": 0.2,
    "Withdrawn": 0.1,
    "Curious": 0.15,
    "Supremacist": 0.1,
    "Zealous": 0.1
}

cultural_trait_temperament_modifiers = {
    "Absolutist": {"Neutral": 0, "Welcoming": -0.05, "Aggressive": 0, "Withdrawn": 0, "Curious": -0.05, "Supremacist": 0.1, "Zealous": 0},
    "Communalist": {"Neutral": -0.05, "Welcoming": 0.05, "Aggressive": 0, "Withdrawn": 0.05, "Curious": -0.05, "Supremacist": 0, "Zealous": 0},
    "Egalitarian": {"Neutral": 0, "Welcoming": 0.05, "Aggressive": 0.05, "Withdrawn": -0.05, "Curious": 0, "Supremacist": -0.05, "Zealous": 0},
    "Individualist": {"Neutral": 0, "Welcoming": 0, "Aggressive": 0, "Withdrawn": 0.05, "Curious": 0.05, "Supremacist": -0.05, "Zealous": -0.05},
    "Isolationist": {"Neutral": -0.05, "Welcoming": 0, "Aggressive": 0, "Withdrawn": 0.2, "Curious": -0.05, "Supremacist": -0.05, "Zealous": -0.05},
    "Mercantilist": {"Neutral": 0, "Welcoming": 0.09, "Aggressive": -0.09, "Withdrawn": -0.09, "Curious": 0.09, "Supremacist": 0, "Zealous": 0},
    "Militarist": {"Neutral": -0.06, "Welcoming": -0.09, "Aggressive": 0.11, "Withdrawn": -0.06, "Curious": 0, "Supremacist": 0.05, "Zealous": 0.05},
    "Pacifist": {"Neutral": -0.05, "Welcoming": 0.09, "Aggressive": -0.09, "Withdrawn": 0, "Curious": 0, "Supremacist": 0, "Zealous": 0},
    "Progressive": {"Neutral": -0.05, "Welcoming": 0, "Aggressive": 0, "Withdrawn": -0.05, "Curious": 0.1, "Supremacist": 0, "Zealous": 0},
    "Secular": {"Neutral": -0.05, "Welcoming": 0.04, "Aggressive": 0, "Withdrawn": 0, "Curious": 0.06, "Supremacist": 0.04, "Zealous": -0.09},
    "Spiritualist": {"Neutral": -0.05, "Welcoming": 0, "Aggressive": 0, "Withdrawn": 0, "Curious": -0.05, "Supremacist": 0, "Zealous": 0.1},
    "Traditionalist": {"Neutral": 0, "Welcoming": 0, "Aggressive": 0, "Withdrawn": 0, "Curious": -0.09, "Supremacist": 0.05, "Zealous": 0.04}
}

character_stats = ["rulership", "cunning", "charisma", "prowess", "magic", "strategy"]

def load_json(file_path):
    with open(file_path, "r") as file:
        json_data = json.load(file)
    return json_data

def find_dict_in_list(dict_list, key_field, key_value):
    """
    Finds a dictionary in a list by matching a key field.
    
    Args:
        dict_list: List of dictionaries to search through
        key_field: The field name to match on (e.g., 'key', 'name')
        key_value: The value to match against
        
    Returns:
        The matching dictionary or None if not found
    """
    if not dict_list or not isinstance(dict_list, list):
        return None
    
    for item in dict_list:
        if isinstance(item, dict) and key_field in item and item[key_field] == key_value:
            return item
    
    return None

# Must stay in sync with helpers/form_helpers.py's NAME_SCHEMA_PATTERN — kept
# as a literal here (rather than imported) to avoid a circular import with
# app_core during module load. Blocks characters that break URL routing
# (#, /, \, ?, %), have special meaning in MongoDB queries ($), or are raw
# control characters, so this is enforced even for code paths that build a
# document directly and skip WTForms validation.
_NAME_SCHEMA_PATTERN = r'^[^#/\\?%$\x00-\x1f\x7f]+$'

for data_type in category_data:
    schema = load_json("json-data/schemas/" + data_type + ".json")["$jsonSchema"]
    if "name" in schema.get("properties", {}):
        schema["properties"]["name"]["pattern"] = _NAME_SCHEMA_PATTERN
    category_data[data_type]["schema"] = schema

for file in json_files:
    json_data[file] = load_json("json-data/" + file + ".json")

ensure_mongo_indexes()

def compress_and_upload_image_to_s3(base64_data_uri, s3_key, quality=65, max_width=1200):
    """Decode a base64 data URI, compress to JPEG, and upload to S3.
    Returns (success, url_or_error).
    """
    try:
        import base64
        from io import BytesIO
        from PIL import Image

        # Strip the data URI prefix (e.g. "data:image/png;base64,")
        if "," in base64_data_uri:
            base64_data_uri = base64_data_uri.split(",", 1)[1]
        raw_bytes = base64.b64decode(base64_data_uri)

        img = Image.open(BytesIO(raw_bytes)).convert("RGB")

        # Resize down if wider than max_width while preserving aspect ratio
        if img.width > max_width:
            ratio = max_width / img.width
            img = img.resize((max_width, int(img.height * ratio)), Image.LANCZOS)

        out = BytesIO()
        img.save(out, format="JPEG", quality=quality, optimize=True)
        out.seek(0)

        return upload_bytes_to_s3(out.read(), s3_key, content_type="image/jpeg")
    except Exception as e:
        print(f"[compress_and_upload_image_to_s3] {s3_key}: {e}")
        return False, f"Image compression/upload failed: {str(e)}"


def upload_bytes_to_s3(file_bytes, s3_key, content_type="image/jpeg"):
    """Upload file bytes directly to S3 (e.g. from a Flask file upload).
    Returns (success, public_url_or_error_message).
    """
    try:
        from io import BytesIO
        s3_bucket = os.getenv("S3_BUCKET_NAME")
        aws_access_key = os.getenv("AWS_ACCESS_KEY_ID")
        aws_secret_key = os.getenv("AWS_SECRET_ACCESS_KEY")

        if not s3_bucket or not aws_access_key or not aws_secret_key:
            return False, "S3 configuration missing"

        s3_client = boto3.client(
            's3',
            aws_access_key_id=aws_access_key,
            aws_secret_access_key=aws_secret_key
        )
        s3_client.upload_fileobj(
            BytesIO(file_bytes),
            s3_bucket,
            s3_key,
            ExtraArgs={"ContentType": content_type}
        )
        return True, f"/api/s3-image/{s3_key}"
    except Exception as e:
        print(f"[upload_bytes_to_s3] {s3_key}: {e}")
        return False, f"S3 upload failed: {str(e)}"


# Module-level so tests can shrink it instead of waiting out the real
# ceiling -- see upload_to_s3's own comment for why this exists. Sized for
# the full-database backup zip (app_core.backup_database's own upload_to_s3
# call), which can legitimately be large enough to need boto3's full retry
# budget.
_S3_UPLOAD_TIMEOUT_SECONDS = 3000

# A much shorter ceiling for callers uploading one small file (a single
# archive_old_changes batch -- a few hundred KB at most -- or a tick
# summary text file), not the multi-collection backup zip. Without this,
# those callers inherited the same 3000s/50-minute ceiling sized for the
# big zip, so a genuinely stuck small-file upload (a 2026-12-09 recurrence
# of exactly this, on an archive batch) still blocked tick_status.running
# -- and therefore every future tick -- for up to 50 minutes before the
# watchdog fired, even though a file this size either uploads in seconds or
# is never going to succeed at all.
_S3_SMALL_FILE_UPLOAD_TIMEOUT_SECONDS = 120


def upload_to_s3(file_path, s3_key, timeout_seconds=None):
    """Upload a file to S3 bucket"""
    try:

        # S3 configuration
        s3_bucket = os.getenv("S3_BUCKET_NAME")
        aws_access_key = os.getenv("AWS_ACCESS_KEY_ID")
        aws_secret_key = os.getenv("AWS_SECRET_ACCESS_KEY")

        if not s3_bucket or not aws_access_key or not aws_secret_key:
            print("S3 upload skipped: missing S3 configuration.")
            return False, "S3 configuration missing"

        # Explicit, bounded timeouts/retries — without them boto3 falls back
        # to its own defaults, and upload_file's multipart TransferManager
        # can then wait on a stuck part with no overall deadline. This is
        # called unconditionally from archive_old_changes at the end of
        # every tick, with no heartbeat step of its own, so an unbounded
        # hang here looks identical to a tick stuck on whatever step was
        # last logged before it — same bug class as this file's MongoClient
        # timeouts above, and the same retries/timeout values already used
        # for the S3 download path elsewhere in this file.
        from botocore.config import Config as BotoConfig
        s3_client = boto3.client(
            's3',
            aws_access_key_id=aws_access_key,
            aws_secret_access_key=aws_secret_key,
            config=BotoConfig(
                retries={'max_attempts': 8, 'mode': 'standard'},
                connect_timeout=30,
                read_timeout=300,
            )
        )

        # Upload file. Run it in its own thread with a hard wall-clock
        # ceiling well above boto3's own worst-case retry budget (8
        # attempts * (30s connect + 300s read) ~= 44 minutes) -- a
        # 2026-12-09 incident found a tick stuck for 10+ hours inside this
        # exact call despite those bounds (almost certainly a stuck worker
        # thread/future inside upload_file's multipart TransferManager,
        # never a plain socket read that connect_timeout/read_timeout
        # would have caught). future.result(timeout=...) gives up on the
        # outer call regardless of what the inner thread is doing, so a
        # call that's genuinely stuck forever fails cleanly instead of
        # pinning the tick's background thread -- and the
        # tick_status.running lock it holds, blocking every future tick --
        # indefinitely. Deliberately NOT a `with ThreadPoolExecutor(...)`
        # block: that would wait for the stuck worker to finish on exit,
        # defeating the whole point. shutdown(wait=False) lets this
        # function return immediately; the one leaked worker thread (if
        # truly stuck) is harmless and goes away on the next dyno restart.
        effective_timeout = _S3_UPLOAD_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
        from concurrent.futures import ThreadPoolExecutor
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            future = executor.submit(s3_client.upload_file, file_path, s3_bucket, s3_key)
            try:
                future.result(timeout=effective_timeout)
            except TimeoutError:
                raise TimeoutError(f"S3 upload of {s3_key} did not finish within {effective_timeout} seconds")
        finally:
            executor.shutdown(wait=False)

        print(f"S3 upload success: {s3_bucket}/{s3_key}")
        return True, f"File uploaded to S3: {s3_bucket}/{s3_key}"
    except Exception as e:
        print(f"S3 upload failed: {str(e)}")
        return False, f"S3 upload failed: {str(e)}"

def backup_mongodb():
    """
    Creates a backup of the MongoDB database and sends it via email.
    Uses PyMongo directly instead of mongodump for Heroku compatibility.
    Returns a tuple of (success, message)
    """
    try:
        # Create backup directory if it doesn't exist
        backup_dir = os.path.join(os.getcwd(), 'backups')
        os.makedirs(backup_dir, exist_ok=True)
        
        # Generate timestamp for the backup filename
        timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        backup_filename = f"mongodb_backup_{timestamp}"
        backup_path = os.path.join(backup_dir, backup_filename)
        os.makedirs(backup_path, exist_ok=True)
        
        # Get MongoDB connection details
        mongo_uri = os.getenv("MONGO_URI", "")
        
        # Properly extract database name from URI without query parameters
        from urllib.parse import urlparse
        
        # Parse the MongoDB URI
        parsed_uri = urlparse(mongo_uri)
        
        # Extract just the database name (path without leading slash)
        db_name = parsed_uri.path.lstrip('/')
        
        # If there's a question mark in the db_name, only take what's before it
        if '?' in db_name:
            db_name = db_name.split('?')[0]
        
        print(f"Backing up {db_name} to {backup_path}")

        # Use PyMongo to create backup
        from pymongo import MongoClient
        import json
        
        client = MongoClient(
            mongo_uri,
            serverSelectionTimeoutMS=60000,
            connectTimeoutMS=60000,
            socketTimeoutMS=600000,
            wTimeoutMS=600000
        )
        db = client[db_name]

        # Get all collections
        collections = db.list_collection_names()

        collection_dir = os.path.join(backup_path, db_name)
        os.makedirs(collection_dir, exist_ok=True)

        # Each collection is dumped independently (its own file, no shared
        # state), and per the investigation into slow backups, most of the
        # wall-clock cost is server round-trip time to fill the *first*
        # batch of each query rather than raw transfer bandwidth — so
        # collections dumped concurrently mostly overlap that latency
        # instead of paying it one after another. Bounded (not one thread
        # per collection) so this doesn't pile extra concurrent load onto
        # what measurements showed is likely an already-throughput-limited
        # cluster tier.
        from concurrent.futures import ThreadPoolExecutor, as_completed
        _DUMP_MAX_WORKERS = 6

        def _dump_collection(collection_name):
            collection = db[collection_name]
            batch_size = 1000
            file_path = os.path.join(collection_dir, f"{collection_name}.json")

            # Explicit UTF-8: without it, open() defaults to the OS's
            # preferred locale encoding — a legacy codepage on Windows —
            # which can't represent every character a document might
            # contain and raises UnicodeEncodeError (see the same fix in
            # helpers/tick_helpers.py's give_tick_summary).
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write('[\n')
                first_doc = True

                # Use cursor with batch processing
                cursor = collection.find({}).batch_size(batch_size)

                for doc in cursor:
                    # Convert ObjectId to string for JSON serialization
                    if '_id' in doc and hasattr(doc['_id'], '__str__'):
                        doc['_id'] = str(doc['_id'])

                    # Convert any other ObjectId fields
                    for key, value in doc.items():
                        if hasattr(value, '__str__') and str(type(value)) == "<class 'bson.objectid.ObjectId'>":
                            doc[key] = str(value)

                    # Write document to file immediately
                    if not first_doc:
                        f.write(',\n')
                    json.dump(doc, f, default=str, indent=2)
                    first_doc = False

                f.write('\n]')

        with ThreadPoolExecutor(max_workers=_DUMP_MAX_WORKERS) as executor:
            futures = {executor.submit(_dump_collection, name): name for name in collections}
            for future in as_completed(futures):
                future.result()  # re-raise so a failed collection aborts the whole backup, same as before

        # Create a zip file of the backup with compression
        import zipfile
        
        zip_path = f"{backup_path}.zip"
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zipf:
            for root, dirs, files in os.walk(backup_path):
                for file in files:
                    file_path = os.path.join(root, file)
                    arcname = os.path.relpath(file_path, os.path.dirname(backup_path))
                    zipf.write(file_path, arcname)

        # Send email with the backup attached
        email_success, email_message = send_backup_email(zip_path, db_name, timestamp)
        
        # Clean up the unzipped directory to save space on Heroku
        import shutil
        shutil.rmtree(backup_path)
        
        # Upload to S3 if configured
        s3_success, s3_message = upload_to_s3(zip_path, f"backups/{os.path.basename(zip_path)}")
        
        # Clean up local zip file after S3 upload to save space
        if s3_success and os.path.exists(zip_path):
            os.remove(zip_path)
        
        return True, f"Backup created successfully. Email: {email_message}. S3: {s3_message}"

    except Exception as e:
        return False, f"Backup failed: {str(e)}"

def backup_mongodb_async():
    """
    Starts a MongoDB backup in a background thread.
    Returns a tuple of (success, message).
    """
    try:
        def _run_backup_and_log():
            success, message = backup_mongodb()
            status = "success" if success else "failure"
            print(f"Backup completed with {status}: {message}")

        thread = Thread(target=_run_backup_and_log)
        thread.daemon = True
        thread.start()
        return True, "Backup process started in background. Check logs for results."
    except Exception as e:
        return False, f"Failed to start backup thread: {str(e)}"

def send_backup_email(attachment_path, db_name, timestamp):
    """
    Sends an email with the backup file attached.
    """
    try:
        # Email configuration
        email_from = os.getenv("EMAIL_FROM", "")
        email_to = os.getenv("EMAIL_TO", "")
        email_password = os.getenv("EMAIL_PASSWORD", "")
        smtp_server = os.getenv("SMTP_SERVER", "smtp.gmail.com")
        smtp_port = int(os.getenv("SMTP_PORT", "587"))
        
        if not email_from or not email_to or not email_password:
            return False, "Email configuration missing"
        
        # Create message
        msg = MIMEMultipart()
        msg['From'] = email_from
        msg['To'] = email_to
        msg['Date'] = formatdate(localtime=True)
        msg['Subject'] = f"MongoDB Backup - {db_name} - {timestamp}"
        
        # Email body
        body = f"Attached is the MongoDB backup for {db_name} created on {timestamp}."
        msg.attach(MIMEText(body))
        
        # Attach the backup file
        with open(attachment_path, 'rb') as file:
            part = MIMEBase('application', 'zip')
            part.set_payload(file.read())
            encoders.encode_base64(part)
            part.add_header('Content-Disposition', f'attachment; filename="{os.path.basename(attachment_path)}"')
            msg.attach(part)
        
        # Send the email. Without an explicit timeout this call can block
        # forever on a stalled connection -- and since backup/restore and
        # every tick run this from a detached background thread (not an
        # HTTP request), gunicorn's --timeout never kicks in to kill it,
        # so a stuck SMTP handshake pins that thread's memory (including
        # the whole zip attachment already read into `msg`) until the dyno
        # is manually restarted.
        with smtplib.SMTP(smtp_server, smtp_port, timeout=30) as server:
            server.starttls()
            server.login(email_from, email_password)
            server.send_message(msg)
        
        return True, "Email sent successfully"

    except Exception as e:
        return False, f"Email failed: {str(e)}"

def send_storage_warning_email(used_mb, quota_mb, pct):
    """Send a plain-text warning that the database is approaching/over its
    storage quota. Mirrors send_backup_email's SMTP setup (same env vars,
    same bounded connect timeout, same reasoning for why it's bounded --
    this fires from inside a tick's synchronous path, see
    helpers/archive_helpers.py's check_and_alert_database_storage) but
    with no attachment.
    """
    try:
        email_from = os.getenv("EMAIL_FROM", "")
        email_to = os.getenv("EMAIL_TO", "")
        email_password = os.getenv("EMAIL_PASSWORD", "")
        smtp_server = os.getenv("SMTP_SERVER", "smtp.gmail.com")
        smtp_port = int(os.getenv("SMTP_PORT", "587"))

        if not email_from or not email_to or not email_password:
            return False, "Email configuration missing"

        msg = MIMEMultipart()
        msg['From'] = email_from
        msg['To'] = email_to
        msg['Date'] = formatdate(localtime=True)
        msg['Subject'] = f"Warning: MongoDB storage at {pct * 100:.0f}% ({used_mb:.0f} / {quota_mb} MB)"

        body = (
            f"The production MongoDB database is using {used_mb:.1f} MB of its "
            f"{quota_mb} MB quota ({pct * 100:.0f}%).\n\n"
            f"Writes get blocked outright once the quota is fully reached. The "
            f"changes collection is normally kept trimmed automatically each tick "
            f"(helpers/archive_helpers.py's archive_old_changes) -- if usage is "
            f"still climbing, consider running it manually ahead of schedule, or "
            f"upgrading the Atlas cluster tier.\n"
        )
        msg.attach(MIMEText(body))

        with smtplib.SMTP(smtp_server, smtp_port, timeout=30) as server:
            server.starttls()
            server.login(email_from, email_password)
            server.send_message(msg)

        return True, "Email sent successfully"

    except Exception as e:
        return False, f"Email failed: {str(e)}"

def iter_json_array_from_binary(binary_file, chunk_size=4 * 1024 * 1024):
    """Yield JSON objects from a binary file-like object (e.g. ZipExtFile).
    Reads binary chunks and decodes to UTF-8 directly, avoiding TextIOWrapper overhead.
    """
    decoder = json.JSONDecoder()
    buf = ''
    pos = 0
    in_array = False
    eof = False

    def ensure(n=1):
        nonlocal buf, pos, eof
        while len(buf) - pos < n and not eof:
            raw = binary_file.read(chunk_size)
            if not raw:
                eof = True
                break
            buf += raw.decode('utf-8', errors='replace')

    while True:
        ensure(1)
        if pos >= len(buf):
            break
        c = buf[pos]
        if c.isspace():
            pos += 1
            continue
        if c == '[':
            in_array = True
            pos += 1
        break

    if not in_array:
        return

    while True:
        while True:
            ensure(1)
            if pos >= len(buf):
                break
            c = buf[pos]
            if c.isspace() or c == ',':
                pos += 1
                continue
            break

        ensure(1)
        if pos >= len(buf):
            break
        if buf[pos] == ']':
            pos += 1
            break

        while True:
            try:
                obj, end = decoder.raw_decode(buf, pos)
                yield obj
                pos = end
                if pos > chunk_size:
                    buf = buf[pos:]
                    pos = 0
                break
            except json.JSONDecodeError:
                if eof:
                    raise
                # Must request MORE than what's already buffered past pos --
                # ensure(chunk_size) alone no-ops once the buffer already holds
                # a full chunk, which spins forever (no new bytes, no EOF, no
                # progress) on any single document bigger than one chunk_size
                # (e.g. a "changes" doc's before_data/after_data snapshot).
                ensure((len(buf) - pos) + chunk_size)


def restore_mongodb(backup_path=None, backup_date=None, s3_key=None, s3_bucket=None):
    """
    Restores MongoDB database from a backup.
    Uses PyMongo directly instead of mongorestore for Heroku compatibility.
    
    Args:
        backup_path: Direct path to the backup zip file
        backup_date: Date string in format 'YYYYMMDD_HHMMSS' to find a specific backup
        s3_key: S3 object key for the backup file
        s3_bucket: S3 bucket name containing the backup
        
    Returns:
        tuple: (success, message)
    """
    try:
        backup_dir = os.path.join(os.getcwd(), 'backups')
        
        # If S3 backup is specified, download it first
        if s3_key and s3_bucket:
            try:
                # Create S3 client with retries and generous timeouts
                from botocore.config import Config as BotoConfig
                from boto3.s3.transfer import TransferConfig as S3TransferConfig

                s3_client = boto3.client(
                    's3',
                    aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
                    aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
                    config=BotoConfig(
                        retries={'max_attempts': 8, 'mode': 'standard'},
                        connect_timeout=30,
                        read_timeout=300
                    )
                )
                
                # Ensure backup directory exists
                os.makedirs(backup_dir, exist_ok=True)
                
                # Set local path for downloaded file
                local_filename = os.path.basename(s3_key)
                local_path = os.path.join(backup_dir, local_filename)
                
                # Download the file with multipart transfer and limited concurrency (reduce memory)
                print(f"Downloading {s3_key} from S3 bucket {s3_bucket} to {local_path}")
                transfer_cfg = S3TransferConfig(
                    multipart_threshold=8 * 1024 * 1024,  # 8MB
                    multipart_chunksize=8 * 1024 * 1024,   # 8MB chunks
                    max_concurrency=4,                    # fewer threads to reduce memory
                    use_threads=True
                )
                s3_client.download_file(s3_bucket, s3_key, local_path, Config=transfer_cfg)
                
                # Set backup_path to the downloaded file
                backup_path = local_path
                
            except Exception as e:
                return False, f"Failed to download backup from S3: {str(e)}"
        
        # If no specific backup is provided, find the most recent one
        if not backup_path and not backup_date:
            # List all backup zip files and sort by name (which includes timestamp)
            backups = [f for f in os.listdir(backup_dir) 
                      if f.endswith('.zip') and f.startswith('mongodb_backup_')]
            
            if not backups:
                return False, "No backups found"
            
            # Sort by timestamp (newest first)
            backups.sort(reverse=True)
            backup_path = os.path.join(backup_dir, backups[0])
            
        # If date is provided, find that specific backup
        elif backup_date:
            backup_name = f"mongodb_backup_{backup_date}.zip"
            backup_path = os.path.join(backup_dir, backup_name)
            
        # Ensure the backup file exists
        if not os.path.exists(backup_path):
            return False, f"Backup file not found: {backup_path}"
        
        # Get MongoDB connection details
        mongo_uri = os.getenv("MONGO_URI", "")
        from urllib.parse import urlparse
        parsed_uri = urlparse(mongo_uri)
        db_name = parsed_uri.path.lstrip('/')
        if '?' in db_name:
            db_name = db_name.split('?')[0]

        from pymongo import MongoClient
        import json
        import zipfile
        from bson import ObjectId

        client = MongoClient(mongo_uri)
        db = client[db_name]

        def restore_objectids(obj, _parent_key=None):
            # Only convert to ObjectId when the containing key is '_id' or ends with
            # '_id'.  Fields like 'owner' and 'creator' store character IDs as plain
            # strings and must remain strings so that string-based queries still match.
            if isinstance(obj, dict):
                return {k: restore_objectids(v, _parent_key=k) for k, v in obj.items()}
            elif isinstance(obj, list):
                return [restore_objectids(item, _parent_key=_parent_key) for item in obj]
            elif (
                isinstance(obj, str)
                and len(obj) == 24
                and _parent_key is not None
                and (_parent_key == '_id' or _parent_key.endswith('_id'))
            ):
                try:
                    return ObjectId(obj)
                except Exception:
                    return obj
            return obj

        # Only convert top-level _id and known reference fields for collections that
        # store large nested blobs (before_data/after_data, or propagation_outbox's
        # changed_object -- a full snapshot of whatever nation/character/etc. changed,
        # saved for a deferred recalculation cascade).  Recursing into those blobs is
        # extremely slow (2026-12-29: just 1,688 propagation_outbox entries, averaging
        # ~94KB each thanks to changed_object, took minutes instead of seconds) and
        # converts strings that should remain as strings. Safe to skip: every known
        # reader of these blobs (e.g. get_dependent_objects's
        # `ObjectId(changed_object.get(target_field))`) already re-coerces whatever
        # type a field happens to be rather than assuming it was pre-converted.
        # "target" stores the ObjectId of the item being changed (not a string
        # reference); "changed_object_id" is propagation_outbox's equivalent.
        _SHALLOW_ID_FIELDS = {"_id", "target_id", "target", "requester", "approver", "changed_object_id"}
        _SHALLOW_ONLY_COLLECTIONS = {"changes", "propagation_outbox"}

        def restore_top_ids_only(doc):
            if not isinstance(doc, dict):
                return doc
            result = dict(doc)
            for field in _SHALLOW_ID_FIELDS:
                val = result.get(field)
                if isinstance(val, str) and len(val) == 24:
                    try:
                        result[field] = ObjectId(val)
                    except Exception:
                        pass
            return result

        COLLECTION_RESTORE_RENAME = {
            "map_tiles": "hex_map_tiles",
        }

        # tick_status is a live heartbeat, not game data — restoring it from
        # an old backup can leave it saying a tick is "running" forever (the
        # backup may have been taken mid-tick, and nothing will ever clear a
        # flag that was never actually set by a live tick). Leave whatever
        # is currently in the database alone instead of overwriting it.
        _SKIP_RESTORE_COLLECTIONS = {"tick_status"}

        # Stream directly from the zip — no disk extraction, avoiding ephemeral storage exhaustion.
        results = []
        with zipfile.ZipFile(backup_path, 'r') as zip_ref:
            json_members = [m for m in zip_ref.namelist() if m.endswith('.json')]

            if not json_members:
                return False, "No collection files found in backup"

            for member_path in json_members:
                basename = member_path.replace('\\', '/').split('/')[-1]
                file_collection_name = basename.replace('.json', '')
                collection_name = COLLECTION_RESTORE_RENAME.get(file_collection_name, file_collection_name)

                if collection_name in _SKIP_RESTORE_COLLECTIONS:
                    print(f"  Skipping {collection_name} (preserving live value, not restoring from backup)...")
                    results.append(f"{collection_name}(skipped)")
                    continue

                converter = restore_top_ids_only if collection_name in _SHALLOW_ONLY_COLLECTIONS else restore_objectids

                try:
                    existing = db.list_collection_names()
                    for name_to_drop in {collection_name, file_collection_name}:
                        if name_to_drop in existing:
                            print(f"  Dropping {name_to_drop}...")
                            db[name_to_drop].drop()

                    print(f"  Restoring {collection_name}...")
                    count = 0
                    failed = 0
                    batch = []
                    # Larger batches for large collections to reduce network round-trips.
                    batch_size = 500 if collection_name in _SHALLOW_ONLY_COLLECTIONS else 200

                    # insert_many(..., ordered=False) still RAISES a
                    # BulkWriteError for a batch that has even one bad
                    # document (duplicate key, schema validation, ...) —
                    # ordered=False only controls whether Mongo keeps
                    # inserting the REST of that one batch after a failure,
                    # not whether pymongo raises afterward. Before this fix,
                    # that exception was only caught at the PER-COLLECTION
                    # level (the `except Exception as collection_err`
                    # below), which aborted the rest of this collection's
                    # restore entirely — every document still left in the
                    # zip member after the failing batch was silently never
                    # even attempted. The only trace was a buried
                    # "(FAILED: ...)" in a log line that scrolls out of
                    # Heroku's log buffer within a couple of hours (see a
                    # 2026-12 incident: ~500 hex_map_tiles documents,
                    # clustered wherever they fell after the failure point
                    # in the dump file, went missing after a restore with
                    # no indication beyond that log line, which nobody was
                    # watching for live). Catching per-batch instead means
                    # one bad batch is skipped and reported, and every
                    # other batch in the collection still restores.
                    def _insert_batch(items, label):
                        nonlocal failed
                        try:
                            db[collection_name].insert_many(items, ordered=False)
                        except Exception as batch_err:
                            failed += len(items)
                            print(f"  RESTORE BATCH ERROR in {collection_name} ({label}): {batch_err}")

                    with zip_ref.open(member_path) as zip_entry:
                        try:
                            for doc in iter_json_array_from_binary(zip_entry):
                                doc = converter(doc)
                                batch.append(doc)
                                count += 1
                                if len(batch) >= batch_size:
                                    _insert_batch(batch, f"docs {count - len(batch) + 1}-{count}")
                                    batch.clear()
                                if count % 2000 == 0:
                                    print(f"  RESTORE {collection_name}: {count} documents so far...")
                        except json.JSONDecodeError as parse_err:
                            print(f"  RESTORE parse error in {collection_name} at doc {count}: {parse_err}")

                        if batch:
                            _insert_batch(batch, f"final {len(batch)} docs")

                    restored = count - failed
                    print(f"  RESTORE {collection_name}: {restored}/{count} documents" + (f" ({failed} failed)" if failed else ""))
                    results.append(f"{collection_name}({restored}/{count})" if failed else f"{collection_name}({count})")

                except Exception as collection_err:
                    print(f"  RESTORE ERROR {collection_name}: {collection_err}")
                    results.append(f"{collection_name}(FAILED: {collection_err})")

        summary = ", ".join(results)
        return True, f"Database restored from {backup_path}. Collections: {summary}"

    except Exception as e:
        return False, f"Restore failed: {str(e)}"

def _launch_restore_dyno(backup_path=None, backup_date=None, s3_key=None, s3_bucket=None):
    """Ask Heroku's Platform API to run scripts/run_production_restore.py
    on its own one-off dyno, isolated from the web dyno -- same isolation
    helpers/tick_helpers.py's _launch_tick_dyno uses for ticks, after a
    2026-12-29 incident where restore_mongodb_async's in-process
    background thread saturated the Mongo connection/CPU budget the web
    dyno's other gunicorn workers needed, causing an unrelated request's
    query to hang past gunicorn's --timeout and get killed.

    Restore params are simple enough to pass as plain CLI args (unlike a
    tick's many checkbox options, which need the Mongo-queue approach
    _launch_tick_dyno uses) -- shlex.quote'd since backup_path ultimately
    comes from an admin's form submission.

    Returns (True, message) once the dyno has actually been requested, or
    (False, message) if HEROKU_API_KEY/HEROKU_APP_NAME aren't configured
    (local dev, tests) or the Heroku API call itself failed -- callers
    fall back to the old in-process Thread in either case, rather than
    silently dropping the restore request."""
    api_key = os.getenv("HEROKU_API_KEY")
    app_name = os.getenv("HEROKU_APP_NAME")
    if not api_key or not app_name:
        return False, "HEROKU_API_KEY/HEROKU_APP_NAME not configured"

    import shlex
    arg_parts = []
    if backup_path:
        arg_parts += ["--backup-path", shlex.quote(backup_path)]
    if backup_date:
        arg_parts += ["--backup-date", shlex.quote(backup_date)]
    if s3_key:
        arg_parts += ["--s3-key", shlex.quote(s3_key)]
    if s3_bucket:
        arg_parts += ["--s3-bucket", shlex.quote(s3_bucket)]
    command = "python scripts/run_production_restore.py " + " ".join(arg_parts)

    try:
        import requests
        dyno_size = os.getenv("RESTORE_DYNO_SIZE", "basic")
        resp = requests.post(
            f"https://api.heroku.com/apps/{app_name}/dynos",
            headers={
                "Accept": "application/vnd.heroku+json; version=3",
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={"command": command, "attach": False, "size": dyno_size},
            timeout=15,
        )
        if resp.status_code >= 300:
            return False, f"Heroku API error {resp.status_code}: {resp.text[:300]}"
        dyno_name = resp.json().get("name", "?")
        return True, f"Restore dyno {dyno_name} launched. Check logs for results."
    except Exception as e:
        return False, f"Failed to launch restore dyno: {e}"


def restore_mongodb_async(backup_path=None, backup_date=None, s3_key=None, s3_bucket=None):
    """Runs the restore on its own one-off dyno if Heroku API credentials
    are configured (see _launch_restore_dyno), else falls back to the old
    in-process background thread (local dev, tests, or a Heroku API
    failure) -- same isolation/fallback pattern
    helpers/tick_helpers.py's run_tick_async uses for ticks. After a
    thread-based restore completes, re-creates indexes so sort queries
    work without disk-use errors (the isolated-dyno path does this itself
    in scripts/run_production_restore.py).
    """
    launched, message = _launch_restore_dyno(
        backup_path=backup_path, backup_date=backup_date, s3_key=s3_key, s3_bucket=s3_bucket,
    )
    if launched:
        return True, message

    try:
        def _run_restore_and_log():
            success, message = restore_mongodb(
                backup_path=backup_path,
                backup_date=backup_date,
                s3_key=s3_key,
                s3_bucket=s3_bucket,
            )
            if success:
                ensure_mongo_indexes()
            status = "success" if success else "failure"
            print(f"Restore completed with {status}: {message}")

        thread = Thread(target=_run_restore_and_log)
        thread.daemon = True
        thread.start()
        return True, "Restore process started in background. Check server logs for completion status."
    except Exception as e:
        return False, f"Failed to start restore thread: {str(e)}"
