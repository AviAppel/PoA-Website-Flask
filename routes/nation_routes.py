from flask import Blueprint, render_template, request, redirect, flash, g, current_app, jsonify, abort
import os
import re
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from helpers.data_helpers import get_data_on_category, get_data_on_item, get_dropdown_options
from helpers.render_helpers import get_linked_objects, get_linked_objects_parallel
from helpers.change_helpers import request_change, approve_change, system_approve_change, deep_merge, is_tick_locked
from helpers.form_helpers import validate_form_with_jsonschema
from helpers.auth_helpers import owner_required
from app_core import category_data, mongo, json_data, find_dict_in_list, upload_bytes_to_s3, app
from helpers.auth_helpers import admin_required
from pymongo import ASCENDING
from pymongo.errors import PyMongoError
from forms import form_generator, wtform_to_json
import json
from time import perf_counter
from calculations.field_calculations import (
    calculate_all_fields, _resolve_def, check_upgrade_requirements, get_district_inactive_reason,
    calculate_unit_strength, load_db_units, BASTION_KEY, BASTION_UNIT_FIELDS,
)
from bson import ObjectId
from helpers.visibility_helpers import get_item_visibility, log_visibility_bypass, strip_form_data_to_tier, nation_field_tier

# Exposed so templates can hide a district upgrade toggle until its
# requirements (e.g. a researched technology) are actually met.
app.jinja_env.globals.update(check_upgrade_requirements=check_upgrade_requirements)
# Exposed so district_card (templates/_district_macros.html) can show a
# built district as inactive when its tier-chain support (a lower-tier
# district of the same category) is missing, with a player-facing
# explanation of what's needed to reactivate it.
app.jinja_env.globals.update(get_district_inactive_reason=get_district_inactive_reason)
# Exposed so nation_owner.html can gate individual fields/rows by their own
# required visibility tier instead of an entire section sharing one tier.
app.jinja_env.globals.update(nation_field_tier=nation_field_tier)

# Keywords used by race_trait_is_war_relevant below to flag a trait as
# unit/war-relevant: anything that touches units at all (combat stats,
# civilian units, unit movement/terrain cost, mercenary units, etc.), plus
# a few unit-wide concepts (strength, attrition) whose field keys don't
# literally say "unit" but still affect how a nation's forces perform.
# "range" is deliberately NOT included: no current trait key uses it for a
# unit stat, and a naive match would wrongly flag Swift's unrelated
# "diplomatic_range". Matched on underscore-delimited word boundaries (not
# a bare substring search) so e.g. "unit" doesn't also match "...at_united".
_RACE_TRAIT_WAR_KEYWORDS = (
    "unit", "units", "attack", "defense", "morale", "damage", "retaliation",
    "armor", "strength", "attrition",
)
_RACE_TRAIT_WAR_PATTERN = re.compile(
    r"(?:^|_)(?:" + "|".join(_RACE_TRAIT_WAR_KEYWORDS) + r")(?:_|$)"
)

def race_trait_is_war_relevant(trait_type, trait_value):
    """Whether a race's positive_trait/negative_trait value grants a modifier
    that affects units in any way — used to highlight war-relevant traits on
    the nation view page's military preview."""
    if not trait_value or trait_value == "None":
        return False
    races_schema = category_data["races"]["schema"]
    field_def = races_schema.get("properties", {}).get(trait_type, {})
    law_def = field_def.get("laws", {}).get(trait_value, {})
    if not isinstance(law_def, dict):
        return False
    for key in law_def:
        if key == "_modifiers" or not isinstance(key, str):
            continue
        if _RACE_TRAIT_WAR_PATTERN.search(key):
            return True
    return False

# Exposed so nation_owner.html's military preview can bold/color-highlight a
# racial trait that affects units in any way, instead of every trait looking
# equally important at a glance.
app.jinja_env.globals.update(race_trait_is_war_relevant=race_trait_is_war_relevant)
# Exposed so nation_owner.html's unit tables can show each unit's combat
# power score (computed from its live, nation-buffed effective_stats) without
# this needing to be cached onto the nation document itself.
app.jinja_env.globals.update(calculate_unit_strength=calculate_unit_strength)
app.jinja_env.globals.update(BASTION_KEY=BASTION_KEY, BASTION_UNIT_FIELDS=BASTION_UNIT_FIELDS)

nation_routes = Blueprint("nation_routes", __name__)

POP_PAGE_SIZE = 100

# Process-level cache for static game config data (cleared by process restart)
import time as _time
_DISTRICT_CACHE: dict = {}
_DISTRICT_CACHE_TTL = 300  # 5 minutes

def _get_district_defs():
    """Return (district_defs_full, district_defs_map, district_categories), cached."""
    now = _time.time()
    if _DISTRICT_CACHE and _DISTRICT_CACHE.get("ts", 0) + _DISTRICT_CACHE_TTL > now:
        return (
            _DISTRICT_CACHE["defs"],
            _DISTRICT_CACHE["defs_map"],
            _DISTRICT_CACHE["categories"],
        )
    from pymongo import ASCENDING as _ASC
    defs_full = list(mongo.db.district_defs.find(
        {}, {"_id": 0}
    ).sort([("category", _ASC), ("tier", _ASC), ("display_name", _ASC)]))
    defs_map = {d["key"]: d for d in defs_full if "key" in d}
    categories = {
        c["key"]: c.get("display_name", c["key"])
        for c in mongo.db.district_categories.find({}, {"key": 1, "display_name": 1, "_id": 0})
    }
    _DISTRICT_CACHE.update({"ts": now, "defs": defs_full, "defs_map": defs_map, "categories": categories})
    return defs_full, defs_map, categories


def _reconcile_district_upgrades(dist, live_upgrades):
    """Strip the UI-only `upgrades_snapshot` field from a single submitted
    district dict and, if its `upgrades` weren't deliberately changed from
    what was rendered (submitted == snapshot), overwrite with the live DB
    value so a stale/unrelated submission can't revert upgrades purchased
    elsewhere since the page was loaded. Mutates `dist` in place.
    """
    snapshot_raw = dist.pop("upgrades_snapshot", None)
    try:
        snapshot = json.loads(snapshot_raw) if isinstance(snapshot_raw, str) else (snapshot_raw or [])
    except (json.JSONDecodeError, TypeError):
        snapshot = []
    if dist.get("upgrades") == snapshot:
        dist["upgrades"] = live_upgrades


def _deserialize_district_upgrades(dist):
    """Parse a submitted district's `upgrades` field back from the JSON
    string DistrictDict's hidden input carries into a list, in place."""
    if isinstance(dist.get('upgrades'), str):
        try:
            dist['upgrades'] = json.loads(dist['upgrades'])
        except (json.JSONDecodeError, TypeError):
            dist['upgrades'] = []


def _restore_live_district_upgrades(form_data, nation):
    """Guard against reverting upgrades purchased since the edit page loaded,
    without discarding a deliberate checkbox toggle made in this submission.

    District upgrades are purchased via a dedicated route that writes directly
    to Mongo ($push), bypassing the change-request system entirely. The edit
    form only ever knows whatever `upgrades` looked like when the page was
    rendered, so an unrelated edit submitted from a stale-loaded page would
    otherwise silently revert any upgrades purchased since.

    `upgrades_snapshot` (see forms.py's DistrictDict) mirrors `upgrades` as it
    was when the page was rendered and never changes client-side. Comparing
    the submitted `upgrades` against it is the only reliable way to tell
    "user toggled this in this submission" (differs from the snapshot) apart
    from "unrelated/stale submission" (matches the snapshot) — only the
    latter gets overwritten with the live DB value. Also applied to
    `imperial_district`, a single (non-list) field that reuses the same
    DistrictDict form and therefore carries the same `upgrades_snapshot`.

    Must run BEFORE _normalize_item_ids (called inside request_change) renames
    the raw form's `item_id` field to `_id` — at this point in the route,
    submitted district dicts still use WTForms' `item_id` key (DistrictDict
    uses `item_id = HiddenField('_id')` since WTForms can't register
    underscore-prefixed field names), while the live `nation` doc uses `_id`.
    """
    live_upgrades_by_id = {
        d.get("_id"): d.get("upgrades", [])
        for d in nation.get("districts", []) if isinstance(d, dict)
    }
    for dist in form_data.get("districts", []):
        dist_id = dist.get("item_id") or dist.get("_id")
        _reconcile_district_upgrades(dist, live_upgrades_by_id.get(dist_id, dist.get("upgrades", [])))

    imperial_dist = form_data.get("imperial_district")
    if isinstance(imperial_dist, dict):
        live_imperial = nation.get("imperial_district") or {}
        _reconcile_district_upgrades(imperial_dist, live_imperial.get("upgrades", []))


