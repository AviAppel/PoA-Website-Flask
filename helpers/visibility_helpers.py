"""
Unified visibility gate system.

Entry points for route handlers:
    gate_item_view(data_type, item, *, user, view_access_level, is_non_player_admin)
        -> (visibility_level, visibility_bypassed)

    gate_item_edit(data_type, item, *, user, view_access_level, is_non_player_admin)
        -> True | redirect Response

Supporting functions also used by change_routes.py (replacing the private helpers
that previously lived there):
    build_nation_visibility_map()
    apply_nation_visibility(changes, visibility_map)
    is_change_visibility_bypassed()
    log_visibility_bypass(*, page_url, nation_name, source, user)
"""

from datetime import datetime, timezone
from bson import ObjectId
from flask import g, request, redirect, flash
from app_core import mongo


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Maps data_type → how to resolve the parent nation ObjectId.
# "direct"  : the item IS the nation
# "one_hop" : item[nation_field] is the nation ObjectId
# "two_hop" : item[owner_field] → hop_collection document → [nation_field]
# "region"  : item[region_field] is a region ObjectId, not a nation one — a
#             mercenary company has no single owning nation (only a region
#             it's stationed in, and a "patron" nation that merely employs
#             it), so this resolves to a region id used only as the
#             has-a-placement truthy check in get_item_visibility; the
#             actual tier computation for these types dispatches to their
#             own compute_*_visibility function instead of compute_visibility.
VISIBILITY_CONFIG = {
    "nations": {
        "resolution": "direct",
    },
    "characters": {
        "resolution": "one_hop",
        "nation_field": "ruling_nation_org",
    },
    "artifacts": {
        "resolution": "two_hop",
        "owner_field": "owner",
        "hop_collection": "characters",
        "nation_field": "ruling_nation_org",
    },
    "merchants": {
        "resolution": "one_hop",
        "nation_field": "location",
    },
    "mercenaries": {
        "resolution": "region",
        "region_field": "region",
    },
}

# Maps nation form field names → minimum visibility tier required to see/edit them.
# Fields absent from this dict pass through POST handlers unchanged (calculated/internal).
NATION_EDIT_FIELD_TIERS = {
    # Tier 0 — always visible / editable
    "name": 0, "region": 0, "government_type": 0, "origin": 0, "notes": 0,
    "nomad_camp_type": 0,
    # Tier 1 — demographics
    "primary_race": 1, "primary_culture": 1, "primary_religion": 1,
    # Tier 2 — stability / laws
    "stability": 2, "infamy": 2, "war_support": 2, "karma": 2, "rolling_karma": 2, "temporary_karma": 2,
    "administration": 2,
    "tax_stance": 2, "military_funding": 2, "conscription_type": 2,
    "diplomatic_stance": 2, "expansion_stance": 2, "economy_type": 2,
    "magic_stance": 2, "centralization_law": 2, "citizenship_stance": 2,
    "foreign_acceptance": 2, "subject_stance": 2, "land_doctrine": 2,
    "naval_doctrine": 2, "scientific_stance": 2, "mercenary_law": 2,
    "consumption_stance": 2, "succession_type": 2, "slavery_stance": 2,
    "vassal_type": 2, "justice_stance": 2,
    # compliance/concessions deliberately tier 2, not 3 — they're the
    # overlord-vassal relationship's own internal state, and an overlord's
    # ENTIRE visibility into a vassal they have no other relationship with
    # (no shared region/market/pact) comes from exactly one source: the
    # structural overlord/vassal bonus in calculations/visibility.py's
    # _structural_relationship_bonus, which is +2. Tier 3 made these fields
    # silently un-editable (stripped by strip_form_data_to_tier before the
    # change request was even built — no error, the edit just didn't take)
    # for any overlord who didn't ALSO happen to share a region or market
    # with that specific vassal. See the 2026-10-13 "can't request changes
    # to a vassal's concessions/compliance" report.
    "compliance": 2, "concessions": 2,
    # Tier 3 — districts / modifiers / tech
    "districts": 3, "cities": 3, "technologies": 3, "modifiers": 3,
    "progress_quests": 3, "shared_quests": 3, "territory_types": 3, "nodes": 3,
    "current_territory": 3, "road_usage": 3,
    "overlord": 3,
    # Tier 4 — military / resources
    "land_units": 4, "naval_units": 4, "support_units": 4,
    "resource_storage": 4, "money": 4, "jobs": 4,
    # Tier 4 — admin-only fields (never shown to non-admins on edit form)
    "rp_mod_notes": 4,
}

