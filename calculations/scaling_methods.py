from app_core import category_data, json_data


def flat(target, scaling_x=1, scaling_extra="", context=None):
    return 1


def per_x_money(target, scaling_x=100, scaling_extra="", context=None):
    money = target.get("money", 0) or 0
    divisor = float(scaling_x) if scaling_x else 100
    return int(money / divisor)


def per_x_resource(target, scaling_x=1, scaling_extra="", context=None):
    resource = target.get("resource_storage", {}).get(scaling_extra, 0) or 0
    divisor = float(scaling_x) if scaling_x else 1
    return int(resource / divisor)


def per_x_shallow_and_deep_water_tiles(target, scaling_x=1, scaling_extra="", context=None):
    territory = target.get("territory_types", {}) or {}
    shallow = territory.get("shallow_water", 0)
    deep = territory.get("deep_water", 0)
    divisor = float(scaling_x) if scaling_x else 1
    return int((shallow + deep) / divisor)


def per_x_magic_nodes(target, scaling_x=1, scaling_extra="", context=None):
    territory = (target.get("_calc_cache") or {}).get("territory_node_counts", {}).get("magic", 0)
    divisor = float(scaling_x) if scaling_x else 1
    return int(territory / divisor)


def per_x_resource_nodes(target, scaling_x=1, scaling_extra="", context=None):
    """Total territory nodes (active + inactive) for any resource type via scaling_extra."""
    if not scaling_extra:
        return 0
    territory = (target.get("_calc_cache") or {}).get("territory_node_counts", {}).get(scaling_extra, 0)
    divisor = float(scaling_x) if scaling_x else 1
    return int(territory / divisor)