def _clean_bastion_units(form_data, nation):
    """Keep submitted unit picks only on Bastions. Every district shares one
    form, so the others come back with blank picks: those are left out, or
    recorded as cleared if the district had some stored (e.g. it was a Bastion
    until this edit). Like _restore_live_district_upgrades, this must run
    before item_id is renamed to _id."""
    stored_by_id = {d.get("_id"): d for d in nation.get("districts") or [] if isinstance(d, dict)}
    imperial = form_data.get("imperial_district")
    for dist in (form_data.get("districts") or []) + ([imperial] if isinstance(imperial, dict) else []):
        stored = stored_by_id.get(dist.get("item_id") or dist.get("_id")) or {}
        for field in BASTION_UNIT_FIELDS:
            value = dist.pop(field, None) or ""
            if dist.get("def_key") != BASTION_KEY:
                value = ""
            if value or field in stored:
                dist[field] = value


def _bastion_unit_choices():
    """Every unit name in alphabetical order, with the era in front when several
    eras share a name ("Classical Light Infantry"). Ruler units are left out:
    their stats and costs aren't worked out per nation."""
    return sorted(load_db_units(), key=str.casefold)


def _apply_paid_concessions(form_data, nation):
    """If the edit form's Reset Concessions button was used, add the cleared
    concession amounts to the nation's resource stockpile (capped to capacity).
    The button stashes the owed amounts in the hidden `paid_concessions` field."""
    try:
        paid = json.loads(request.form.get("paid_concessions") or "{}")
    except (json.JSONDecodeError, TypeError):
        return
    if not isinstance(paid, dict) or not paid:
        return
    storage = dict(form_data.get("resource_storage") or nation.get("resource_storage") or {})
    caps = nation.get("nation_resource_capacity") or {}
    for res, qty in paid.items():
        if not isinstance(qty, (int, float)) or qty <= 0:
            continue
        new_amount = storage.get(res, 0) + qty
        cap = caps.get(res)
        if cap is not None:
            new_amount = min(new_amount, cap)
        storage[res] = new_amount
    form_data["resource_storage"] = storage


def _validate_tech_costs(form_data):
    """Return (True, None) or (False, error_message) checking each tech's submitted
    cost is at least floor(base_cost / 2).  Techs with base_cost == 0 are skipped."""
    tech_json = json_data.get("tech", {})
    technologies = form_data.get("technologies", {})
    if not isinstance(technologies, dict):
        return True, None
    errors = []
    for tech_id, tech_data in technologies.items():
        if not isinstance(tech_data, dict):
            continue
        submitted_cost = tech_data.get("cost")
        if submitted_cost is None:
            # A manually-set cost left blank saves as a permanent None —
            # _update_tech_costs (helpers/change_helpers.py) skips
            # recalculating any tech with cost_manually_set=True, so unlike
            # an auto-managed tech (which gets a real value recomputed next
            # pass regardless of what's submitted here), this can never
            # self-heal and crashes the edit form on every future load.
            if tech_data.get("cost_manually_set"):
                display_name = tech_json.get(tech_id, {}).get("display_name", tech_id)
                errors.append(
                    f"'{display_name}' has 'Cost Manually Set' checked but no cost was entered."
                )
            continue
        base_cost = tech_json.get(tech_id, {}).get("cost", 0)
        if base_cost <= 0:
            continue
        min_cost = (base_cost + 1) // 2
        if submitted_cost < min_cost:
            display_name = tech_json.get(tech_id, {}).get("display_name", tech_id)
            errors.append(
                f"'{display_name}' has a minimum cost of {min_cost} "
                f"(half of its base cost of {base_cost}, rounded up), but {submitted_cost} was submitted."
            )
    if errors:
        prefix = "Techs have a minimum cost equal to half their base cost (rounded up). "
        return False, prefix + " | ".join(errors)
    return True, None


def _to_object_ids(id_list):
    object_ids = []
    for item_id in id_list:
        try:
            object_ids.append(ObjectId(item_id))
        except Exception:
            continue
    return object_ids

def _fetch_nation_pops_page(nation_id, page, page_size, pops_schema):
    nation_id_str = str(nation_id)
    pop_query = {"nation": nation_id_str}
    total_pops = mongo.db.pops.count_documents(pop_query)

    total_pages = max(1, (total_pops + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))
    skip = (page - 1) * page_size

    sort_by = pops_schema.get("sort_by", ["race", "culture", "religion"])
    sort_tuples = [(field, ASCENDING) for field in sort_by] if isinstance(sort_by, list) else [(sort_by, ASCENDING)]

    pops = list(
        mongo.db.pops.find(pop_query, {"_id": 1, "race": 1, "culture": 1, "religion": 1, "slave": 1, "diseases": 1})
        .sort(sort_tuples)
        .skip(skip)
        .limit(page_size)
    )

    race_ids = list({pop.get("race", "") for pop in pops if pop.get("race")})
    culture_ids = list({pop.get("culture", "") for pop in pops if pop.get("culture")})
    religion_ids = list({pop.get("religion", "") for pop in pops if pop.get("religion")})

    races = list(mongo.db.races.find({"_id": {"$in": _to_object_ids(race_ids)}}, {"_id": 1, "name": 1}))
    cultures = list(mongo.db.cultures.find({"_id": {"$in": _to_object_ids(culture_ids)}}, {"_id": 1, "name": 1}))
    religions = list(mongo.db.religions.find({"_id": {"$in": _to_object_ids(religion_ids)}}, {"_id": 1, "name": 1}))

    race_lookup = {str(item["_id"]): {"name": item.get("name", "Unknown"), "link": f"/races/item/{item.get('name', item['_id'])}"} for item in races}
    culture_lookup = {str(item["_id"]): {"name": item.get("name", "Unknown"), "link": f"/cultures/item/{item.get('name', item['_id'])}"} for item in cultures}
    religion_lookup = {str(item["_id"]): {"name": item.get("name", "Unknown"), "link": f"/religions/item/{item.get('name', item['_id'])}"} for item in religions}

    for pop in pops:
        pop["link"] = f"/pops/item/{pop.get('_id')}"
        pop["linked_objects"] = {
            "race": race_lookup.get(pop.get("race", ""), None),
            "culture": culture_lookup.get(pop.get("culture", ""), None),
            "religion": religion_lookup.get(pop.get("religion", ""), None),
        }

    return pops, {
        "page": page,
        "page_size": page_size,
        "total_items": total_pops,
        "total_pages": total_pages,
        "has_prev": page > 1,
        "has_next": page < total_pages,
        "prev_page": page - 1,
        "next_page": page + 1,
    }


def _nomad_territory_node_types(nation, hex_tiles=None):
    """For a nomadic nation, the sorted node resource types anywhere in its
    territory; None for a non-nomadic nation.

    District cards use this to show synergies the way DistrictAdapter applies
    them: a nomad's districts aren't tied to a tile, so a synergy is active
    whenever its required node exists anywhere in territory. hex_tiles, when
    given, are already-fetched owned tiles with node.resource_type (saves a
    query on the view page)."""
    from helpers.ai_decision_helpers import _nation_is_nomadic
    if not _nation_is_nomadic(nation):
        return None
    if hex_tiles is None:
        types = mongo.db.hex_map_tiles.distinct(
            "node.resource_type", {"owner": nation.get("name", "")}
        )
    else:
        types = [(t.get("node") or {}).get("resource_type") for t in hex_tiles]
    return sorted({t for t in types if t and t != "resource"})