# Maps data_type → field_name → minimum visibility tier required to VIEW the field.
# Fields absent from a type's dict default to tier 0 (always visible).
# Only applies to data types in _VISIBILITY_GATED_TYPES (characters, artifacts).
ITEM_VIEW_FIELD_TIERS = {
    "characters": {
        # Tier 0
        "name": 0, "race": 0, "culture": 0, "religion": 0, "region": 0,
        "player": 0, "creator": 0, "ruling_nation_org": 0,
        # Tier 1
        "character_type": 1,
        "age": 1, "health_status": 1,
        # Tier 2
        "character_subtype": 2,
        "positive_titles": 2, "negative_titles": 2,
        "strengths": 2, "weaknesses": 2,
        "positive_quirk": 2, "negative_quirk": 2,
        "artifacts": 2, 
        # Tier 3
        "rulership": 3, "cunning": 3, "charisma": 3,
        "prowess": 3, "magic": 3, "strategy": 3,
        "death_chance": 3, "heal_chance": 3, "stat_gain_chance": 3,
        "elderly_age": 3, "age_status": 3, 
        "artifact_slots": 3, "used_artifact_slots": 3, "artifact_loss_chance": 3,
        "magic_point_income": 3, "magic_point_capacity": 3,
        "progress_quests": 3, "modifiers": 3, "notes": 3,
        # Tier 4
        "magic_points": 4,
    },
    "artifacts": {
        # Tier 0 — public info
        "name": 0, "rarity": 0,
        # Tier 1
        "creator": 1,
        # Tier 2
        "owner": 2,
        # Tier 3
        "effect_description": 3, "modifiers": 3,
        "equipped": 3, "artifact_slot_usage": 3,
    },
    # Mirrors NATION_VIEW_FIELD_TIERS's tiering philosophy at merchant scale:
    # identity/location public, operational logistics low-tier, districts/
    # quests/modifiers mid-tier, treasury and resource details most
    # sensitive (nations' money/resource_storage equivalent).
    "merchants": {
        # Tier 1 — operational logistics
        "hostile_encounter_chance": 1, "trade_speed": 1,
        "import_slots": 1, "export_slots": 1,
        # Tier 2
        "resource_production": 2, "resource_capacity": 2,
        # Tier 3 — districts / quests / modifiers
        "production_district_1": 3, "production_district_2": 3,
        "production_district_3": 3, "specialty_district": 3,
        "luxury_district": 3, "progress_quests": 3, "modifiers": 3,
        # Tier 4 — treasury and resource reserves (most sensitive)
        "income": 4, "treasury": 4, "resource_storage": 4,
    },
    # Mirrors the merchants tiering philosophy: identity/reputation public,
    # hiring logistics low-tier, financial budgets mid-tier, actual military
    # composition most sensitive (mirrors nations' land_units/naval_units
    # at tier 4). "treasury" and "progress_quests" already carry their own
    # admin-only view_access_level gate in mercenaries.json — a separate,
    # stricter axis from this nation-relationship tier scale — so they're
    # deliberately absent here.
    "mercenaries": {
        # Tier 1 — hiring logistics
        "leaders": 1, "ruler_artifact_slots": 1,
        "hiring_cost": 1, "mech_rp_hiring_cost": 1, "max_units": 1,
        # Tier 2 — financial standing
        "upkeep": 2, "land_budget": 2, "land_budget_spent": 2,
        "naval_budget": 2, "naval_budget_spent": 2,
        # Tier 3 — districts / progress slots / modifiers
        "districts": 3, "0_progress_slots": 3, "1_progress_slots": 3,
        "2_progress_slots": 3, "3_progress_slots": 3, "4_progress_slots": 3,
        "modifiers": 3, "notes": 3,
        # Tier 4 — actual military composition (most sensitive)
        "land_units": 4, "naval_units": 4,
    },
}


