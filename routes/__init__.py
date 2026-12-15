from flask import g
from app_core import app, mongo, discord, json_data
from helpers.data_helpers import get_user_entities

from .base_routes import base_routes
from .data_item_routes import data_item_routes
from .change_routes import change_routes
from .nation_routes import nation_routes
from .character_routes import character_routes
from .auth_routes import auth_routes
from .admin_tool_routes import admin_tool_routes
from .misc_routes import misc_routes
from .tick_routes import tick_routes
from .war_routes import war_routes
from .pops_routes import pops_routes
from .hex_map_routes import hex_map_routes
from .district_def_routes import district_def_routes
from .trade_route_routes import trade_route_routes
from .disease_routes import disease_routes
from .api_routes import api_routes
from .theme_routes import theme_routes

def register_routes(app, mongo, discord):
    app.register_blueprint(base_routes)
    # war_routes must be registered before data_item_routes so /wars/item/<ref>
    # uses the custom war view instead of the generic dataItem template.
    app.register_blueprint(war_routes)
    app.register_blueprint(data_item_routes)
    app.register_blueprint(change_routes)
    app.register_blueprint(nation_routes)
    app.register_blueprint(character_routes)
    app.register_blueprint(auth_routes)
    app.register_blueprint(admin_tool_routes)
    app.register_blueprint(misc_routes)
    app.register_blueprint(tick_routes)
    app.register_blueprint(pops_routes)
    app.register_blueprint(hex_map_routes)
    app.register_blueprint(district_def_routes)
    app.register_blueprint(trade_route_routes)
    app.register_blueprint(disease_routes)
    app.register_blueprint(api_routes)
    app.register_blueprint(theme_routes)

@app.context_processor
def inject_navbar_data():
    return {
        'user_entities': get_user_entities()
    }

@app.context_processor
def inject_pending_changes_count():
    """Count of the current user's own Pending changes, for the "My Changes"
    nav badge — same query as the /my_changes route itself."""
    count = 0
    if getattr(g, 'user', None):
        player = mongo.db.players.find_one({"id": g.user.get("id")})
        if player:
            count = mongo.db.changes.count_documents({"requester": player["_id"], "status": "Pending"})
    return {'pending_changes_count': count}

@app.context_processor
def inject_active_custom_theme():
    """The logged-in user's saved Patreon-supporter custom theme colors, if
    they have one enabled — layout.html emits these as a <style> override
    when present. None for logged-out users or anyone who hasn't enabled one.
    Also exposes whether the current user is allowed to reach /settings/theme
    at all, so the nav link only shows up for them."""
    active_custom_theme = None
    can_customize_theme = False
    if getattr(g, 'user', None):
        player = mongo.db.players.find_one({"id": g.user.get("id")})
        if player:
            can_customize_theme = bool(player.get("is_patreon_supporter") or player.get("is_admin"))
            if player.get("custom_theme_enabled") and player.get("custom_theme"):
                active_custom_theme = player["custom_theme"]
    return {'active_custom_theme': active_custom_theme, 'can_customize_theme': can_customize_theme}

@app.context_processor
def inject_permission_data():
    """Make permission data available to all templates"""
    return {
        'view_access_level': getattr(g, 'view_access_level', 0),
        'edit_access_level': getattr(g, 'edit_access_level', 0),
        'is_non_player_admin': getattr(g, 'is_non_player_admin', False),
    }