def _fetch_active_wars_for_nation(nation_id_str):
    """Active wars (session_declared <= current session <= session_ended,
    or still ongoing) this nation is a participant in, each with the
    opponent nation name(s) and this nation's own stance.

    Deliberately NOT routed through get_linked_objects_parallel's generic
    "wars" field — that's excluded from this page's linked_objects
    specifically because its linkCollection resolution does one query per
    war_link plus a separate unbatched find_one per linked war (see
    nation_item's own comment on why wars/markets/etc. were dropped). This
    is a small, nation-scoped query instead: one war_links lookup, one
    batched wars fetch, one batched war_links-for-those-wars fetch, one
    batched nations fetch for the opponents — four queries total regardless
    of how many wars/participants are involved, same "active" definition
    nation_war_support_tick/nation_infamy_decay_tick already use (helpers/
    tick_helpers.py)."""
    own_links = list(mongo.db.war_links.find({"participant": nation_id_str}))
    if not own_links:
        return []

    global_modifiers = mongo.db.global_modifiers.find_one({"name": "global_modifiers"}, {"session_counter": 1})
    current_session = global_modifiers.get("session_counter", 0) if global_modifiers else 0

    war_ids = list({link["war"] for link in own_links if link.get("war")})
    wars_by_id = {
        str(w["_id"]): w
        for w in mongo.db.wars.find({"_id": {"$in": _to_object_ids(war_ids)}})
    }

    active_war_ids = []
    own_stance_by_war = {}
    for link in own_links:
        war = wars_by_id.get(link.get("war"))
        if not war:
            continue
        session_declared = war.get("session_declared", 0)
        session_ended = war.get("session_ended", None)
        if session_declared <= current_session and (session_ended is None or session_ended >= current_session):
            active_war_ids.append(link["war"])
            own_stance_by_war[link["war"]] = link.get("stance", "")

    if not active_war_ids:
        return []

    all_links = list(mongo.db.war_links.find({"war": {"$in": active_war_ids}}))
    opponent_ids = {
        link["participant"] for link in all_links
        if link.get("participant") and link["participant"] != nation_id_str
    }
    opponent_names = {
        str(n["_id"]): n.get("name", "Unknown")
        for n in mongo.db.nations.find({"_id": {"$in": _to_object_ids(opponent_ids)}}, {"name": 1})
    }
    # Mercenary companies can be participants too.
    company_ids = opponent_ids - opponent_names.keys()
    if company_ids:
        for company in mongo.db.mercenaries.find({"_id": {"$in": _to_object_ids(company_ids)}}, {"name": 1}):
            opponent_names[str(company["_id"])] = company.get("name", "Unknown")

    war_types = json_data.get("war_types", {})
    active_wars = []
    for war_id in active_war_ids:
        war = wars_by_id[war_id]
        opponents = [
            {"name": opponent_names.get(link["participant"], "Unknown"), "stance": link.get("stance", "")}
            for link in all_links
            if link.get("war") == war_id and link.get("participant") != nation_id_str
        ]
        opponents.sort(key=lambda o: o["name"])
        war_type_data = war_types.get(war.get("war_type", ""), {})
        active_wars.append({
            "name": war.get("name", "Unknown War"),
            "war_type_display": war_type_data.get("display_name", war.get("war_type", "")),
            "own_stance": own_stance_by_war.get(war_id, ""),
            "opponents": opponents,
            "session_declared": war.get("session_declared", 0),
            "link": f"/wars/item/{war.get('name', '')}",
        })
    active_wars.sort(key=lambda w: w["name"])
    return active_wars


def _fetch_markets_for_nation(nation_id_str):
    """Markets this nation is a member of (via market_links) and/or the
    market_head/owner of, each with its type and this nation's safety
    stance if it's a member.

    Deliberately NOT routed through get_linked_objects_parallel's generic
    "markets"/"owned_markets" fields — same N+1 reason "wars" is excluded
    (see nation_item's own comment: linkCollection resolution does one
    query per link plus a separate unbatched find_one per linked target).
    This is a small, nation-scoped query instead: one market_links lookup,
    one owned-markets lookup, one batched markets fetch — three queries
    total regardless of how many markets are involved.
    """
    own_links = list(mongo.db.market_links.find(
        {"member": nation_id_str}, {"market": 1, "market_safety_stance": 1}
    ))
    stance_by_market_id = {
        link["market"]: link.get("market_safety_stance", "")
        for link in own_links if link.get("market")
    }

    owned_market_ids = {
        str(m["_id"]) for m in mongo.db.markets.find({"market_head": nation_id_str}, {"_id": 1})
    }

    market_ids = set(stance_by_market_id) | owned_market_ids
    if not market_ids:
        return []

    markets_by_id = {
        str(m["_id"]): m
        for m in mongo.db.markets.find({"_id": {"$in": _to_object_ids(market_ids)}}, {"name": 1, "market_type": 1})
    }

    markets = []
    for market_id in market_ids:
        market = markets_by_id.get(market_id)
        if not market:
            continue
        markets.append({
            "name": market.get("name", "Unknown"),
            "market_type": market.get("market_type", ""),
            "is_owner": market_id in owned_market_ids,
            "safety_stance": stance_by_market_id.get(market_id, ""),
            "link": f"/markets/item/{market.get('name', '')}",
        })
    markets.sort(key=lambda m: m["name"])
    return markets


def _save_page_cache(nation, update):
    """Store values worked out while showing a nation page. The page already
    has them, so it still loads when the database refuses the save, e.g.
    because it is full."""
    try:
        mongo.db.nations.update_one({"_id": nation["_id"]}, update)
    except PyMongoError as e:
        current_app.logger.warning("Couldn't save the page cache of nation %s: %s", nation.get("name"), e)