# Maps nation field name -> minimum visibility tier required to VIEW it on
# templates/nation_owner.html (and the mirrored edit form). Consumed via
# nation_field_tier() below, exposed to templates as a Jinja global so each
# field/row can gate itself individually instead of an entire section sharing
# one tier. Fields absent from this dict default to tier 0 (always visible) —
# that default is deliberate for purely cosmetic fields (name, flags, banner,
# accent color) which were never part of the old section-based gating either.
#
# This replaces the old scheme where e.g. the whole "Resources & Jobs" section
# was tier 4 (money bundled in with production/jobs/units) and the "Trade"
# section had no gate at all (money/income fully public). Money is now the
# most-restricted field on the page; trade logistics (import/export slots,
# trade speed, ongoing deals) are deliberately low-tier per design intent —
# knowing a nation trades doesn't reveal much, but its treasury does.
NATION_VIEW_FIELD_TIERS = {
    # Tier 1 — demographics, pacts/vassalage, trade logistics (low-sensitivity)
    # (primary_race/primary_culture/primary_religion are deliberately absent here —
    # they default to tier 0 and are always visible; only the detailed pop-level
    # breakdown ("pops") requires tier 1.)
    "pops": 1, "unique_minority_count": 1,
    "overlord": 1, "vassal_type": 1, "compliance": 1, "disobey_chance": 1,
    "rebellion_chance": 1, "compliance_gain_chance": 1, "compliance_loss_chance": 1,
    "concessions_chance": 1, "concessions_qty": 1, "concessions": 1,
    "vassal_slots": 1, "vassals": 1,
    "military_alliance_slots": 1, "defensive_pact_slots": 1,
    "non_aggression_pact_slots": 1, "diplomatic_relations": 1,
    "remaining_import_slots": 1, "import_slots": 1,
    "remaining_export_slots": 1, "export_slots": 1, "trade_speed": 1,
    "trade_routes": 1,
    "diseases": 1, "infamy": 1,

    # Tier 2 — stability / internal laws & stances
    "stability": 2, "stability_gain_chance": 2, "stability_loss_chance": 2,
    "stability_loss_chance_on_leader_death": 2,
    "war_support": 2, "prosperity_role": 2, "karma": 2, "rolling_karma": 2,
    "temporary_karma": 2, "diplomatic_range": 2, "migration_distance": 2,
    "stationary_delay": 2, "pop_loss_chance": 2, "origin": 2, "temperament": 2,
    "government_type": 2, "succession_type": 2, "nomad_camp_type": 2,
    "conscription_type": 2, "military_funding": 2, "magic_stance": 2,
    "centralization_law": 2, "citizenship_stance": 2, "foreign_acceptance": 2,
    "subject_stance": 2, "land_doctrine": 2, "naval_doctrine": 2,
    "diplomatic_stance": 2, "scientific_stance": 2, "economy_type": 2,
    "expansion_stance": 2, "mercenary_law": 2, "consumption_stance": 2,
    "tax_stance": 2, "slavery_stance": 2,

    # Tier 3 — territory / districts / tech / quests / modifiers
    # (current_territory/territory_types/effective_territory_types are deliberately
    # absent here — they default to tier 0 and are always visible; only the
    # "effective territory" capacity figure requires tier 3.)
    "administration": 3, "passive_expansion_chance": 3, "effective_territory": 3,
    "road_usage": 3, "route_capacity": 3, "nodes": 3,
    "effective_pop_capacity": 3,
    "districts": 3, "district_slots": 3, "imperial_district": 3,
    "city_slots": 3, "cities": 3, "wonders": 3,
    "technologies": 3, "technology_cost_modifier": 3,
    "technology_cost_minimum": 3, "technology_category_cost_modifiers": 3,
    "build_cost_reductions": 3,
    "progress_quests": 3, "progress_slots": 3,
    "shared_quests": 3, "modifiers": 3,

    # Tier 4 — military strength and detailed economy (most sensitive)
    "money": 4, "money_capacity": 4, "money_income": 4,
    "land_unit_count": 4, "land_unit_capacity": 4, "land_units": 4, "land_unit_details": 4,
    "naval_unit_count": 4, "naval_unit_capacity": 4, "naval_units": 4, "naval_unit_details": 4,
    "support_unit_count": 4, "support_unit_capacity": 4, "support_units": 4, "support_unit_details": 4,
    "resource_production": 4, "resource_consumption": 4, "resource_excess": 4,
    "resource_storage": 4, "nation_resource_capacity": 4,
    "working_pop_count": 4, "jobs": 4, "job_details": 4,
    "ai_state": 4,
}


def nation_field_tier(field_name, default=0):
    """Minimum visibility tier required to view `field_name` on a nation page."""
    return NATION_VIEW_FIELD_TIERS.get(field_name, default)