def per_x_bloodthirsty_pops(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    divisor = float(scaling_x) if scaling_x else 1
    return int(cache.get("bloodthirsty_pop_count", 0) / divisor)


def per_x_primary_culture_pops_world(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    divisor = float(scaling_x) if scaling_x else 1
    return int(cache.get("primary_culture_pop_count", 0) / divisor)


def per_x_primary_religion_pops_world(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    divisor = float(scaling_x) if scaling_x else 1
    return int(cache.get("primary_religion_pop_count", 0) / divisor)


def per_x_domestic_primary_culture_pops(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    divisor = float(scaling_x) if scaling_x else 1
    return int(cache.get("domestic_primary_culture_pop_count", 0) / divisor)


def per_x_domestic_primary_religion_pops(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    divisor = float(scaling_x) if scaling_x else 1
    return int(cache.get("domestic_primary_religion_pop_count", 0) / divisor)


def per_x_pops(target, scaling_x=1, scaling_extra="", context=None):
    pops = target.get("pop_count", 0) or 0
    divisor = float(scaling_x) if scaling_x else 1
    return int(pops / divisor)


def _get_unit_defs_cache():
    """Unit definitions for subtype filtering, keyed the same way
    target.land_units/naval_units are: load_db_units() era-prefixes a unit's
    key ("Classical Light Archers") whenever its base name ("Light Archers")
    collides across multiple eras — a raw {name: doc} map keyed straight off
    the units collection's own "name" field (this function's previous
    implementation) never matches those era-prefixed keys at all, silently
    treating every such unit as melee/non-cavalry/non-ranged/non-magical
    regardless of its real stats. Reuses load_db_units's own request/thread
    -scoped cache rather than caching independently here."""
    from calculations.field_calculations import load_db_units
    return load_db_units()


def _count_filtered(units_dict, subtype=""):
    """Count units matching a subtype filter from a {unit_key: count} dict.
    subtype: '' or 'all' = count everything; 'infantry' = melee non-cavalry;
             'cavalry', 'ranged', 'magical', 'mundane'.
    """
    if not isinstance(units_dict, dict) or not units_dict:
        return 0
    if not subtype or subtype == "all":
        return sum(v for v in units_dict.values() if isinstance(v, (int, float)))

    defs = _get_unit_defs_cache()
    total = 0
    for unit_key, count in units_dict.items():
        if not isinstance(count, (int, float)) or count <= 0:
            continue
        # unit_key is already in load_db_units's own key format — era-
        # prefixed ("Classical Light Archers") whenever the base name
        # collides across eras, plain otherwise — so no further lookup
        # fallback is needed here (see _get_unit_defs_cache's docstring).
        udef = defs.get(unit_key) or {}
        is_melee = bool(udef.get("melee"))
        is_cavalry = bool(udef.get("cavalry"))
        is_ranged = bool(udef.get("ranged"))
        is_magical = bool(udef.get("is_magical"))

        if subtype == "infantry" and is_melee and not is_cavalry:
            total += count
        elif subtype == "cavalry" and is_cavalry:
            total += count
        elif subtype == "ranged" and is_ranged:
            total += count
        elif subtype == "magical" and is_magical:
            total += count
        elif subtype == "mundane" and not is_magical:
            total += count
    return total


def per_x_units(target, scaling_x=1, scaling_extra="", context=None):
    land = target.get("land_units", {}) or {}
    naval = target.get("naval_units", {}) or {}
    divisor = float(scaling_x) if scaling_x else 1
    total = _count_filtered(land, scaling_extra) + _count_filtered(naval, scaling_extra)
    return int(total / divisor)


def per_x_naval_units(target, scaling_x=1, scaling_extra="", context=None):
    units = target.get("naval_units", {}) or {}
    divisor = float(scaling_x) if scaling_x else 1
    return int(_count_filtered(units, scaling_extra) / divisor)


def per_x_land_units(target, scaling_x=1, scaling_extra="", context=None):
    units = target.get("land_units", {}) or {}
    divisor = float(scaling_x) if scaling_x else 1
    return int(_count_filtered(units, scaling_extra) / divisor)


def per_x_sessions_with_library(target, scaling_x=1, scaling_extra="", context=None):
    return per_x_district_sessions(target, scaling_x=scaling_x, scaling_extra="library", context=context)


def per_x_district_sessions(target, scaling_x=1, scaling_extra="", context=None):
    """Count sessions a district (by def_key) has been active.

    Reads from nation modifiers with modifier_type 'district_session_count'
    and a matching district_key. Also checks for modifiers with
    modifier_type 'district_duration' whose source contains the district
    name (legacy/manual format). scaling_extra = the district def_key to
    look up.

    district_session_count's field is a template ("district_sessions_
    {district_key}", see json-data/modifier_types.json) resolved only at
    aggregation time — the stored modifier's own "field" is always blank,
    so the old `m.get("field") == field_key` check here never matched any
    real stored modifier, and this always returned 0 regardless of how
    many sessions had actually accumulated (see the 2026-10-04 "Dyeak"
    incident, where the tick-side counter had the same field/modifier_type
    mismatch — fixed in helpers/tick_helpers.py's district_duration_tick).
    """
    if not scaling_extra:
        return 0
    modifiers = target.get("modifiers", []) or []
    sessions = 0
    for m in modifiers:
        if not isinstance(m, dict):
            continue
        if m.get("modifier_type") == "district_session_count" and m.get("district_key") == scaling_extra:
            try:
                sessions = max(sessions, int(m.get("value", 0)))
            except (TypeError, ValueError):
                pass
        elif m.get("modifier_type") == "district_duration":
            src = (m.get("source") or "").lower()
            if scaling_extra.lower() in src:
                try:
                    sessions = max(sessions, int(m.get("value", 0)))
                except (TypeError, ValueError):
                    pass
    divisor = float(scaling_x) if scaling_x else 1
    return int(sessions / divisor)


def per_x_terrain_tiles(target, scaling_x=1, scaling_extra="", context=None):
    territory = target.get("territory_types", {}) or {}
    terrain_count = territory.get(scaling_extra, 0) if scaling_extra else 0
    divisor = float(scaling_x) if scaling_x else 1
    return int(terrain_count / divisor)


def per_x_district_category(target, scaling_x=1, scaling_extra="", context=None):
    from app_core import mongo as _mongo
    districts = target.get("districts", []) or []
    if not districts or not scaling_extra:
        return 0
    def_keys = {d.get("def_key") or d.get("type", "") for d in districts if isinstance(d, dict)}
    def_keys.discard("")
    if not def_keys:
        return 0
    key_to_cat = {
        r["key"]: r.get("category", "")
        for r in _mongo.db.district_defs.find({"key": {"$in": list(def_keys)}}, {"key": 1, "category": 1, "_id": 0})
    }
    count = sum(
        1 for d in districts
        if isinstance(d, dict) and key_to_cat.get(d.get("def_key") or d.get("type", "")) == scaling_extra
    )
    divisor = float(scaling_x) if scaling_x else 1
    return int(count / divisor)


def per_x_specific_districts(target, scaling_x=1, scaling_extra="", context=None):
    """Count districts matching ANY def_key in a comma-separated list
    (scaling_extra, e.g. "farm,dock"), divided by X, floored.

    For an OR condition across a small named set of specific districts —
    per_x_district_category matches by a district's whole category instead,
    which can be too broad (e.g. "farm" and "dock" both share the "food"
    category along with Pasture/Granary/Fishery/Mills, which a condition
    meant only for "has access to farmers or fishermen" must not match)."""
    if not scaling_extra:
        return 0
    wanted = {k.strip() for k in scaling_extra.split(",") if k.strip()}
    if not wanted:
        return 0
    districts = target.get("districts", []) or []
    count = sum(
        1 for d in districts
        if isinstance(d, dict) and (d.get("def_key") or d.get("type", "")) in wanted
    )
    divisor = float(scaling_x) if scaling_x else 1
    return int(count / divisor)


def per_x_administration(target, scaling_x=1, scaling_extra="", context=None):
    administration = float(target.get("administration", 0) or 0)
    divisor = float(scaling_x) if scaling_x else 1
    return int(administration / divisor)


def per_x_pct_stability_gain_chance(target, scaling_x=1, scaling_extra="", context=None):
    """Registered under the key "per_x%_stability_gain_chance" (matching
    scaling_types.json) — Python identifiers can't contain "%", so the
    function name and registry key necessarily differ here, unlike every
    other scaling method.

    Scales by stability_gain_chance treated as a whole percentage (0.05 ->
    5) rather than the raw 0-1 fraction, divided by scaling_x. A plain
    per_x_-style division of the raw fraction would floor to 0 for almost
    any realistic scaling_x, since a fraction divided by an integer >= 1
    stays under 1 — the "%" in the name signals this percentage conversion
    is deliberate, not a naming mistake.
    """
    stability_gain_chance = float(target.get("stability_gain_chance", 0) or 0)
    divisor = float(scaling_x) if scaling_x else 1
    return int((stability_gain_chance * 100) / divisor)


def per_x_land_unit_slots(target, scaling_x=1, scaling_extra="", context=None):
    """Scales by the nation's land_unit_capacity (the number of land unit
    "slots" it can field at any given time) divided by scaling_x."""
    land_unit_capacity = float(target.get("land_unit_capacity", 0) or 0)
    divisor = float(scaling_x) if scaling_x else 1
    return int(land_unit_capacity / divisor)


def per_x_active_wars(target, scaling_x=1, scaling_extra="", context=None):
    """Scales by how many wars the nation is CURRENTLY, actively fighting
    (any stance — Attacker or Defender), divided by scaling_x.

    A war counts as active using the exact same liveness check
    helpers/tick_helpers.py's nation_war_support_tick and
    nation_infamy_decay_tick already use: declared by the current session
    and not yet ended (session_declared <= current_session and
    (session_ended is None or session_ended >= current_session)). Mirrors
    per_x_nations_in_shared_market's pattern of an independent, self-
    contained DB query rather than relying on a pre-populated field —
    "wars" is a linked_object array resolved via a join table
    (war_links), not a plain field already sitting on the target dict.

    Primarily useful as a condition (condition_operator "<=" value 0) to
    check whether a nation is at peace, e.g. Mighty Warband's income
    penalty for not being at war — but works as an ordinary multiplier
    too, for any modifier that should scale with how many wars a nation is
    juggling at once.
    """
    from app_core import mongo as _mongo
    from bson import ObjectId as _ObjectId
    nation_id = str(target.get("_id", ""))
    if not nation_id:
        return 0
    try:
        global_modifiers = _mongo.db.global_modifiers.find_one({"name": "global_modifiers"})
        current_session = global_modifiers.get("session_counter", 0) if global_modifiers else 0

        links = list(_mongo.db.war_links.find(
            {"participant": nation_id, "stance": {"$in": ["Attacker", "Defender"]}}
        ))
        active_war_ids = set()
        for link in links:
            war_id = link.get("war")
            if not war_id or war_id in active_war_ids:
                continue
            war = _mongo.db.wars.find_one({"_id": _ObjectId(war_id)})
            if not war:
                continue
            session_declared = war.get("session_declared", 0)
            session_ended = war.get("session_ended", None)
            if session_declared <= current_session and (session_ended is None or session_ended >= current_session):
                active_war_ids.add(war_id)
        count = len(active_war_ids)
    except Exception:
        count = 0
    divisor = float(scaling_x) if scaling_x else 1
    return int(count / divisor)


def per_x_resource_produced(target, scaling_x=1, scaling_extra="", context=None):
    production = target.get("resource_production", {}) or {}
    amount = float(production.get(scaling_extra, 0) or 0) if scaling_extra else 0
    divisor = float(scaling_x) if scaling_x else 1
    return int(amount / divisor)


def per_x_cultures(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    count = cache.get("culture_count", 0)
    divisor = float(scaling_x) if scaling_x else 1
    return int(count / divisor)


def per_x_religions(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    count = cache.get("religion_count", 0)
    divisor = float(scaling_x) if scaling_x else 1
    return int(count / divisor)


def per_x_cultures_and_religions(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    count = cache.get("culture_count", 0) + cache.get("religion_count", 0)
    divisor = float(scaling_x) if scaling_x else 1
    return int(count / divisor)


def per_x_minority_cultures(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    count = max(0, cache.get("culture_count", 0) - 1)
    divisor = float(scaling_x) if scaling_x else 1
    return int(count / divisor)


def per_x_minority_religions(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    count = max(0, cache.get("religion_count", 0) - 1)
    divisor = float(scaling_x) if scaling_x else 1
    return int(count / divisor)


def per_x_minority_cultures_and_religions(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    count = max(0, cache.get("culture_count", 0) + cache.get("religion_count", 0) - 2)
    divisor = float(scaling_x) if scaling_x else 1
    return int(count / divisor)


def per_x_slaves(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    divisor = float(scaling_x) if scaling_x else 1
    return int(cache.get("slave_count", 0) / divisor)


def per_x_money_income(target, scaling_x=1, scaling_extra="", context=None):
    income = float(target.get("money_income", 0) or 0)
    divisor = float(scaling_x) if scaling_x else 1
    return int(income / divisor)


def per_x_foreign_culture_pops(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    divisor = float(scaling_x) if scaling_x else 1
    return int(cache.get("foreign_culture_pop_count", 0) / divisor)


def per_x_foreign_religion_pops(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    divisor = float(scaling_x) if scaling_x else 1
    return int(cache.get("foreign_religion_pop_count", 0) / divisor)


def per_x_minority_pops(target, scaling_x=1, scaling_extra="", context=None):
    """A minority pop is one of this nation's own pops whose culture OR
    religion differs from the nation's primary — counted once per pop, not
    once per non-primary culture and once per non-primary religion. See
    minority_pop_count in _build_nation_calc_cache (field_calculations.py)
    for how this differs from per_x_minority_cultures/_religions (which
    count distinct culture/religion values, not actual pop headcount) and
    from per_x_foreign_culture_pops/_religion_pops (which count OTHER
    nations' pops sharing this nation's primary identity)."""
    cache = target.get("_calc_cache", {}) or {}
    divisor = float(scaling_x) if scaling_x else 1
    return int(cache.get("minority_pop_count", 0) / divisor)


def per_x_vassals(target, scaling_x=1, scaling_extra="", context=None):
    cache = target.get("_calc_cache", {}) or {}
    vassal_counts = cache.get("vassal_counts", {})
    if not scaling_extra or scaling_extra == "all":
        count = sum(vassal_counts.values())
    else:
        count = vassal_counts.get(scaling_extra, 0)
    divisor = float(scaling_x) if scaling_x else 1
    return int(count / divisor)


def per_x_excess_resource(target, scaling_x=1, scaling_extra="", context=None):
    if not scaling_extra:
        return 0
    excess = target.get("resource_excess", {}) or {}
    amount = max(0, float(excess.get(scaling_extra, 0) or 0))
    divisor = float(scaling_x) if scaling_x else 1
    return int(amount / divisor)


def per_x_excess_territory(target, scaling_x=1, scaling_extra="", context=None):
    """Territory tiles held beyond the nation's effective_territory capacity,
    floored at 0. effective_territory/current_territory are precalculated
    before the general modifier pass runs (see attributes_to_precalculate in
    field_calculations.py), so both are already correct on `target` here.
    """
    current_territory = target.get("current_territory", 0) or 0
    effective_territory = target.get("effective_territory", 0) or 0
    excess = max(0, current_territory - effective_territory)
    divisor = float(scaling_x) if scaling_x else 1
    return int(excess / divisor)


def _get_unit_upkeep_cache():
    """Lazy-load and cache unit upkeep.

    land/naval/support_units dicts can store unit keys as the display name
    ("Orchal Cavalry"), as lowercase-underscore ("orchal_cavalry"), or as
    era-prefixed lowercase ("medieval_orchal_cavalry"). All three variants
    are stored so whichever format a particular nation uses will hit.
    """
    if not hasattr(_get_unit_upkeep_cache, "_cache"):
        db = category_data["units"]["database"]
        cache = {}
        for u in db.find({}, {"name": 1, "era": 1, "upkeep": 1, "_id": 0}):
            raw_name = u.get("name") or ""
            if not raw_name:
                continue
            era = (u.get("era") or "").lower().replace(" ", "_")
            name_lower = raw_name.lower().replace(" ", "_")
            upkeep_raw = u.get("upkeep") or []
            upkeep = {}
            if isinstance(upkeep_raw, list):
                for row in upkeep_raw:
                    res = row.get("resource", "")
                    cost = row.get("cost", 0)
                    if res:
                        upkeep[res] = float(cost or 0)
            elif isinstance(upkeep_raw, dict):
                for res, cost in upkeep_raw.items():
                    upkeep[res] = float(cost or 0)
            # Register under all key variants that land_units might use
            for key in {raw_name, name_lower, f"{era}_{name_lower}" if era else name_lower}:
                if key and key not in cache:
                    cache[key] = upkeep
        _get_unit_upkeep_cache._cache = cache
    return _get_unit_upkeep_cache._cache


def _sum_upkeep(units_dict, upkeep_cache, filter_resource=""):
    """Sum resource upkeep across a {unit_key: count} dict.

    filter_resource: resource name to isolate (e.g. 'food'), or '' / 'all' for all resources.
    """
    if not isinstance(units_dict, dict):
        return 0.0
    total = 0.0
    use_all = not filter_resource or filter_resource == "all"
    for unit_key, count in units_dict.items():
        if not isinstance(count, (int, float)) or count <= 0:
            continue
        upkeep = upkeep_cache.get(unit_key, {})
        if use_all:
            total += count * sum(upkeep.values())
        else:
            total += count * upkeep.get(filter_resource, 0)
    return total


def per_x_unit_upkeep(target, scaling_x=1, scaling_extra="", context=None):
    """Total resource upkeep cost across all units (land + naval + support).

    scaling_extra: resource key to filter by (e.g. 'food', 'wood'), or empty / 'all'
                  to sum upkeep across all resource types.
    scaling_x:    divide the result by this amount, floored to int.
    """
    divisor = float(scaling_x) if scaling_x else 1
    cache = _get_unit_upkeep_cache()
    total = 0.0
    for units_key in ("land_units", "naval_units", "support_units"):
        total += _sum_upkeep(target.get(units_key, {}) or {}, cache, scaling_extra)
    return int(total / divisor)


def per_x_nations_in_shared_market(target, scaling_x=1, scaling_extra="", context=None):
    from app_core import mongo as _mongo
    nation_id = str(target.get("_id", ""))
    if not nation_id:
        return 0
    try:
        my_links = list(_mongo.db.market_links.find({"member": nation_id}, {"market": 1}))
        my_market_ids = [lnk["market"] for lnk in my_links if lnk.get("market")]
        if not my_market_ids:
            return 0
        partner_links = _mongo.db.market_links.find(
            {"market": {"$in": my_market_ids}, "member": {"$ne": nation_id}},
            {"member": 1},
        )
        unique_partners = {lnk["member"] for lnk in partner_links if lnk.get("member")}
        count = len(unique_partners)
    except Exception:
        count = 0
    divisor = float(scaling_x) if scaling_x else 1
    return int(count / divisor)


def per_x_ruling_character_artifact_slots(target, scaling_x=1, scaling_extra="", context=None):
    """Scales by the HIGHEST artifact_slots among the target nation's current
    ruling characters (characters.ruling_nation_org == this nation's _id) —
    the max, not a sum, so multiple rulers don't stack the bonus."""
    from app_core import mongo as _mongo
    nation_id = str(target.get("_id", ""))
    if not nation_id:
        return 0
    try:
        rulers = _mongo.db.characters.find(
            {"ruling_nation_org": nation_id}, {"artifact_slots": 1}
        )
        best = max((r.get("artifact_slots", 0) or 0 for r in rulers), default=0)
    except Exception:
        best = 0
    divisor = float(scaling_x) if scaling_x else 1
    return int(best / divisor)


def per_x_ruling_character_is_adult(target, scaling_x=1, scaling_extra="", context=None):
    """1 (divided by scaling_x) if ANY of the target nation's current ruling
    characters (characters.ruling_nation_org == this nation's _id) has
    age > 0 — i.e. isn't a child — else 0.

    Mirrors per_x_ruling_character_artifact_slots's "best of multiple rulers"
    pattern (a boolean OR instead of a max), so a nation with several rulers
    doesn't need all of them to be adults to unlock the bonus. Used as a
    flat 0/1 scaling gate (e.g. by the Grand Archive of Sapieni-Nabu's
    research_production bonus, which is disabled while the ruler is a
    child) rather than as a true per-X divisor.
    """
    from app_core import mongo as _mongo
    nation_id = str(target.get("_id", ""))
    if not nation_id:
        return 0
    try:
        rulers = _mongo.db.characters.find(
            {"ruling_nation_org": nation_id}, {"age": 1}
        )
        has_adult_ruler = any((r.get("age", 1) or 0) > 0 for r in rulers)
    except Exception:
        has_adult_ruler = False
    divisor = float(scaling_x) if scaling_x else 1
    return int((1 if has_adult_ruler else 0) / divisor)


# Registry — each key must match scaling_types.json (plus legacy aliases).
SCALING_METHODS = {
    "flat": flat,
    "per_x_money": per_x_money,
    "per_x_resource": per_x_resource,
    "per_x_shallow_and_deep_water_tiles": per_x_shallow_and_deep_water_tiles,
    "per_x_magic_nodes": per_x_magic_nodes,
    "per_x_bloodthirsty_pops": per_x_bloodthirsty_pops,
    "per_x_primary_culture_pops_world": per_x_primary_culture_pops_world,
    "per_x_primary_religion_pops_world": per_x_primary_religion_pops_world,
    "per_x_domestic_primary_culture_pops": per_x_domestic_primary_culture_pops,
    "per_x_domestic_primary_religion_pops": per_x_domestic_primary_religion_pops,
    "per_x_pops": per_x_pops,
    "per_x_units": per_x_units,
    "per_x_naval_units": per_x_naval_units,
    "per_x_land_units": per_x_land_units,
    "per_x_sessions_with_library": per_x_sessions_with_library,
    "per_x_district_sessions": per_x_district_sessions,
    "per_x_terrain_tiles": per_x_terrain_tiles,
    "per_x_district_category": per_x_district_category,
    "per_x_specific_districts": per_x_specific_districts,
    "per_x_administration": per_x_administration,
    "per_x%_stability_gain_chance": per_x_pct_stability_gain_chance,
    "per_x_land_unit_slots": per_x_land_unit_slots,
    "per_x_active_wars": per_x_active_wars,
    "per_x_resource_produced": per_x_resource_produced,
    "per_x_resource_nodes": per_x_resource_nodes,
    "per_x_cultures": per_x_cultures,
    "per_x_religions": per_x_religions,
    "per_x_cultures_and_religions": per_x_cultures_and_religions,
    "per_x_minority_cultures": per_x_minority_cultures,
    "per_x_minority_religions": per_x_minority_religions,
    "per_x_minority_cultures_and_religions": per_x_minority_cultures_and_religions,
    "per_x_slaves": per_x_slaves,
    "per_x_money_income": per_x_money_income,
    "per_x_foreign_culture_pops": per_x_foreign_culture_pops,
    "per_x_foreign_religion_pops": per_x_foreign_religion_pops,
    "per_x_minority_pops": per_x_minority_pops,
    "per_x_vassals": per_x_vassals,
    "per_x_excess_resource": per_x_excess_resource,
    "per_x_excess_territory": per_x_excess_territory,
    "per_x_nations_in_shared_market": per_x_nations_in_shared_market,
    "per_x_unit_upkeep": per_x_unit_upkeep,
    "per_x_ruling_character_artifact_slots": per_x_ruling_character_artifact_slots,
    "per_x_ruling_character_is_adult": per_x_ruling_character_is_adult,
}


def get_scaling_multiplier(scaling_key, target, scaling_x=1, scaling_extra="", context=None):
    if not scaling_key or scaling_key == "flat":
        return 1
    method = SCALING_METHODS.get(scaling_key)
    if method is None:
        return 1
    try:
        return method(target, scaling_x=scaling_x, scaling_extra=scaling_extra, context=context)
    except Exception:
        return 1