@nation_routes.route("/nations/item/<item_ref>")
def nation_item(item_ref):
    """Display a nation's details"""
    request_start = perf_counter()
    timings = {}

    # Before the normal lookup, check if this is an old name that was renamed.
    # get_data_on_item aborts with 404 if not found, so we check previous_names first.
    if not mongo.db.nations.find_one({"name": item_ref}, {"_id": 1}):
        successor = mongo.db.nations.find_one(
            {"previous_names": item_ref}, {"name": 1}
        )
        if successor:
            return redirect(f"/nations/item/{successor['name']}", code=301)

    phase_start = perf_counter()
    schema, db, nation = get_data_on_item("nations", item_ref)
    timings["get_data_on_item_ms"] = round((perf_counter() - phase_start) * 1000, 2)

    phase_start = perf_counter()
    # markets/owned_markets/factions/hired_mercenaries are never read from
    # linked_objects anywhere in nation_owner.html's view-mode render —
    # confirmed by grepping the template. "wars" used to be excluded for the
    # same reason (plus being one of the two most expensive linked_objects
    # fields to compute — linkCollection join-table fields do 1 query for
    # every link PLUS a separate find_one per link's target, unbatched) —
    # now shown in the military tab via _fetch_active_wars_for_nation's own
    # small, nation-scoped, fully-batched query instead, so it stays
    # excluded here specifically to avoid paying for the expensive generic
    # path too. The remaining ~10 fields (region, primary_race/culture/
    # religion, overlord, rulers, vassals, both diplomatic_relations,
    # wonders) are all genuinely used, but each is an independent round
    # trip to a different collection — on a real connection those sum
    # linearly (measured ~500-700ms sequential), so they're fetched
    # concurrently instead.
    linked_objects = get_linked_objects_parallel(
        schema, nation,
        exclude_fields={"pops", "wars", "markets", "owned_markets", "factions", "hired_mercenaries"},
    )
    timings["get_linked_objects_ms"] = round((perf_counter() - phase_start) * 1000, 2)

    phase_start = perf_counter()
    active_wars = _fetch_active_wars_for_nation(str(nation.get("_id", "")))
    timings["get_active_wars_ms"] = round((perf_counter() - phase_start) * 1000, 2)

    nation_markets = _fetch_markets_for_nation(str(nation.get("_id", "")))

    phase_start = perf_counter()
    pop_page = request.args.get("pop_page", default=1, type=int)
    pop_page = pop_page if pop_page and pop_page > 0 else 1
    pops, pop_pagination = _fetch_nation_pops_page(
        nation.get("_id"),
        pop_page,
        POP_PAGE_SIZE,
        schema.get("properties", {}).get("pops", {})
    )
    linked_objects["pops"] = pops
    timings["load_pops_page_ms"] = round((perf_counter() - phase_start) * 1000, 2)

    phase_start = perf_counter()
    user_is_owner = False
    if g.user:
        user = mongo.db.players.find_one({"id": g.user.get("id")})
        if user:
            user_id_str = str(user["_id"])
            if user_id_str in nation.get("players", []):
                user_is_owner = True
            else:
                user_characters = list(mongo.db.characters.find({"player": user_id_str}))
                for character in user_characters:
                    if str(character.get("ruling_nation_org", "")) == str(nation["_id"]):
                        user_is_owner = True
                        break
    timings["ownership_check_ms"] = round((perf_counter() - phase_start) * 1000, 2)
    
    if not isinstance(nation.get("jobs"), dict):
        nation["jobs"] = {}

    calc_timings = {}
    breakdowns = nation.get("breakdowns", None)
    required_breakdown_keys = {"stability_gain_chance", "stability_loss_chance", "stability_gain_chance_cap", "stability_loss_chance_cap", "resource_production", "resource_consumption", "money_income", "job_production", "job_consumption"}
    has_cached_breakdowns = isinstance(breakdowns, dict) and required_breakdown_keys.issubset(set(breakdowns.keys())) and "slave_capacity" in nation

    timings["calculate_all_fields_ms"] = 0.0
    timings["used_cached_calculations"] = True

    # Fallback path for older nations missing cached calculations or breakdowns.
    if not has_cached_breakdowns:
        timings["used_cached_calculations"] = False
        phase_start = perf_counter()
        calculated_values, breakdowns = calculate_all_fields(
            deepcopy(nation),
            schema,
            "nation",
            return_breakdowns=True,
            instrumentation=calc_timings
        )
        timings["calculate_all_fields_ms"] = round((perf_counter() - phase_start) * 1000, 2)
        nation.update(calculated_values)
        nation["breakdowns"] = breakdowns

        phase_start = perf_counter()
        from calculations.visibility import collect_visibility_modifiers as _collect_vis_mods
        nation["visibility_modifiers"] = _collect_vis_mods(nation)
        _save_page_cache(
            nation,
            {
                "$set": {**calculated_values, "breakdowns": breakdowns, "visibility_modifiers": nation["visibility_modifiers"]},
                "$unset": {"_calc_cache": ""}
            }
        )
        timings["cache_backfill_ms"] = round((perf_counter() - phase_start) * 1000, 2)
    else:
        timings["cache_backfill_ms"] = 0.0
    
    user_can_edit_pops = user_is_owner or bool(g.user and g.user.get("is_admin"))

    # --- Visibility ---
    from calculations.visibility import get_viewer_nations, compute_visibility, collect_visibility_modifiers
    if has_cached_breakdowns or "visibility_modifiers" not in nation:
        nation["visibility_modifiers"] = collect_visibility_modifiers(nation)
        _save_page_cache(nation, {"$set": {"visibility_modifiers": nation["visibility_modifiers"]}})

    visibility_bypassed = bool(
        (g.user and (g.user.get("is_admin") or getattr(g, 'is_rp_mod', False)) and request.args.get("bypass_visibility") == "1")
        or getattr(g, 'is_non_player_admin', False)
        or getattr(g, 'is_non_player_rp_mod', False)
    )
    if visibility_bypassed:
        visibility_level = 4
    elif user_is_owner:
        visibility_level = 4
    else:
        viewer_nations = get_viewer_nations(g.user) if g.user else []
        if not viewer_nations:
            visibility_level = 0
        else:
            visibility_level = compute_visibility(viewer_nations, str(nation["_id"]))

    pending_nation = None
    pending_breakdowns = None
    phase_start = perf_counter()
    try:
        pending_changes = list(mongo.db.changes.find({
            "target": nation["_id"],
            "status": "Pending",
            "change_type": "Update",
            "target_collection": "nations"
        }).sort("time_requested", 1))
        if pending_changes:
            # This preview used to run a full, completely uncached
            # calculate_all_fields on EVERY page view whenever any pending
            # change existed — measured live at ~24s for a nation with two
            # pending changes, on top of everything else the page already
            # does (the nation's OWN breakdowns are cached; this preview
            # never was). Cached the same way, keyed by a signature of
            # (the nation's own last-calculated state + exactly which
            # pending changes exist and when each was last modified) so an
            # edited/added/withdrawn change — or a real recalculation of
            # the nation itself — still invalidates it correctly, but an
            # unchanged repeat view doesn't pay the cost again.
            import hashlib
            _bd_fingerprint = hashlib.md5(
                json.dumps(nation.get("breakdowns", {}), sort_keys=True, default=str).encode()
            ).hexdigest()
            _pending_fingerprint = "|".join(
                f"{c['_id']}:{c.get('last_modified_time')}" for c in pending_changes
            )
            signature = f"{_bd_fingerprint}:{_pending_fingerprint}"

            cached_preview = nation.get("_pending_preview_cache") or {}
            if cached_preview.get("signature") == signature:
                pending_nation = cached_preview.get("pending_nation")
                pending_breakdowns = cached_preview.get("pending_breakdowns")
            else:
                merged = deepcopy(nation)
                # The live nation doc can itself carry a stale
                # _pending_preview_cache from a previous computation — strip
                # it before embedding a NEW cache built from `merged`, or
                # every rebuild nests one level deeper inside its own
                # pending_nation (_pending_preview_cache.pending_nation.
                # _pending_preview_cache.pending_nation...) until it hits
                # MongoDB's 50-level BSON nesting limit and every future
                # write to that nation document fails outright (see the
                # 2026-09-29 "Archonate of Vyssafia" tick-commit failure).
                merged.pop("_pending_preview_cache", None)
                for change in pending_changes:
                    merged = deep_merge(merged, change["after_requested_data"])
                pending_values, pending_breakdowns = calculate_all_fields(
                    merged, schema, "nation", return_breakdowns=True
                )
                pending_nation = {**merged, **pending_values}
                pending_nation.pop("_pending_preview_cache", None)
                if not isinstance(pending_nation.get("jobs"), dict):
                    pending_nation["jobs"] = nation.get("jobs", {})
                mongo.db.nations.update_one(
                    {"_id": nation["_id"]},
                    {"$set": {"_pending_preview_cache": {
                        "signature": signature,
                        "pending_nation": pending_nation,
                        "pending_breakdowns": pending_breakdowns,
                    }}}
                )
    except Exception as e:
        current_app.logger.warning("Failed to compute pending nation state: %s", e)
    timings["pending_preview_ms"] = round((perf_counter() - phase_start) * 1000, 2)

    # Build def lookup for DB-driven districts — batched into a single $in
    # query instead of one find_one per unique def_key (was N separate
    # round trips, one per DISTINCT district type the nation has — e.g. 7
    # round trips, ~350-500ms at real network latency, for a nation with 7
    # distinct district types). Only def_key-bearing districts are ever
    # looked up here, matching the original loop exactly — legacy
    # (type-only) districts were never resolved by this call site either.
    district_defs_map = {}
    _unique_def_keys = list({
        _d.get("def_key") for _d in nation.get("districts", [])
        if isinstance(_d, dict) and _d.get("def_key")
    })
    if _unique_def_keys:
        for _dd in mongo.db.district_defs.find({"key": {"$in": _unique_def_keys}}):
            district_defs_map[_dd["key"]] = _dd

    # Tile-based node lookup, trade routes, and the session counter are 3
    # independent queries to 3 different collections with no data
    # dependency on each other — fetched concurrently instead of
    # sequentially for the same reason as get_linked_objects_parallel above
    # (each pays full round-trip latency; run at once, wall time is
    # ~the slowest one instead of their sum).
    nation_name = nation.get("name", item_ref)

    def _fetch_hex_tiles():
        return list(mongo.db.hex_map_tiles.find(
            {"owner": nation_name, "node.resource_type": {"$exists": True}},
            {"node.resource_type": 1, "city": 1, "district": 1, "wonder": 1, "_id": 0},
        ))

    def _fetch_trade_routes():
        return list(mongo.db.trade_routes.find({
            "$or": [{"nation_a": nation_name}, {"nation_b": nation_name}],
            "status": {"$in": ["pending", "active", "ending"]}
        }))

    def _fetch_global_modifiers():
        return mongo.db.global_modifiers.find_one({"name": "global_modifiers"}, {"session_counter": 1})

    with ThreadPoolExecutor(max_workers=3) as _executor:
        _hex_tiles_future = _executor.submit(_fetch_hex_tiles)
        _trade_routes_future = _executor.submit(_fetch_trade_routes)
        _global_modifiers_future = _executor.submit(_fetch_global_modifiers)
        _hex_tiles = _hex_tiles_future.result()
        trade_routes = _trade_routes_future.result()
        _gm = _global_modifiers_future.result()

    # Build tile-based node lookup from hex map for display
    tile_node_map = {}
    for _tile in _hex_tiles:
        _rt = _tile.get("node", {}).get("resource_type", "")
        if not _rt:
            continue
        for _btype in ("city", "district", "wonder"):
            _ref = _tile.get(_btype)
            if _ref:
                _bid = _ref.get("id") or _ref.get("name") or _ref.get("key") or ""
                if _bid:
                    tile_node_map.setdefault(_btype, {})[_bid] = _rt

    current_session = _gm.get("session_counter", 0) if _gm else 0

    all_players = []
    nation_players = []
    if g.user and g.user.get("is_admin"):
        all_players = list(mongo.db.players.find({}, {"_id": 1, "name": 1}).sort("name", 1))
        player_ids = nation.get("players", [])
        if player_ids:
            try:
                obj_ids = [ObjectId(pid) for pid in player_ids]
                nation_players = list(mongo.db.players.find({"_id": {"$in": obj_ids}}, {"_id": 1, "name": 1}))
            except Exception:
                nation_players = []

    # ── Disease info: active infections (derived from pops) + shared cure quests ──
    import math
    from helpers.disease_helpers import (
        get_nation_infection_counts, get_global_infection_counts, get_global_accepted_count, resolve_diseases,
        active_stage_index, get_stage, get_difficulty_settings, get_infectivity_settings, nation_accepts_disease,
    )
    _infection_counts = get_nation_infection_counts(str(nation["_id"]))
    _shared_qs = [q for q in (nation.get("shared_quests") or []) if isinstance(q, dict)]
    _disease_ids = set(_infection_counts) | {str(q.get("disease", "")) for q in _shared_qs if q.get("disease")}
    _disease_docs = resolve_diseases(_disease_ids)
    _global_counts = get_global_infection_counts() if _disease_ids else {}
    disease_name_map = {did: d.get("name", "") for did, d in _disease_docs.items()}

    nation_disease_rows = []
    for _did, _count in _infection_counts.items():
        _d = _disease_docs.get(_did)
        if not _d:
            continue
        _stage = get_stage(_d, active_stage_index(_d, _count, nation.get("pop_count", 0)))
        _diff = get_difficulty_settings(_d)

        # Domestic/foreign spread chance this tick, mirroring
        # nation_disease_spread_tick's own gating exactly: accepted nations
        # never roll this (they spread only via accepted-spread job
        # assignment instead), and halted/capped/fully-infected nations have
        # a flat 0% chance regardless of infectivity settings.
        _accepted = nation_accepts_disease(nation, _d)
        _domestic_chance = _foreign_chance = None
        if not _accepted:
            _settings = get_infectivity_settings(_d, nation)
            _pop_count = nation.get("pop_count", 0)
            _cap = math.floor(_settings.get("max_infected_pct", 0) * _pop_count)
            _halted = bool(_stage and _stage.get("halts_spread"))
            if _halted or _count >= _cap or _count >= _pop_count:
                _domestic_chance = _foreign_chance = 0.0
            else:
                _spread_chance = min(
                    _settings.get("base_chance", 0) + _settings.get("chance_per_infected", 0) * _count,
                    1.0,
                )
                # 50/50 internal-vs-external targeting (attempt_dual_spread)
                _domestic_chance = _foreign_chance = _spread_chance / 2

        nation_disease_rows.append({
            "name": _d.get("name", ""),
            "rating": _d.get("rating", ""),
            "infected": _count,
            "stage_name": (_stage or {}).get("stage_name", ""),
            "cure_progress": _d.get("cure_progress", 0),
            "required_progress": _diff.get("required_progress", 0),
            "cured": bool(_d.get("cured")),
            "accepted": _accepted,
            "domestic_spread_chance": _domestic_chance,
            "foreign_spread_chance": _foreign_chance,
        })

    shared_quest_rows = []
    for _q in _shared_qs:
        _d = _disease_docs.get(str(_q.get("disease", "")))
        if not _d:
            continue
        _diff = get_difficulty_settings(_d)
        _total_infected = _global_counts.get(str(_q.get("disease")), 0) + get_global_accepted_count(_d)
        shared_quest_rows.append({
            "disease_name": _d.get("name", ""),
            "slot": _q.get("slot", "no_slot"),
            "total_progress_per_tick": _q.get("total_progress_per_tick", 0),
            "cure_progress": _d.get("cure_progress", 0),
            "required_progress": _diff.get("required_progress", 0),
            "min_infected_pops": _diff.get("min_infected_pops", 0),
            "total_infected": _total_infected,
            "gated": _total_infected < _diff.get("min_infected_pops", 0),
            "link": _q.get("link", ""),
            "cured": bool(_d.get("cured")),
        })

    phase_start = perf_counter()
    rendered = render_template(
        "nation_owner.html",
        title=item_ref,
        schema=schema,
        nation=nation,
        linked_objects=linked_objects,
        json_data=json_data,
        cities_config=json_data["cities"],
        user_is_owner=user_is_owner,
        user_can_edit_pops=user_can_edit_pops,
        find_dict_in_list=find_dict_in_list,
        breakdowns=breakdowns,
        pop_pagination=pop_pagination,
        pending_nation=pending_nation,
        pending_breakdowns=pending_breakdowns,
        district_defs_map=district_defs_map,
        visibility_level=visibility_level,
        visibility_bypassed=visibility_bypassed,
        trade_routes=trade_routes,
        current_session=current_session,
        editable=False,
        connectable_nations=[],
        all_players=all_players,
        nation_players=nation_players,
        tile_node_map=tile_node_map,
        nomad_territory_nodes=_nomad_territory_node_types(nation, _hex_tiles),
        nation_disease_rows=nation_disease_rows,
        shared_quest_rows=shared_quest_rows,
        disease_name_map=disease_name_map,
        active_wars=active_wars,
        nation_markets=nation_markets,
    )
    timings["render_template_ms"] = round((perf_counter() - phase_start) * 1000, 2)
    timings["total_request_ms"] = round((perf_counter() - request_start) * 1000, 2)

    current_app.logger.info(
        "Nation page timing: nation=%s timings=%s calc_timings=%s",
        item_ref,
        timings,
        calc_timings
    )

    return rendered