# ---------------------------------------------------------------------------
# Nation-id resolution
# ---------------------------------------------------------------------------

def get_nation_id_for_item(data_type: str, item: dict):
    """
    Return the parent nation ObjectId string for an item, following VISIBILITY_CONFIG.
    Returns None if the chain is broken (item has no nation → treated as publicly visible).
    """
    cfg = VISIBILITY_CONFIG.get(data_type)
    if not cfg:
        return None

    resolution = cfg["resolution"]

    if resolution == "direct":
        return str(item.get("_id", "")) or None

    if resolution == "one_hop":
        raw = item.get(cfg["nation_field"])
        if not raw:
            return None
        try:
            ObjectId(str(raw))  # validate
        except Exception:
            return None
        return str(raw)

    if resolution == "region":
        raw = item.get(cfg["region_field"])
        if not raw:
            return None
        try:
            ObjectId(str(raw))  # validate
        except Exception:
            return None
        return str(raw)

    if resolution == "two_hop":
        owner_raw = item.get(cfg["owner_field"])
        if not owner_raw:
            return None
        try:
            owner_oid = ObjectId(str(owner_raw))
        except Exception:
            return None
        hop_doc = mongo.db[cfg["hop_collection"]].find_one(
            {"_id": owner_oid}, {cfg["nation_field"]: 1}
        )
        if not hop_doc:
            return None
        nation_raw = hop_doc.get(cfg["nation_field"])
        if not nation_raw:
            return None
        try:
            ObjectId(str(nation_raw))  # validate
        except Exception:
            return None
        return str(nation_raw)

    return None


# ---------------------------------------------------------------------------
# Ownership check
# ---------------------------------------------------------------------------

def is_item_owner(data_type: str, item: dict, user) -> bool:
    """
    Return True if the logged-in user owns the given item.
    Ownership rules:
        nations     : user has a character with ruling_nation_org == item._id
        characters  : item["player"] matches user's player._id
        artifacts   : owner character["player"] matches user's player._id
        merchants   : user has a character with ruling_nation_org == item._id
        mercenaries : user has a character with ruling_nation_org == item._id
    """
    if not user:
        return False

    player = mongo.db.players.find_one({"id": user.get("id")}, {"_id": 1})
    if not player:
        return False

    player_id = str(player["_id"])

    if data_type == "nations":
        nation_id = str(item.get("_id", ""))
        char = mongo.db.characters.find_one(
            {"player": player_id, "ruling_nation_org": nation_id}, {"_id": 1}
        )
        # Also try as ObjectId in case it's stored that way
        if not char:
            try:
                char = mongo.db.characters.find_one(
                    {"player": player_id,
                     "ruling_nation_org": ObjectId(nation_id)}, {"_id": 1}
                )
            except Exception:
                pass
        return char is not None

    if data_type == "characters":
        return str(item.get("player", "")) == player_id

    if data_type == "artifacts":
        owner_raw = item.get("owner")
        if not owner_raw:
            return False
        try:
            owner_oid = ObjectId(str(owner_raw))
        except Exception:
            return False
        char = mongo.db.characters.find_one(
            {"_id": owner_oid, "player": player_id}, {"_id": 1}
        )
        return char is not None

    if data_type == "merchants":
        # "leaders" is a queryTargetAttribute (reverse-lookup) field — it is
        # NEVER actually stored on the merchant document itself (raw docs
        # carry leaders: [] or None always), only populated at read time via
        # get_linked_objects. Reading item.get("leaders", []) here always
        # returned nothing, so this never matched — same reverse-lookup
        # pattern as the "nations" branch above, keyed by ruling_nation_org
        # (the same polymorphic field characters use to reference whichever
        # org — nation, merchant, or mercenary — they currently rule).
        merchant_id = str(item.get("_id", ""))
        if not merchant_id:
            return False
        char = mongo.db.characters.find_one(
            {"player": player_id, "ruling_nation_org": merchant_id}, {"_id": 1}
        )
        if not char:
            try:
                char = mongo.db.characters.find_one(
                    {"player": player_id,
                     "ruling_nation_org": ObjectId(merchant_id)}, {"_id": 1}
                )
            except Exception:
                pass
        return char is not None

    if data_type == "mercenaries":
        # Same reverse-lookup pattern as "merchants" above — a mercenary
        # company's leaders are found via ruling_nation_org, never a field
        # stored on the mercenary document itself.
        mercenary_id = str(item.get("_id", ""))
        if not mercenary_id:
            return False
        char = mongo.db.characters.find_one(
            {"player": player_id, "ruling_nation_org": mercenary_id}, {"_id": 1}
        )
        if not char:
            try:
                char = mongo.db.characters.find_one(
                    {"player": player_id,
                     "ruling_nation_org": ObjectId(mercenary_id)}, {"_id": 1}
                )
            except Exception:
                pass
        return char is not None

    return False