@app.context_processor
def inject_modifier_data():
    modifier_types = json_data.get("modifier_types", {})
    sorted_modifier_types = sorted(modifier_types.items(), key=lambda x: x[1].get("name", x[0]))

    all_resources = [{"key": "resource", "name": "All Resources"}]
    for r in json_data.get("general_resources", []):
        all_resources.append({"key": r["key"], "name": r["name"]})
    for r in json_data.get("unique_resources", []):
        all_resources.append({"key": r["key"], "name": r["name"]})
    all_resources.append({"key": "money", "name": "Money"})
    all_resources[1:] = sorted(all_resources[1:], key=lambda x: x["name"])

    # Every upkeep resource key sum_unit_totals actually recognizes: general +
    # unique resources (as requested), plus "money" and "prestige" — both are
    # separately special-cased there too, and several real units already use
    # prestige upkeep, so leaving them out of the dropdown would make those
    # entries impossible to represent (and clobber them on next save). Used
    # for the unit upkeep resource dropdown so a typo'd or differently-cased
    # resource name (e.g. "Food" instead of "food") can't silently fail to be
    # deducted from a nation's stockpile again.
    unit_upkeep_resource_options = sorted(
        [{"key": r["key"], "name": r["name"]} for r in json_data.get("general_resources", [])]
        + [{"key": r["key"], "name": r["name"]} for r in json_data.get("unique_resources", [])],
        key=lambda x: x["name"],
    ) + [
        {"key": "money", "name": "Money"},
        {"key": "prestige", "name": "Prestige"},
    ]

    all_trade_resources = []
    for r in json_data.get("general_resources", []):
        if r["key"] != "research":
            all_trade_resources.append({"key": r["key"], "name": r["name"]})
    for r in json_data.get("unique_resources", []):
        all_trade_resources.append({"key": r["key"], "name": r["name"]})
    for r in json_data.get("luxury_resources", []):
        all_trade_resources.append({"key": r["key"], "name": r["name"]})
    all_trade_resources.append({"key": "money", "name": "Money"})
    all_trade_resources = sorted(all_trade_resources, key=lambda x: x["name"])

    all_attributes = [
        {"key": "attribute", "name": "All Attributes"},
        {"key": "rulership", "name": "Rulership"},
        {"key": "cunning", "name": "Cunning"},
        {"key": "charisma", "name": "Charisma"},
        {"key": "prowess", "name": "Prowess"},
        {"key": "magic", "name": "Magic"},
        {"key": "strategy", "name": "Strategy"},
    ]

    # Every city on the map, for the merchant "Current City" dropdown
    # (scoped client-side to the merchant's own home nation) and the
    # "Additional Trade City" modifier's city picker (deliberately NOT
    # scoped — a merchant can be based in a city belonging to any nation).
    # `nation` is the owning nation's _id (string) so it can be matched
    # client-side against a "Current Location" dropdown's selected value,
    # which is also that nation's _id.
    _nation_ids_by_name = {
        n["name"]: str(n["_id"]) for n in mongo.db.nations.find({}, {"name": 1})
    }
    all_cities = []
    for t in mongo.db.hex_map_tiles.find(
        {"city": {"$exists": True, "$ne": None}},
        {"q": 1, "r": 1, "city": 1, "owner": 1},
    ):
        city = t.get("city") or {}
        city_id = city.get("id")
        if not city_id:
            continue
        owner_name = t.get("owner", "")
        label = city.get("name") or f"Unnamed City ({t.get('q')},{t.get('r')})"
        if owner_name:
            label += f" — {owner_name}"
        all_cities.append({
            "key": city_id,
            "name": label,
            "nation": _nation_ids_by_name.get(owner_name, ""),
        })
    all_cities.sort(key=lambda c: c["name"])

    jobs = json_data.get("jobs", {})
    all_jobs = sorted(
        [{"key": k, "name": v.get("display_name", k)} for k, v in jobs.items()],
        key=lambda x: x["name"]
    )

    # Non-resource production/upkeep fields a job can carry (see jobs.json) —
    # used by the "Job Special Production" modifier type so a job's
    # stability_gain_chance/stability_loss_chance/etc. can be buffed or
    # debuffed by an ordinary nation/trait/tech modifier the same way
    # job_resource_production already does for actual resources. The
    # underlying {job}_{field}_production modifier key is applied generically
    # in field_calculations.py regardless of which field name is chosen here,
    # so adding a new special field later only means adding it to this list.
    all_job_special_fields = [
        {"key": "stability_gain_chance", "name": "Stability Gain Chance"},
        {"key": "stability_loss_chance", "name": "Stability Loss Chance"},
        {"key": "blacklash_chance", "name": "Blacklash Chance"},
        {"key": "administration", "name": "Administration"},
        {"key": "progress", "name": "Progress"},
        {"key": "rerolls", "name": "Rerolls"},
        {"key": "ruler_artifact_slots", "name": "Ruler Artifact Slots"},
        {"key": "nation_magic_spell_rolls", "name": "Nation Magic Spell Rolls"},
    ]

    scope_definitions = json_data.get("scope_definitions", {})
    scopes_by_source_type = {}
    for scope_key, scope_data in scope_definitions.items():
        src_type = scope_data.get("source_type", "")
        scopes_by_source_type.setdefault(src_type, []).append({
            "key": scope_key,
            "name": scope_data.get("name", scope_key),
            "description": scope_data.get("description", ""),
            "target_type": scope_data.get("target_type", ""),
        })

    scaling_types = json_data.get("scaling_types", {})
    # "flat" always first, remaining sorted alphabetically by display name
    sorted_scaling_types = sorted(
        scaling_types.items(),
        key=lambda x: (0 if x[0] == "flat" else 1, x[1].get("name", x[0]))
    )
    sorted_scaling_type_keys = [k for k, _ in sorted_scaling_types]

    terrains_data = json_data.get("terrains", {})
    all_terrains = sorted(
        [{"key": k, "name": v.get("display_name", k)} for k, v in terrains_data.items()],
        key=lambda x: x["name"]
    )

    _db_cats = list(mongo.db.district_categories.find({}, {"_id": 0, "key": 1, "display_name": 1}).sort("sort_order", 1))
    all_district_categories = [{"key": c["key"], "name": c.get("display_name") or c["key"]} for c in _db_cats]

    _db_defs = list(mongo.db.district_defs.find({}, {"_id": 0, "key": 1, "display_name": 1}).sort("display_name", 1))
    all_district_defs = [{"key": d["key"], "display_name": d.get("display_name") or d["key"]} for d in _db_defs]

    _db_mrp_defs = list(mongo.db.mrp_defs.find({}, {"_id": 0, "key": 1, "name": 1}).sort("name", 1))
    all_mrp_defs = [{"key": m["key"], "name": m.get("name") or m["key"]} for m in _db_mrp_defs]

    # Unit categories for unit buff modifiers: each builds
    # "{key}_unit_{stat}", so each key must be a prefix
    # _get_unit_stat_prefixes (calculations/field_calculations.py) gives
    # units, or the buff reaches no unit. The editors also only keep a saved
    # category that's in this list. Infantry/Archer/Siege/Ruler matched no
    # unit and were dropped; Melee/Ranged (used by districts) were missing.
    all_unit_categories = [
        {"key": "all", "name": "All Units"},
        {"key": "land", "name": "Land (All)"},
        {"key": "naval", "name": "Naval"},
        {"key": "support", "name": "Support"},
        {"key": "melee", "name": "Melee"},
        {"key": "ranged", "name": "Ranged"},
        {"key": "cavalry", "name": "Cavalry"},
    ]

    all_unit_stats = [
        {"key": "speed", "name": "Speed"},
        {"key": "morale", "name": "Morale"},
        {"key": "damage", "name": "Damage"},
        {"key": "hp", "name": "HP"},
        {"key": "defense", "name": "Defense"},
        {"key": "attack", "name": "Attack"},
        {"key": "armor", "name": "Armor"},
        {"key": "range", "name": "Range"},
    ]

    all_visibility_targets = [
        {"key": "all_nations", "name": "All Nations"},
        {"key": "region", "name": "Specific Region"},
        {"key": "specific_nation", "name": "Specific Nation"},
    ]

    all_progress_tiers = [
        {"key": "0", "name": "Tier 0"},
        {"key": "1", "name": "Tier 1"},
        {"key": "2", "name": "Tier 2"},
        {"key": "3", "name": "Tier 3"},
        {"key": "4", "name": "Tier 4"},
    ]

    # District tiers are a separate, smaller scale from progress_tiers above
    # (0-4, used by quest/spell slots) — districts only go up to tier 3
    # today (see json-data's district_defs). Used by the District Support
    # Override modifier's "Simulated Tier" dropdown.
    all_district_tiers = [
        {"key": "1", "name": "Tier 1"},
        {"key": "2", "name": "Tier 2"},
        {"key": "3", "name": "Tier 3"},
    ]

    _tech_category_keys = sorted({v.get("type", "") for v in json_data.get("tech", {}).values() if v.get("type")})
    all_tech_categories = [{"key": k.lower(), "name": k} for k in _tech_category_keys]

    return {
        "modifier_types": modifier_types,
        "sorted_modifier_types": sorted_modifier_types,
        "all_resources": all_resources,
        "unit_upkeep_resource_options": unit_upkeep_resource_options,
        "all_trade_resources": all_trade_resources,
        "all_attributes": all_attributes,
        "all_cities": all_cities,
        "all_jobs": all_jobs,
        "all_job_special_fields": all_job_special_fields,
        "scope_definitions": scope_definitions,
        "scopes_by_source_type": scopes_by_source_type,
        "scaling_types": scaling_types,
        "sorted_scaling_types": sorted_scaling_types,
        "sorted_scaling_type_keys": sorted_scaling_type_keys,
        "all_terrains": all_terrains,
        "all_district_categories": all_district_categories,
        "all_district_defs": all_district_defs,
        "all_mrp_defs": all_mrp_defs,
        "all_unit_categories": all_unit_categories,
        "all_unit_stats": all_unit_stats,
        "all_progress_tiers": all_progress_tiers,
        "all_district_tiers": all_district_tiers,
        "all_tech_categories": all_tech_categories,
        "all_visibility_targets": all_visibility_targets,
    }