@nation_routes.route("/nations/item/<item_ref>/set_player", methods=["POST"])
@admin_required
def nation_set_player(item_ref):
    schema, db, nation = get_data_on_item("nations", item_ref)
    action = request.form.get("action")
    player_id = request.form.get("player_id", "").strip()

    current_players = list(nation.get("players", []))

    if action == "add":
        if not player_id:
            flash("No player selected.", "warning")
            return redirect(f"/nations/item/{item_ref}")
        if player_id not in current_players:
            try:
                player = mongo.db.players.find_one({"_id": ObjectId(player_id)}, {"name": 1})
            except Exception:
                player = None
            if not player:
                flash("Player not found.", "error")
                return redirect(f"/nations/item/{item_ref}")
            current_players.append(player_id)
            db.update_one({"_id": nation["_id"]}, {"$set": {"players": current_players}})
            flash(f"Assigned {player.get('name', player_id)} to {nation['name']}.", "success")

    elif action == "remove":
        if player_id in current_players:
            current_players.remove(player_id)
            db.update_one({"_id": nation["_id"]}, {"$set": {"players": current_players}})
            flash("Player removed.", "success")

    return redirect(f"/nations/item/{item_ref}")


def _render_nation_edit(item_ref, form=None):
    """Build and return the nation edit page.

    Pass form=None to load from DB (GET path).  Pass a pre-built form populated
    from request.form to preserve submitted values after a validation failure.
    """
    _r0 = perf_counter()

    schema, db, nation = get_data_on_item("nations", item_ref)
    _r1 = perf_counter()

    # Only query for linked_object fields — NationForm.populate_linked_fields
    # only calls populate_select_field for those; array fields (vassals, pops,
    # diplo_relations, etc.) never consume dropdown_options.
    dropdown_options = {}
    _coll_cache: dict = {}
    for field, attributes in schema["properties"].items():
        if attributes.get("bsonType") == "linked_object" and attributes.get("collections"):
            dropdown_options[field] = []
            for related_collection in attributes["collections"]:
                if related_collection not in _coll_cache:
                    _coll_cache[related_collection] = list(
                        mongo.db[related_collection].find(
                            {}, {"name": 1, "_id": 1}
                        ).sort("name", ASCENDING)
                    )
                dropdown_options[field] += _coll_cache[related_collection]
    _r2 = perf_counter()

    linked_objects = get_linked_objects(schema, nation)
    _r3 = perf_counter()

    if "concessions" in nation and nation["concessions"] is not None:
        if not isinstance(nation["concessions"], dict):
            nation["concessions"] = {}
    else:
        nation["concessions"] = {}

    if form is None:
        form = form_generator.get_form("nations", schema, item=nation)
        form.concessions.data = json.dumps(nation.get("concessions", {}))
    _r4 = perf_counter()

    form.populate_linked_fields(schema, dropdown_options, item=nation)
    _r5 = perf_counter()

    def _opts(collection):
        # Reuse _coll_cache when available (already fetched for dropdown_options)
        docs = _coll_cache.get(collection) or list(
            mongo.db[collection].find({}, {"_id": 1, "name": 1}).sort("name", ASCENDING)
        )
        return [{"id": str(d["_id"]), "name": d.get("name", "")} for d in docs]

    bulk_edit_options = {
        "nations": _opts("nations"),
        "races": _opts("races"),
        "cultures": _opts("cultures"),
        "religions": _opts("religions"),
    }
    _r6 = perf_counter()

    # District defs — served from a 5-minute process-level cache (static config data)
    district_defs, district_defs_map, district_categories = _get_district_defs()
    _r7 = perf_counter()

    # Trade routes
    nation_name = nation.get("name", item_ref)
    trade_routes = list(mongo.db.trade_routes.find({
        "$or": [{"nation_a": nation_name}, {"nation_b": nation_name}],
        "status": {"$in": ["pending", "active", "ending"]}
    }))
    _gm = mongo.db.global_modifiers.find_one({"name": "global_modifiers"}, {"session_counter": 1})
    current_session = _gm.get("session_counter", 0) if _gm else 0
    from helpers.trade_route_helpers import get_connectable_parties
    connectable_nations = get_connectable_parties("nation", nation_name, nation.get("trade_speed", 1))
    _r8 = perf_counter()

    visibility_level, visibility_bypassed = get_item_visibility(
        "nations", nation,
        user=g.user,
        view_access_level=g.view_access_level,
        is_non_player_admin=g.is_non_player_admin,
    )
    if g.user and (g.user.get("is_admin") or getattr(g, 'is_rp_mod', False)):
        if request.args.get("bypass_visibility") == "1" or g.user.get("is_admin"):
            visibility_level = 4
            visibility_bypassed = True
    if visibility_bypassed and g.user and request.args.get("bypass_visibility") == "1":
        log_visibility_bypass(
            page_url=request.url,
            nation_name=nation.get("name", ""),
            source="nation_edit",
            user=g.user,
        )
    _r9 = perf_counter()

    disease_options = [
        {"id": str(d["_id"]), "name": d.get("name", "")}
        for d in mongo.db.diseases.find({}, {"name": 1}).sort("name", ASCENDING)
    ]
    disease_name_map = {d["id"]: d["name"] for d in disease_options}

    active_wars = _fetch_active_wars_for_nation(str(nation.get("_id", "")))
    nation_markets = _fetch_markets_for_nation(str(nation.get("_id", "")))

    all_players = []
    nation_players = []
    if g.user and g.user.get("is_admin"):
        all_players = list(mongo.db.players.find({}, {"_id": 1, "name": 1}).sort("name", 1))
        player_ids = nation.get("players", [])
        if player_ids:
            try:
                obj_ids = [ObjectId(pid) for pid in player_ids]
                nation_players = list(mongo.db.players.find({"_id": {"$in": obj_ids}}, {"_id": 1, "name": 1}))
            except Exception:
                nation_players = []

    rendered = render_template(
        "nation_owner.html",
        form=form,
        form_json=wtform_to_json(form),
        title="Edit " + item_ref,
        schema=schema,
        nation=nation,
        dropdown_options=dropdown_options,
        linked_objects=linked_objects,
        json_data=json_data,
        find_dict_in_list=find_dict_in_list,
        bulk_edit_options=bulk_edit_options,
        district_defs=district_defs,
        district_defs_map=district_defs_map,
        district_categories=district_categories,
        trade_routes=trade_routes,
        current_session=current_session,
        editable=True,
        connectable_nations=connectable_nations,
        visibility_level=visibility_level,
        visibility_bypassed=visibility_bypassed,
        disease_options=disease_options,
        disease_name_map=disease_name_map,
        all_players=all_players,
        nation_players=nation_players,
        active_wars=active_wars,
        nation_markets=nation_markets,
        nomad_territory_nodes=_nomad_territory_node_types(nation),
        bastion_unit_choices=_bastion_unit_choices(),
    )
    _r10 = perf_counter()

    def _ms(a, b): return f"{(b-a)*1000:.0f}ms"
    current_app.logger.warning(
        "[EDIT_PAGE] %s | get_nation=%s dropdown_options=%s linked_objects=%s "
        "get_form=%s populate_linked=%s bulk_edit_opts=%s district_defs=%s "
        "trade_routes=%s visibility=%s render_template=%s | TOTAL=%s",
        item_ref,
        _ms(_r0, _r1), _ms(_r1, _r2), _ms(_r2, _r3),
        _ms(_r3, _r4), _ms(_r4, _r5), _ms(_r5, _r6), _ms(_r6, _r7),
        _ms(_r7, _r8), _ms(_r8, _r9), _ms(_r9, _r10),
        _ms(_r0, _r10),
    )

    return rendered