# ---------------------------------------------------------------------------
# Core visibility computation
# ---------------------------------------------------------------------------

def _is_bypass_requested(user) -> bool:
    """True when ?bypass_visibility=1 and user is admin or RP mod."""
    if not user or request.args.get("bypass_visibility") != "1":
        return False
    return bool(user.get("is_admin") or getattr(g, 'is_rp_mod', False))


def get_item_visibility(
    data_type: str,
    item: dict,
    *,
    user,
    view_access_level: int,
    is_non_player_admin: bool,
) -> tuple:
    """
    Compute (visibility_level: int, visibility_bypassed: bool) for this item.

    Never writes to the DB — callers decide whether to log.
    """
    from calculations.visibility import (
        get_viewer_nations, compute_visibility, compute_merchant_visibility, compute_mercenary_visibility,
    )

    # 1. Non-player admin or non-player RP mod → always full access, no log
    if is_non_player_admin or getattr(g, "is_non_player_rp_mod", False):
        return (4, True)

    # 2. No nation association → publicly visible
    nation_id = get_nation_id_for_item(data_type, item)
    if not nation_id:
        return (4, False)

    # 3. Owner → tier 4
    if is_item_owner(data_type, item, user):
        return (4, False)

    # 4. Admin or RP mod with explicit bypass param → tier 4, caller must log
    if _is_bypass_requested(user):
        return (4, True)

    # 5. Compute via viewer nation
    viewer_nations = get_viewer_nations(user)
    if not viewer_nations:
        return (0, False)

    # Merchants and mercenaries get their own computation rather than a
    # plain nation-to-nation lookup — see compute_merchant_visibility's and
    # compute_mercenary_visibility's docstrings.
    if data_type == "merchants":
        tier = compute_merchant_visibility(viewer_nations, item)
    elif data_type == "mercenaries":
        tier = compute_mercenary_visibility(viewer_nations, item)
    else:
        tier = compute_visibility(viewer_nations, nation_id)
    return (tier, False)


def get_mercenary_list_visibility(companies, *, user, is_non_player_admin):
    """({company _id: visibility tier}, visibility_bypassed) for a list of
    mercenary companies: get_item_visibility's rules, without its separate
    owner lookups for every company. Logs an explicit admin bypass."""
    from calculations.visibility import get_viewer_nations, compute_mercenary_visibility

    explicit_bypass = _is_bypass_requested(user)
    if is_non_player_admin or getattr(g, "is_non_player_rp_mod", False) or explicit_bypass:
        if explicit_bypass:
            log_visibility_bypass(page_url=request.url, source="mercenaries_list", user=user)
        return {company["_id"]: 4 for company in companies}, True

    own = set()
    player = mongo.db.players.find_one({"id": user.get("id")}, {"_id": 1}) if user else None
    if player:
        own = {str(character.get("ruling_nation_org")) for character in mongo.db.characters.find(
            {"player": str(player["_id"])}, {"ruling_nation_org": 1})}

    viewer_nations = get_viewer_nations(user)
    return {
        company["_id"]: 4 if str(company["_id"]) in own or not get_nation_id_for_item("mercenaries", company)
        else compute_mercenary_visibility(viewer_nations, company)
        for company in companies
    }, False


# ---------------------------------------------------------------------------
# Bypass logging
# ---------------------------------------------------------------------------

def log_visibility_bypass(*, page_url: str, nation_name: str = "", source: str, user) -> None:
    """
    Write one record to admin_visibility_logs.
    No-op if user is None or not an admin/RP mod.
    """
    if not (user and (user.get("is_admin") or getattr(g, 'is_rp_mod', False))):
        return
    mongo.db.admin_visibility_logs.insert_one({
        "admin_id": user.get("id"),
        "admin_username": user.get("name", "unknown"),
        "timestamp": datetime.now(timezone.utc),
        "page_url": page_url,
        "nation": nation_name,
        "source": source,
    })