@nation_routes.route("/nations/edit/<item_ref>", methods=["GET"])
def edit_nation(item_ref):
    """Display nation edit form"""
    return _render_nation_edit(item_ref)

# Temperament values the site no longer offers but that nations saved before
# they were retired may still hold: "Player" was removed from the enum when
# has_player replaced it, yet player nations still store it, and the edit
# page sends the stored value back (as a hidden input, since temperament is
# hidden for them), so every save of a player nation failed validation.
RETIRED_TEMPERAMENTS = {"Player"}


def _drop_unedited_form_filler(form_data, nation):
    """Remove values the player never had a box for, so they aren't recorded
    as changes (see tests/test_nation_edit_phantom_changes.py).

    The page only has boxes for jobs and units the nation can use now. The
    form fills in the rest itself: {} when there are no boxes at all (read as
    clearing every stored count), or 0 for boxes left on the shared form class
    by other nations. Every tech has a box, so one the nation has no record of
    comes back as a new, untouched entry."""
    for field in ("jobs", "land_units", "naval_units", "support_units"):
        if isinstance(form_data.get(field), dict):
            form_data[field] = {k: v for k, v in form_data[field].items() if f"{field}-{k}" in request.form}
            if not form_data[field]:
                del form_data[field]

    if isinstance(form_data.get("technologies"), dict):
        stored = nation.get("technologies") or {}
        form_data["technologies"] = {
            key: tech for key, tech in form_data["technologies"].items()
            if key in stored or tech.get("investing") or tech.get("researched") or tech.get("cost_manually_set")
        }
        if not form_data["technologies"]:
            del form_data["technologies"]


def _drop_retired_temperament(form_data, schema):
    """Leave a retired temperament out of the submitted data, so saving
    keeps the nation's stored value instead of failing validation. Only
    the change's differences are stored, so a missing field is unchanged."""
    allowed = schema.get("properties", {}).get("temperament", {}).get("enum", [])
    value = form_data.get("temperament")
    if value in RETIRED_TEMPERAMENTS and value not in allowed:
        del form_data["temperament"]


@nation_routes.route("/nations/edit/<item_ref>/request", methods=["POST"])
def nation_edit_request(item_ref):
    """Handle nation edit request"""
    schema, db, nation = get_data_on_item("nations", item_ref)

    visibility_level, _ = get_item_visibility(
        "nations", nation,
        user=g.user,
        view_access_level=g.view_access_level,
        is_non_player_admin=g.is_non_player_admin,
    )
    if g.user and g.user.get("is_admin"):
        visibility_level = 4

    # item=nation is required here, not just cosmetic: FormGenerator.get_form
    # only pulls job_details/land_unit_details/naval_unit_details/support_
    # unit_details from `item`, and those drive how many actual sub-fields
    # NationForm.create_form_class builds for jobs/land_units/naval_units/
    # support_units. Without it, those sub-forms get built with ZERO fields
    # (job_details defaults to {}), so the real values the player's browser
    # submitted (rendered correctly by _render_nation_edit's GET path, which
    # DOES pass item=nation) have nothing to bind to — form.data comes back
    # with jobs/land_units/naval_units/support_units as a genuinely empty
    # {}, which then isn't caught by the None/"" strip-unsubmitted-fields
    # guard below and overwrites the nation's real jobs/units on approval
    # (see the 2026-10-11 report: a player's jobs and military units wiped
    # by a change that never touched either field).
    form = form_generator.get_form("nations", schema, item=nation, formdata=request.form)

    # Validate CSRF token only; skip WTForms field-level validation entirely.
    # Hidden SelectFields (outside the player's visibility tier) always submit ""
    # which fails choice validation — but those fields are stripped before submission
    # anyway. jsonschema below validates the visible field values instead.
    from flask_wtf.csrf import validate_csrf as _validate_csrf, ValidationError as _CSRFError
    try:
        _validate_csrf(request.form.get('csrf_token', ''))
    except _CSRFError:
        flash("Security token expired. Please refresh and try again.")
        return _render_nation_edit(item_ref, form=form)

    form_data = form.data.copy()
    form_data.pop('csrf_token', None)
    form_data.pop('submit', None)
    form_data.pop('territory_types', None)  # read-only; managed by hex map sync
    form_data = strip_form_data_to_tier(form_data, visibility_level)
    # Drop top-level fields that were not actually submitted (WTForms fills absent
    # fields with "" or None by default). Prevents admin-only or government-type-
    # specific fields that aren't rendered for this player from overwriting their
    # existing DB values with empty strings.
    _submitted = set(request.form.keys()) - {'csrf_token', 'submit', 'territory_types'}
    for _k in list(form_data.keys()):
        if _k not in _submitted and form_data[_k] in (None, ""):
            del form_data[_k]
    if "name" in form_data:
        form_data["name"] = form_data.get("name", "").strip()

    # Process concessions field
    if 'concessions' in form_data:
        try:
            if isinstance(form_data['concessions'], str):
                form_data['concessions'] = json.loads(form_data['concessions'])
        except (json.JSONDecodeError, TypeError):
            form_data['concessions'] = {}

    # Reset Concessions button: pay the cleared demands into the stockpile
    _apply_paid_concessions(form_data, nation)

    # Deserialize upgrades JSON strings back to lists for each district,
    # including imperial_district (same DistrictDict shape, submitted the
    # same way, but not wrapped in a list).
    for dist in form_data.get('districts', []):
        _deserialize_district_upgrades(dist)
    if isinstance(form_data.get('imperial_district'), dict):
        _deserialize_district_upgrades(form_data['imperial_district'])

    _restore_live_district_upgrades(form_data, nation)
    _clean_bastion_units(form_data, nation)
    _drop_retired_temperament(form_data, schema)
    _drop_unedited_form_filler(form_data, nation)

    # Validate only the stripped fields (partial update — skip required-field check).
    valid, error = validate_form_with_jsonschema(form, schema, data=form_data, partial=True)
    if not valid:
        flash(f"Validation Error: {error}")
        return _render_nation_edit(item_ref, form=form)

    valid, error = _validate_tech_costs(form_data)
    if not valid:
        flash(f"Validation Error: {error}")
        return _render_nation_edit(item_ref, form=form)

    if form_data["name"] != item_ref and db.find_one({"name": form_data["name"]}):
        flash("Name must be unique!")
        return _render_nation_edit(item_ref, form=form)

    change_id = request_change(
        data_type="nations",
        item_id=nation["_id"],
        change_type="Update",
        before_data=nation,
        after_data=form_data,
        reason=form_data.pop("reason", "No Reason Given")
    )

    flash(f"Change request #{change_id} created and awaits admin approval.")
    return redirect("/nations/item/" + item_ref)

@nation_routes.route("/nations/edit/<item_ref>/save", methods=["POST"])
@admin_required
def nation_edit_approve(item_ref):
    """Handle nation edit approval"""
    schema, db, nation = get_data_on_item("nations", item_ref)

    visibility_level, _ = get_item_visibility(
        "nations", nation,
        user=g.user,
        view_access_level=g.view_access_level,
        is_non_player_admin=g.is_non_player_admin,
    )
    if g.user and g.user.get("is_admin"):
        visibility_level = 4
    is_partial = visibility_level < 4

    # item=nation required — same job/unit-wipe bug as nation_edit_request
    # above (missing item means job_details/land_unit_details/etc. default
    # to {}, so jobs/land_units/naval_units/support_units get built with no
    # sub-fields and come back as an empty {} that overwrites the real data).
    form = form_generator.get_form("nations", schema, item=nation, formdata=request.form)

    # Validate CSRF only; skip WTForms field-level choice validation.
    # When visibility is filtered some SelectFields are hidden and submit "" which
    # isn't a valid choice.  jsonschema below validates the submitted values instead.
    from flask_wtf.csrf import validate_csrf as _validate_csrf, ValidationError as _CSRFError
    try:
        _validate_csrf(request.form.get('csrf_token', ''))
    except _CSRFError:
        flash("Security token expired. Please refresh and try again.")
        return _render_nation_edit(item_ref, form=form)

    form_data = form.data.copy()
    form_data.pop('csrf_token', None)
    form_data.pop('submit', None)
    form_data.pop('territory_types', None)  # read-only; managed by hex map sync
    if is_partial:
        form_data = strip_form_data_to_tier(form_data, visibility_level)
        _submitted = set(request.form.keys()) - {'csrf_token', 'submit', 'territory_types'}
        for _k in list(form_data.keys()):
            if _k not in _submitted and form_data[_k] in (None, ""):
                del form_data[_k]
    if "name" in form_data:
        form_data["name"] = form_data.get("name", "").strip()

    # Process concessions field
    if 'concessions' in form_data:
        try:
            if isinstance(form_data['concessions'], str):
                form_data['concessions'] = json.loads(form_data['concessions'])
        except (json.JSONDecodeError, TypeError):
            form_data['concessions'] = {}

    # Reset Concessions button: pay the cleared demands into the stockpile
    _apply_paid_concessions(form_data, nation)

    # Deserialize upgrades JSON strings back to lists for each district,
    # including imperial_district (same DistrictDict shape, submitted the
    # same way, but not wrapped in a list).
    for dist in form_data.get('districts', []):
        _deserialize_district_upgrades(dist)
    if isinstance(form_data.get('imperial_district'), dict):
        _deserialize_district_upgrades(form_data['imperial_district'])

    _restore_live_district_upgrades(form_data, nation)
    _clean_bastion_units(form_data, nation)
    _drop_retired_temperament(form_data, schema)
    _drop_unedited_form_filler(form_data, nation)

    valid, error = validate_form_with_jsonschema(form, schema, data=form_data, partial=is_partial)
    if not valid:
        flash(f"Validation Error: {error}")
        return _render_nation_edit(item_ref, form=form)

    valid, error = _validate_tech_costs(form_data)
    if not valid:
        flash(f"Validation Error: {error}")
        return _render_nation_edit(item_ref, form=form)

    if form_data["name"] != item_ref and db.find_one({"name": form_data["name"]}):
        flash("Name must be unique!")
        return _render_nation_edit(item_ref, form=form)

    change_id = request_change(
        data_type="nations",
        item_id=nation["_id"],
        change_type="Update",
        before_data=nation,
        after_data=form_data,
        reason=form_data.pop("reason", "No Reason Given")
    )
    approved = approve_change(change_id)

    if approved:
        flash(f"Change request #{change_id} created and approved.")
        return redirect("/nations/item/" + form_data["name"])
    flash("Change could not be auto-approved — it may conflict with another pending change. Review it under Pending Changes.")
    return _render_nation_edit(item_ref, form=form)

@nation_routes.route("/nations/edit_jobs/<item_ref>", methods=["GET"])
@owner_required("nations")
def edit_nation_jobs(item_ref):
    """Display nation job edit form"""
    schema, db, nation = get_data_on_item("nations", item_ref)
        
    form = form_generator.get_form("jobs", schema, item=nation)

    return render_template(
        "nation_jobs_edit.html",
        form=form,
        title="Edit Jobs for " + item_ref,
        schema=schema,
        nation=nation
    )

@nation_routes.route("/nations/edit_jobs/<item_ref>/save", methods=["POST"])
@owner_required("nations")
def nation_edit_jobs_approve(item_ref):
    """Handle nation jobs edit approval"""
    schema, db, nation = get_data_on_item("nations", item_ref)

    # item=nation required — same bug as nation_edit_request/nation_edit_
    # approve: without it, job_details defaults to {}, JobAssignmentDict
    # gets built with zero fields, and form.data["jobs"] comes back
    # completely empty regardless of what was submitted. This route has no
    # protective guard at all against an empty result, so it's the most
    # directly broken of the three.
    form = form_generator.get_form("jobs", schema, item=nation, formdata=request.form)

    if not form.validate():
        flash(f"Form validation failed: {form.errors}")
        return render_template(
            "nation_jobs_edit.html",
            form=form,
            title="Edit Jobs for " + item_ref,
            schema=schema,
            nation=nation
        )
    
    form_data = form.data.copy()
    form_data.pop('csrf_token', None)
    form_data.pop('submit', None)
    _drop_unedited_form_filler(form_data, nation)

    change_id = request_change(
        data_type="nations",
        item_id=nation["_id"],
        change_type="Update",
        before_data=nation,
        after_data=form_data,
        reason="Job Assignment"
    )

    # This route auto-approves its own request (job assignment is normally
    # instant, not admin-reviewed) — but a running tick locks out approval
    # the same as it does for admins clicking "Approve", so the request is
    # still saved as Pending here rather than applied immediately.
    if is_tick_locked():
        flash(f"Change request #{change_id} created — a tick is currently running, so it will need to be approved once it finishes.")
    else:
        print(system_approve_change(change_id))
        flash(f"Change request #{change_id} created and approved.")
    return redirect("/nations/item/" + item_ref)


# ---------------------------------------------------------------------------
# Nation cosmetics (accent color, banner, flag)
# ---------------------------------------------------------------------------

_NATION_IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}
_ACCENT_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')


def _is_nation_owner_or_admin(nation_id_str):
    if not g.user:
        return False
    user = mongo.db.players.find_one({"id": g.user.get("id")})
    if not user:
        return False
    if user.get("is_admin"):
        return True
    characters = list(mongo.db.characters.find({"player": str(user["_id"])}, {"ruling_nation_org": 1}))
    return any(str(c.get("ruling_nation_org", "")) == nation_id_str for c in characters)


@nation_routes.route("/nations/cosmetics/<item_ref>", methods=["GET"])
def nation_cosmetics(item_ref):
    schema, db, nation = get_data_on_item("nations", item_ref)
    if not _is_nation_owner_or_admin(str(nation["_id"])):
        flash("You don't have permission to customize this nation.")
        return redirect(f"/nations/item/{item_ref}")
    return render_template("nation_cosmetics.html", nation=nation)


@nation_routes.route("/nations/cosmetics/<item_ref>/save", methods=["POST"])
def nation_cosmetics_save(item_ref):
    schema, db, nation = get_data_on_item("nations", item_ref)
    if not _is_nation_owner_or_admin(str(nation["_id"])):
        flash("You don't have permission to customize this nation.")
        return redirect(f"/nations/item/{item_ref}")

    updates = {
        "banner_url": request.form.get("banner_url", "").strip(),
        "flag_url":   request.form.get("flag_url",   "").strip(),
    }
    accent = request.form.get("accent_color", "").strip()
    accent_changed = False
    if _ACCENT_COLOR_RE.match(accent):
        updates["accent_color"] = accent
        accent_changed = True

    mongo.db.nations.update_one({"_id": nation["_id"]}, {"$set": updates})
    if accent_changed:
        from helpers.hex_map_helpers import bump_tile_version
        bump_tile_version()
    flash("Customization saved.")
    return redirect(f"/nations/item/{nation.get('name', item_ref)}")