# ---------------------------------------------------------------------------
# High-level gates for route handlers
# ---------------------------------------------------------------------------

def gate_item_view(
    data_type: str,
    item: dict,
    *,
    user,
    view_access_level: int,
    is_non_player_admin: bool,
) -> tuple:
    """
    Gate for VIEW routes on gated data types (characters, artifacts).

    Returns (visibility_level, visibility_bypassed).
    Writes the bypass log when an admin bypass is active.
    Callers should redirect/abort if visibility_level == 0 and not bypassed.
    """
    visibility_level, visibility_bypassed = get_item_visibility(
        data_type, item,
        user=user,
        view_access_level=view_access_level,
        is_non_player_admin=is_non_player_admin,
    )
    # Log explicit admin bypass (not non-player-admin auto-bypass)
    if visibility_bypassed and _is_bypass_requested(user):
        nation_name = ""
        if data_type == "nations":
            nation_name = item.get("name", "")
        log_visibility_bypass(
            page_url=request.url,
            nation_name=nation_name,
            source=f"{data_type}_view",
            user=user,
        )
    return (visibility_level, visibility_bypassed)


def gate_item_edit(
    data_type: str,
    item: dict,
    *,
    user,
    view_access_level: int,
    is_non_player_admin: bool,
):
    """
    Gate for EDIT routes.

    Returns True if the user may proceed.
    Returns a Flask redirect Response if access is denied.

    Rules:
    - Non-player-admin → always allowed, no log.
    - Admin → always allowed (edit is normal admin work, no log).
    - Owner → allowed.
    - Anyone else → redirect to item view page with a flash message.
    """
    if is_non_player_admin or view_access_level >= 7:
        return True
    if user and user.get("is_admin"):
        return True
    if is_item_owner(data_type, item, user):
        return True

    item_ref = item.get("name") or str(item.get("_id", ""))
    flash("You do not have permission to edit this item.")
    return redirect(f"/{data_type}/item/{item_ref}")


def strip_form_data_to_tier(form_data: dict, tier: int) -> dict:
    """
    Remove fields from form_data that require a visibility tier above `tier`.
    Fields not in NATION_EDIT_FIELD_TIERS pass through unchanged.
    """
    result = {}
    for key, value in form_data.items():
        required = NATION_EDIT_FIELD_TIERS.get(key)
        if required is None or required <= tier:
            result[key] = value
    return result


# ---------------------------------------------------------------------------
# Change-log helpers (moved from change_routes.py)
# These replace the private _prefixed versions that previously lived there.
# ---------------------------------------------------------------------------

def is_change_visibility_bypassed() -> bool:
    """True when an admin or RP mod has explicitly requested bypass via ?bypass_visibility=1."""
    return _is_bypass_requested(g.user) if g.user else False


def build_nation_visibility_map():
    """
    Return {nation_id_str: tier (0-4)} for all nations from the current user's
    perspective, or None if visibility is unrestricted (admin bypass or non-player-admin).
    Empty dict means the user has no ruling nation → no nation changes visible.
    """
    from calculations.visibility import get_viewer_nations, compute_all_visibilities

    if is_change_visibility_bypassed() or getattr(g, "is_non_player_admin", False):
        return None

    viewer_nations = get_viewer_nations(g.user)
    if not viewer_nations:
        return {}

    name_to_tier = compute_all_visibilities(viewer_nations)
    id_to_tier = {}
    for nation in mongo.db.nations.find({}, {"_id": 1, "name": 1}):
        id_to_tier[str(nation["_id"])] = name_to_tier.get(nation.get("name", ""), 0)
    return id_to_tier


def apply_nation_visibility(changes: list, visibility_map) -> list:
    """
    Filter and annotate changes with _visibility_tier.

    visibility_map is None  → bypass active; all changes shown, _visibility_tier=None
    visibility_map is dict  → tier-0 nation changes removed; others annotated with tier
    """
    filtered = []
    for change in changes:
        if change.get("target_collection") == "nations" and visibility_map is not None:
            tier = visibility_map.get(str(change.get("target", "")), 0)
            if tier == 0:
                continue
            change["_visibility_tier"] = tier
        else:
            change["_visibility_tier"] = None
        filtered.append(change)
    return filtered