def _upload_nation_image(nation, image_type):
    if 'image' not in request.files:
        return jsonify({"success": False, "error": "No file provided"}), 400
    file = request.files['image']
    if not file.filename:
        return jsonify({"success": False, "error": "No file selected"}), 400

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in _NATION_IMAGE_EXTENSIONS:
        return jsonify({"success": False, "error": f"File type '{ext}' not allowed"}), 400

    safe_name = "".join(
        c if c.isalnum() or c in "-_" else "_"
        for c in nation.get("name", "unknown").replace(" ", "_")
    ).lower()
    s3_key = f"nation_images/{safe_name}_{image_type}{ext}"

    file_bytes = file.read()
    success, result = upload_bytes_to_s3(file_bytes, s3_key, file.content_type or "image/jpeg")
    if success:
        return jsonify({"success": True, "url": result})
    return jsonify({"success": False, "error": result}), 500


@nation_routes.route("/nations/item/<path:nation_name>/district/<instance_id>/upgrade/<upgrade_key>", methods=["POST"])
def purchase_district_upgrade(nation_name, instance_id, upgrade_key):
    nation = mongo.db.nations.find_one({"name": nation_name})
    if not nation:
        return jsonify({"error": "Nation not found"}), 404

    if not _is_nation_owner_or_admin(str(nation["_id"])):
        return jsonify({"error": "Unauthorized"}), 403

    # Find the district instance
    district = next(
        (d for d in nation.get("districts", []) if isinstance(d, dict) and d.get("_id") == instance_id),
        None
    )
    if not district:
        return jsonify({"error": "District instance not found"}), 404

    if not district.get("def_key"):
        return jsonify({"error": "Upgrades are only available for DB-defined districts"}), 400

    district_def = _resolve_def(district)
    if not district_def:
        return jsonify({"error": "District definition not found"}), 404

    upgrade_def = next((u for u in district_def.get("upgrades", []) if u.get("key") == upgrade_key), None)
    if not upgrade_def:
        return jsonify({"error": "Upgrade not found"}), 404

    if upgrade_key in (district.get("upgrades") or []):
        return jsonify({"error": "Upgrade already purchased"}), 400

    if not check_upgrade_requirements(nation, upgrade_def):
        return jsonify({"error": "Requirements not met"}), 400

    # Deduct cost (same as district build cost)
    cost = district_def.get("cost", {})
    if cost:
        storage = nation.get("storage", {})
        for resource, amount in cost.items():
            if (storage.get(resource) or 0) < amount:
                return jsonify({"error": f"Insufficient {resource}"}), 400
        cost_deductions = {"$inc": {f"storage.{r}": -a for r, a in cost.items()}}
        mongo.db.nations.update_one({"_id": nation["_id"]}, cost_deductions)

    # Add upgrade key to the district instance
    mongo.db.nations.update_one(
        {"_id": nation["_id"], "districts._id": instance_id},
        {"$push": {"districts.$.upgrades": upgrade_key}}
    )

    return jsonify({"ok": True, "upgrade_key": upgrade_key})


@nation_routes.route("/nations/item/<path:nation_name>/wonders/<wonder_id>/toggle_active", methods=["POST"])
def toggle_wonder_active(nation_name, wonder_id):
    """Lets a wonder's owning nation turn its effects on/off without giving
    up ownership of it -- the same idea as a character unequipping an
    artifact (see _modifier_source_active in field_calculations.py, which
    both share). This IS a player-facing action: unlike toggle_tech_researched
    below, it's free and fully reversible, so it applies instantly like
    purchase_district_upgrade above instead of going through the
    request_change/approve_change audit flow."""
    nation = mongo.db.nations.find_one({"name": nation_name})
    if not nation:
        return jsonify({"error": "Nation not found"}), 404

    if not _is_nation_owner_or_admin(str(nation["_id"])):
        return jsonify({"error": "Unauthorized"}), 403

    try:
        wonder_obj_id = ObjectId(wonder_id)
    except Exception:
        return jsonify({"error": "Invalid wonder id"}), 400

    wonder = mongo.db.wonders.find_one({"_id": wonder_obj_id})
    if not wonder or str(wonder.get("owner_nation", "")) != str(nation["_id"]):
        return jsonify({"error": "Wonder not found"}), 404

    new_active = not wonder.get("active", True)
    mongo.db.wonders.update_one({"_id": wonder_obj_id}, {"$set": {"active": new_active}})
    wonder["active"] = new_active

    # Wonder modifiers are read live from the wonders collection at
    # calculation time (collect_external_requirements), never copied onto
    # the nation document -- so without this cascade, the nation's own
    # CACHED fields (and its ruling characters') would keep showing the old
    # totals until something else happened to trigger a recalculation (next
    # tick, an unrelated edit). Same cascade every change-approval flow uses.
    from helpers.change_helpers import _dispatch_propagate_updates
    _dispatch_propagate_updates(
        "wonders", wonder_obj_id, wonder,
        reason=f"Wonder '{wonder.get('name', '')}' active toggle",
    )

    return jsonify({"ok": True, "active": new_active})


def _is_non_player_admin_or_admin():
    """True for full admins and for the non-player-admin role specifically —
    deliberately narrower than g.view_access_level >= 7, which is also true
    for non-player RP mods (see calculate_user_permissions in
    routes/base_routes.py); this toggle is meant for non-player admins only."""
    return bool(g.user) and bool(g.user.get("is_admin") or getattr(g, "is_non_player_admin", False))


@nation_routes.route("/nations/item/<path:nation_name>/tech/<tech_key>/toggle_researched", methods=["POST"])
def toggle_tech_researched(nation_name, tech_key):
    """Directly flips a tech's researched flag for a nation, bypassing the
    normal investment mechanic and change-request system entirely — this is
    a narrow, instant admin override, not a player-facing action, so unlike
    the rest of nation editing it is never subject to approval."""
    if not _is_non_player_admin_or_admin():
        flash("You don't have permission to do that.", "error")
        return redirect(request.referrer or "/")

    tech_def = json_data.get("tech", {}).get(tech_key)
    if not tech_def:
        flash("Unknown tech.", "error")
        return redirect(request.referrer or "/")

    nation = mongo.db.nations.find_one({"name": nation_name})
    if not nation:
        flash("Nation not found.", "error")
        return redirect(request.referrer or "/")

    from helpers.change_helpers import _calculate_and_attach_fields

    technologies = dict(nation.get("technologies") or {})
    entry = dict(technologies.get(tech_key) or {})
    entry["researched"] = not entry.get("researched", False)
    entry.setdefault("invested", 0)
    entry.setdefault("investing", 0)
    entry.setdefault("cost", tech_def.get("cost", 0))
    technologies[tech_key] = entry

    updated_nation = dict(nation)
    updated_nation["technologies"] = technologies
    updated_nation = _calculate_and_attach_fields("nations", updated_nation)
    mongo.db.nations.update_one(
        {"_id": nation["_id"]},
        {"$set": {k: v for k, v in updated_nation.items() if k != "_id"}}
    )

    status_label = "researched" if entry["researched"] else "not researched"
    flash(f"{tech_def.get('display_name', tech_key)} marked as {status_label} for {nation['name']}.", "success")
    return redirect(request.referrer or f"/nations/item/{nation_name}")


@nation_routes.route("/nations/upload_banner/<item_ref>", methods=["POST"])
def nation_upload_banner(item_ref):
    schema, db, nation = get_data_on_item("nations", item_ref)
    if not _is_nation_owner_or_admin(str(nation["_id"])):
        return jsonify({"success": False, "error": "Not authorized"}), 403
    return _upload_nation_image(nation, "banner")


@nation_routes.route("/nations/upload_flag/<item_ref>", methods=["POST"])
def nation_upload_flag(item_ref):
    schema, db, nation = get_data_on_item("nations", item_ref)
    if not _is_nation_owner_or_admin(str(nation["_id"])):
        return jsonify({"success": False, "error": "Not authorized"}), 403
    return _upload_nation_image(nation, "flag")


@nation_routes.route("/market_prices")
def market_prices():
    """Show the current dynamic resource prices for every market."""
    from helpers.ai_decision_helpers import _base_prices
    markets_raw = list(mongo.db.markets.find({}, {"name": 1, "resource_prices": 1}).sort("name", ASCENDING))
    base = _base_prices()
    all_resources = sorted(base.keys())
    return render_template(
        "market_prices.html",
        markets=markets_raw,
        base_prices=base,
        all_resources=all_resources,
    )


@nation_routes.route("/visibility/toggle_bypass", methods=["POST"])
def toggle_visibility_bypass():
    if not (g.user and (g.user.get("is_admin") or getattr(g, 'is_rp_mod', False))):
        abort(403)
    page_url = request.form.get("page_url", "/")
    nation_name = request.form.get("nation_name", "")
    log_visibility_bypass(
        page_url=page_url,
        nation_name=nation_name,
        source="nation_view",
        user=g.user,
    )
    base_path = page_url.split("?")[0]
    return redirect(base_path + "?bypass_visibility=1")
