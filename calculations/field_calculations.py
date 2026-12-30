import math
import copy
import threading
from collections import defaultdict
from copy import deepcopy
from time import perf_counter
from app_core import mongo, json_data, category_data
from calculations.compute_functions import (
    compute_pop_count, compute_field, get_bandit_camp_income_contributions,
    get_bandit_camp_spawn_chance_unit_contributions, BANDIT_CAMP_SPAWN_CHANCE_FLOOR,
    compute_resource_production, MAX_STAT_CAP,
)
from calculations.scaling_methods import get_scaling_multiplier
from bson.objectid import ObjectId

# Fallback for load_db_units' per-request unit cache when running outside a
# Flask request context (e.g. the session tick, which runs in a plain
# background Thread — flask.g raises RuntimeError there, silently bypassing
# the cache and re-querying the units collection on every nation).
_unit_cache_local = threading.local()

# Same fallback for _get_all_titles — see its own docstring.
_all_titles_thread_cache = threading.local()

# Same fallback for _get_cached_district_defs_by_key. Its docstring
# originally called this gap out as accepted ("still one query per distinct
# def_key per call, same as before this fix") on the assumption that was a
# modest cost — live measurement during the 2026-09-17 AI Decision Tick
# investigation found it was actually issuing 68,661 district_defs.find({})
# calls for a single 218-nation tick (~315/nation, ~34s of pure DB time even
# against a fast local mongod), since every tick runs entirely outside a
# Flask request context. Each tick spawns a fresh background Thread (see
# hex_map_helpers.py's _admin_tile_cache_local, the same pattern), so a
# thread-local cache here carries no stale-across-ticks risk.
_district_defs_thread_cache = threading.local()


def _build_nation_calc_cache(target):
    target_id = str(target.get("_id", ""))
    if not target_id:
        return {}

    pops = list(category_data["pops"]["database"].find({"nation": target_id}, {"race": 1, "culture": 1, "religion": 1, "slave": 1, "diseases": 1}))
    race_ids = list({pop.get("race", "") for pop in pops if pop.get("race")})

    race_object_ids = []
    for race_id in race_ids:
        try:
            race_object_ids.append(ObjectId(race_id))
        except Exception:
            continue

    bloodthirsty_races = set()
    if race_object_ids:
        races = category_data["races"]["database"].find(
            {"_id": {"$in": race_object_ids}},
            {"_id": 1, "negative_trait": 1}
        )
        for race in races:
            if race.get("negative_trait", "") == "Bloodthirsty":
                bloodthirsty_races.add(str(race.get("_id")))

    bloodthirsty_pop_count = 0
    for pop in pops:
        if pop.get("race", "") in bloodthirsty_races:
            bloodthirsty_pop_count += 1

    primary_culture_pop_count = 0
    primary_culture = target.get("primary_culture", "")
    if primary_culture:
        try:
            primary_culture_pop_count = category_data["pops"]["database"].count_documents(
                {"culture": primary_culture}
            )
        except Exception:
            pass
    
    primary_religion_pop_count = 0
    primary_religion = target.get("primary_religion", "")
    if primary_religion:
        try:
            primary_religion_pop_count = category_data["pops"]["database"].count_documents(
                {"religion": primary_religion}
            )
        except Exception:
            pass

    nation_id_str = str(target.get("_id", ""))

    foreign_culture_pop_count = 0
    if primary_culture and nation_id_str:
        try:
            foreign_culture_pop_count = category_data["pops"]["database"].count_documents(
                {"culture": primary_culture, "nation": {"$ne": nation_id_str}}
            )
        except Exception:
            pass

    foreign_religion_pop_count = 0
    if primary_religion and nation_id_str:
        try:
            foreign_religion_pop_count = category_data["pops"]["database"].count_documents(
                {"religion": primary_religion, "nation": {"$ne": nation_id_str}}
            )
        except Exception:
            pass

    # Domestic counterparts to primary_culture_pop_count/primary_religion_pop_count
    # above (which count worldwide) -- just this nation's own pops (already
    # fetched into `pops`) matching its own primary culture/religion.
    domestic_primary_culture_pop_count = sum(1 for pop in pops if primary_culture and pop.get("culture", "") == primary_culture)
    domestic_primary_religion_pop_count = sum(1 for pop in pops if primary_religion and pop.get("religion", "") == primary_religion)

    # A minority pop is one of THIS nation's own pops whose culture OR
    # religion differs from the nation's primary — counted once per pop
    # (not once per culture AND once per religion), unlike
    # foreign_culture_pop_count/foreign_religion_pop_count above (which
    # count OTHER nations' pops sharing this nation's primary identity) or
    # culture_count/religion_count below (which count distinct culture/
    # religion values present, not actual pop headcount).
    minority_pop_count = 0
    for pop in pops:
        if pop.get("culture", "") != primary_culture or pop.get("religion", "") != primary_religion:
            minority_pop_count += 1

    vassal_counts = {}
    if nation_id_str:
        try:
            for v in mongo.db.nations.find(
                {"overlord": nation_id_str},
                {"vassal_type": 1, "_id": 0},
            ):
                vt = v.get("vassal_type", "None")
                vassal_counts[vt] = vassal_counts.get(vt, 0) + 1
        except Exception:
            pass

    nation_name = target.get("name", "")

    # Load raw node tiles — admin-range filtering happens later in calculate_all_fields
    # once law_totals are available (needed for the nomadic multiplier check).
    node_tiles = []
    metropolis_bonus = 0
    _all_nation_tiles = {}
    if nation_name:
        for tile in mongo.db.hex_map_tiles.find(
            {"owner": nation_name},
            {"q": 1, "r": 1, "terrain": 1, "node": 1, "city": 1, "district": 1, "wonder": 1, "_id": 0}
        ):
            coord = (tile.get("q"), tile.get("r"))
            _all_nation_tiles[coord] = tile
            _node = tile.get("node") or {}
            rt = _node.get("resource_type") or _node.get("value") or _node.get("type")
            if rt and rt != "resource":
                node_tiles.append({
                    "q": coord[0], "r": coord[1], "rt": rt,
                    "has_building": bool(tile.get("city") or tile.get("district") or tile.get("wonder")),
                })

        from helpers.hex_map_helpers import axial_neighbors as _axial_neighbors
        _WATER_TERRAINS = {"shallow_water", "deep_water", "river"}

        # Collect neighbor coords for every metropolis that aren't already in _all_nation_tiles,
        # then fetch their terrain in one query so unowned water tiles count correctly.
        _metro_coords = [
            coord for coord, tile in _all_nation_tiles.items()
            if (tile.get("city") or {}).get("type") == "metropolis"
        ]
        _external_neighbor_coords = set()
        for coord in _metro_coords:
            for nq, nr in _axial_neighbors(coord[0], coord[1]):
                if (nq, nr) not in _all_nation_tiles:
                    _external_neighbor_coords.add((nq, nr))
        _external_tiles = {}
        if _external_neighbor_coords:
            _or_clauses = [{"q": q, "r": r} for q, r in _external_neighbor_coords]
            for et in mongo.db.hex_map_tiles.find(
                {"$or": _or_clauses},
                {"q": 1, "r": 1, "terrain": 1, "_id": 0}
            ):
                _external_tiles[(et["q"], et["r"])] = et

        for coord in _metro_coords:
            adj_count = 0
            for nq, nr in _axial_neighbors(coord[0], coord[1]):
                nb = _all_nation_tiles.get((nq, nr))
                if nb is not None:
                    if nb.get("city") or nb.get("district") or nb.get("wonder"):
                        adj_count += 1
                    elif nb.get("terrain", "") in _WATER_TERRAINS:
                        adj_count += 1
                else:
                    # Unowned neighbor — only water terrain counts
                    ext = _external_tiles.get((nq, nr))
                    if ext and ext.get("terrain", "") in _WATER_TERRAINS:
                        adj_count += 1
            if adj_count >= 6:
                metropolis_bonus += 3
            elif adj_count >= 4:
                metropolis_bonus += 2
            elif adj_count >= 2:
                metropolis_bonus += 1

    # Build a mapping of district._id → node resource_type from actual tile data.
    # The 'node' field stored on district entries in nations.districts is often
    # empty (not updated when tiles change), so synergy checks must use the
    # tile as the authoritative source.
    district_node_map = {}
    for tile in _all_nation_tiles.values():
        _node = tile.get("node") or {}
        rt = _node.get("resource_type") or _node.get("value") or _node.get("type")
        if not rt or rt == "resource":
            continue
        dist_ref = tile.get("district")
        if dist_ref and isinstance(dist_ref, dict):
            did = dist_ref.get("id") or dist_ref.get("def_key") or ""
            if did:
                district_node_map[did] = rt

    culture_count  = len({p.get("culture")  for p in pops if p.get("culture")})
    religion_count = len({p.get("religion") for p in pops if p.get("religion")})
    slave_count    = sum(1 for p in pops if p.get("slave"))

    # Pre-populate territory_node_counts from raw node_tiles so that scaling
    # methods (e.g. per_x_magic_nodes) called during collect_external_requirements
    # have real counts available. calculate_all_fields overwrites this with the
    # OOR-filtered version once law_totals are known.
    preliminary_node_counts = {}
    for _nt in node_tiles:
        rt = _nt["rt"]
        preliminary_node_counts[rt] = preliminary_node_counts.get(rt, 0) + 1

    highest_ruler_charisma = 0
    ruler_ids = []
    has_player_ruler = False
    char_schema = category_data.get("characters", {}).get("schema")
    if char_schema and target_id:
        for ruler in category_data["characters"]["database"].find(
            {"ruling_nation_org": target_id},
            {"name": 1, "modifiers": 1, "positive_titles": 1, "negative_titles": 1,
             "strengths": 1, "weaknesses": 1, "age_status": 1, "charisma_cap": 1, "player": 1},
        ):
            ruler_ids.append(str(ruler["_id"]))
            if ruler.get("player"):
                has_player_ruler = True
            calc_ruler = calculate_all_fields(ruler, char_schema, "character")
            cha = calc_ruler.get("charisma", 0)
            if cha > highest_ruler_charisma:
                highest_ruler_charisma = cha

    # Same two conditions routes/admin_tool_routes.py's _get_player_nation_ids
    # already used to tell AI-diagnostic tools which nations have a real
    # player: a ruling character with a linked player account, or this
    # nation's own "players" array (direct player attribution without a
    # ruling character). Computed here -- rather than kept as a manually-set
    # flag -- so it's always correct and so the game-wide "Player" sentinel
    # that used to live inside temperament (see temperament_tick) can be
    # removed entirely without losing this information.
    has_player = has_player_ruler or bool(target.get("players"))

    from helpers.disease_helpers import infection_counts_from_pops

    primary_race_name = ""
    try:
        _pr = category_data["races"]["database"].find_one(
            {"_id": ObjectId(str(target.get("primary_race", "")))}, {"name": 1}
        )
        primary_race_name = (_pr or {}).get("name", "")
    except Exception:
        pass

    return {
        "pops": pops,
        "pop_count": len(pops) - slave_count,
        "disease_infection_counts": infection_counts_from_pops(pops),
        "primary_race_name": primary_race_name,
        "bloodthirsty_pop_count": bloodthirsty_pop_count,
        "primary_culture_pop_count": primary_culture_pop_count,
        "primary_religion_pop_count": primary_religion_pop_count,
        "domestic_primary_culture_pop_count": domestic_primary_culture_pop_count,
        "domestic_primary_religion_pop_count": domestic_primary_religion_pop_count,
        "foreign_culture_pop_count": foreign_culture_pop_count,
        "foreign_religion_pop_count": foreign_religion_pop_count,
        "minority_pop_count": minority_pop_count,
        "vassal_counts": vassal_counts,
        "metropolis_bonus": metropolis_bonus,
        "culture_count": culture_count,
        "religion_count": religion_count,
        "slave_count": slave_count,
        "_node_tiles": node_tiles,
        "territory_node_counts": preliminary_node_counts,
        "highest_ruler_charisma": highest_ruler_charisma,
        "district_node_map": district_node_map,
        "ruler_ids": ruler_ids,
        "has_player": has_player,
    }

def calculate_all_fields(target, schema, target_data_type, return_breakdowns=False, instrumentation=None):
    local_timings = {}

    def record_timing(name, start_time):
        local_timings[name] = round((perf_counter() - start_time) * 1000, 2)

    calc_start = perf_counter()
    schema_properties = schema.get("properties", {})

    phase_start = perf_counter()
    if target_data_type == "nation":
        target["_calc_cache"] = _build_nation_calc_cache(target)
    record_timing("build_calc_cache_ms", phase_start)

    # Shared within this one calculate_all_fields call between
    # collect_external_requirements and _collect_external_labeled (reached
    # via _build_unit_tagged_sources below, or directly for "character")
    # — both walk the same external_calculation_requirements schema for
    # the same target, so this skips re-reading the same linked objects a
    # second time just to re-derive labels instead of totals. See
    # _memo_linked_find.
    _link_cache = {}

    phase_start = perf_counter()
    external_modifiers = collect_external_requirements(target, schema, target_data_type, _link_cache=_link_cache)
    record_timing("collect_external_requirements_ms", phase_start)

    phase_start = perf_counter()
    external_modifiers_total = sum_external_modifier_totals(external_modifiers)
    if target_data_type in ("nation", "nation_jobs"):
        prosperity_mods = collect_prosperity_modifiers(target)
        for k, v in prosperity_mods.items():
            external_modifiers_total[k] = external_modifiers_total.get(k, 0) + v
        flaming_ravager_mods = collect_flaming_ravager_modifiers(target)
        for k, v in flaming_ravager_mods.items():
            external_modifiers_total[k] = external_modifiers_total.get(k, 0) + v
    record_timing("sum_external_modifiers_ms", phase_start)

    phase_start = perf_counter()
    modifiers = collect_modifiers(target, target_data_type)
    modifier_totals = sum_modifier_totals(modifiers, target)
    record_timing("collect_and_sum_modifiers_ms", phase_start)

    phase_start = perf_counter()
    laws = collect_laws(target, schema)
    law_totals = sum_law_totals(laws)
    # Process _modifiers (scaling modifier lists) from law values — skipped by sum_law_totals.
    # A scoped entry only self-applies here (folds into THIS target's own
    # law_totals) when its scope actually resolves DIRECTLY to the entity
    # currently being calculated (target_data_type) — e.g. nation_self on a
    # nation's own law, or character_self on a character's own law. A scope
    # that forwards to a DIFFERENT linked entity (forward_link/reverse_link/
    # chain — e.g. character_ruling_nation, nation_ruling_characters) must
    # NOT self-apply here regardless of what its target_type happens to be;
    # that redirection is handled by the target entity's own
    # external_calculation_requirements lookup instead. The old check only
    # ever compared target_type against the literal string "nation" (a
    # relic from when only nations used this mechanism), so a character's
    # own law entry scoped character_ruling_nation (target_type "nation")
    # incorrectly passed and applied to the CHARACTER itself instead of the
    # nation it rules — e.g. the built-in Quartermaster subtype's
    # progress_slots bonus. An unrecognized/typo'd scope key still fails
    # open (kept) exactly as before, so it can't silently disable an
    # existing self-effect that happened to rely on that fallback.
    _law_scope_defs = json_data.get("scope_definitions", {})
    _law_scaled = []
    for _law in laws:
        for _m in _law.get("_modifiers", []):
            _scope = _m.get("scope", "")
            if _scope:
                _scope_def = _law_scope_defs.get(_scope)
                if _scope_def is not None:
                    _resolves_direct_to_self = (
                        _scope_def.get("resolution", {}).get("type") == "direct"
                        and _scope_def.get("target_type", "") == target_data_type
                    )
                    if not _resolves_direct_to_self:
                        continue
            _law_scaled.append(_m)
    if _law_scaled:
        for _k, _v in sum_modifier_totals(_law_scaled, target).items():
            law_totals[_k] = law_totals.get(_k, 0) + _v
    record_timing("collect_and_sum_laws_ms", phase_start)

    phase_start = perf_counter()
    district_details = {}
    districts = []
    if target_data_type == "nation":
        district_details = calculate_district_details(target, schema_properties, modifier_totals, law_totals, external_modifiers_total)
        districts = collect_nation_districts(target, law_totals)
    elif target_data_type == "nation_jobs":
        district_details = calculate_district_details(target, schema_properties, modifier_totals, law_totals, external_modifiers_total)
        districts = collect_nation_districts(target, law_totals)
    elif target_data_type == "merchant":
        district_details = json_data["merchant_production_districts"]
        district_details.update(json_data["merchant_specialty_districts"])
        district_details.update(json_data["merchant_luxury_districts"])
        districts = collect_merchant_districts(target, district_details)
    elif target_data_type == "mercenary":
        district_details = json_data["mercenary_districts"]
        districts = collect_mercenary_districts(target, district_details)
    district_totals = sum_district_totals(districts)
    # Add DB-driven nation district contributions (def_key districts from district_defs collection).
    # Store the SourceContribution objects so _build_unit_tagged_sources can reuse them
    # instead of recomputing (avoids scaling/target mismatches between the two paths).
    _district_contributions = []
    _ruler_law_contributions = []
    if target_data_type in ("nation", "nation_jobs"):
        from calculations.source_adapters import DistrictAdapter as _DA, LawAdapter as _LA
        _district_contributions = _DA.collect(target, schema, modifier_totals, law_totals, external_modifiers_total)
        for _dc in _district_contributions:
            for _k, _v in _dc.modifiers.items():
                district_totals[_k] = district_totals.get(_k, 0) + _v

        # Ruling characters' own law/subtype modifiers scoped character_ruling_nation
        # (e.g. the built-in Quartermaster subtype's +1 progress_slots) — the
        # mirror of the character branch's LawAdapter.collect_for_character
        # below, which pulls a NATION's law modifiers into its ruling
        # characters. See LawAdapter.collect_for_nation's docstring for why
        # nothing else reaches this.
        _ruler_law_contributions = _LA.collect_for_nation(target)
        for _rc in _ruler_law_contributions:
            for _k, _v in _rc.modifiers.items():
                district_totals[_k] = district_totals.get(_k, 0) + _v

    record_timing("district_calculations_ms", phase_start)

    city_totals = {}
    city_schema_totals = {}
    tech_totals = {}
    loose_node_totals = {}
    territory_terrain_totals = {}
    job_details = {}
    job_totals = {}
    disease_totals = {}
    land_unit_details = {}
    naval_unit_details = {}
    support_unit_details = {}
    unit_totals = {}
    prestige_modifiers = {}
    title_modifiers = {}
    nation_tagged_sources = None
    character_tagged_sources = None

    phase_start = perf_counter()
    if target_data_type == "nation":
        _sub = perf_counter()
        cities = collect_cities(target)
        city_totals = sum_city_totals(cities)
        city_schema_totals = sum_modifier_totals(collect_city_schema_modifiers(target), target)
        record_timing("ts_cities_ms", _sub)

        _sub = perf_counter()
        technologies = _normalize_technologies(target.get("technologies"))
        tech_totals = sum_tech_totals(technologies)
        record_timing("ts_tech_ms", _sub)

        loose_node_totals = {}  # old nodes-field system retired; tile-based nodes handle production

        # Build tagged sources NOW, before OOR filtering overwrites territory_node_counts,
        # so that scaling modifiers in the tooltip use the same preliminary counts as
        # collect_external_requirements (line 120) did for the actual calculation.
        _sub = perf_counter()
        nation_tagged_sources = _build_unit_tagged_sources(target, schema, district_details, _district_contributions, law_totals, _link_cache=_link_cache)
        for _rc in _ruler_law_contributions:
            nation_tagged_sources.append({"label": f"Ruling Character Law: {_rc.label}", "modifiers": dict(_rc.modifiers)})
        record_timing("ts_tagged_sources_ms", _sub)

        _sub = perf_counter()
        all_terrain_rules = _collect_all_terrain_rules(target)
        proximity_rules = _collect_all_proximity_rules(target)
        record_timing("ts_terrain_rules_ms", _sub)

        # Compute admin range now that law_totals is available for nomadic detection.
        _sub = perf_counter()
        _is_nomadic = law_totals.get("nomadic", 0) > 0
        target["is_nomadic"] = _is_nomadic
        _admin_val = target.get("administration", 1) or 1
        from helpers.hex_map_helpers import compute_admin_range_out_of_range as _compute_oor
        _nation_name = target.get("name", "")
        out_of_range = _compute_oor(_nation_name, _admin_val, nomadic=_is_nomadic) if _nation_name else set()
        record_timing("ts_admin_range_ms", _sub)

        # Filter cached node tiles by admin range and populate counts for node correction below.
        _node_tiles = (target.get("_calc_cache") or {}).get("_node_tiles", [])
        _oor_set = out_of_range
        territory_node_counts = {}
        active_node_counts = {}
        for _nt in _node_tiles:
            _coord = (_nt["q"], _nt["r"])
            if _coord in _oor_set:
                continue
            _res = _nt["rt"]
            territory_node_counts[_res] = territory_node_counts.get(_res, 0) + 1
            # Luxury nodes now follow the same rule as every other resource:
            # active only with a building on the tile, or unconditionally for
            # nomadic nations (handled separately below via _is_nomadic).
            if _nt.get("has_building"):
                active_node_counts[_res] = active_node_counts.get(_res, 0) + 1
        _cache = target.setdefault("_calc_cache", {})
        _cache["out_of_range_tiles"] = out_of_range
        _cache["territory_node_counts"] = territory_node_counts
        _cache["active_node_counts"] = active_node_counts

        _sub = perf_counter()
        if proximity_rules or out_of_range:
            effective_territory_types = apply_proximity_terrain_overrides(target, proximity_rules, out_of_range)
        else:
            effective_territory_types = target.get("territory_types", {})
        # Store for use in breakdown tooltips (same data as the calculation)
        target["_calc_cache"]["effective_territory_types"] = effective_territory_types
        # ignore_terrain is the "disable all terrain-tile production" switch —
        # the terrain equivalent of compute_resource_production's ignore_nodes
        # skip_nodes gate for resource nodes. Territory-terrain production
        # (base per-tile conversion, swap_resource, multiplier, extra_resource
        # rules, and the Flaming Ravager hazardous-terrain magic bonus) must be
        # discarded wholesale here — not just its base term — otherwise a
        # multiplier/extra_resource modifier would still leak production
        # through even with the switch on. Checked across every totals dict
        # already summed by this point (direct/law/district/tech/city/external
        # modifiers), since the switch can be granted via any of those
        # sources, not just a direct nation modifier.
        _ignore_terrain_production = sum(
            d.get("ignore_terrain", 0) for d in (
                modifier_totals, law_totals, district_totals, external_modifiers_total,
                tech_totals, city_totals, city_schema_totals,
            )
        ) >= 1
        if _ignore_terrain_production:
            territory_terrain_totals = {}
        else:
            territory_terrain_totals = collect_territory_terrain(effective_territory_types, all_terrain_rules)
            for _k, _v in collect_flaming_ravager_terrain_modifiers(target, effective_territory_types).items():
                territory_terrain_totals[_k] = territory_terrain_totals.get(_k, 0) + _v
        record_timing("ts_territory_terrain_ms", _sub)

        _sub = perf_counter()
        jobs_assigned = collect_jobs_assigned(target)
        job_details = calculate_job_details(target, modifier_totals, district_totals, tech_totals, city_totals, law_totals, external_modifiers_total)
        # Virtual forced disease jobs: injected from live disease docs so that
        # disease edits propagate without touching nation["jobs"] (never mutate
        # the stored jobs dict — merge into a copy).
        from helpers.disease_helpers import collect_disease_effects
        disease_job_details, disease_jobs_assigned, disease_totals = collect_disease_effects(target)
        if disease_job_details:
            job_details.update(disease_job_details)
            jobs_assigned = dict(jobs_assigned)
            jobs_assigned.update(disease_jobs_assigned)
        # Undead-horde nations (primary race Ravenous+Mindless): every pop is
        # forced onto a single synthetic job, REPLACING (not merging with)
        # whatever jobs would otherwise be assigned.
        from helpers.undead_horde_helpers import collect_undead_horde_job
        horde_job_details, horde_jobs_assigned = collect_undead_horde_job(target)
        if horde_job_details:
            job_details = horde_job_details
            jobs_assigned = horde_jobs_assigned
        job_totals = sum_job_totals(target, jobs_assigned, job_details)
        record_timing("ts_jobs_ms", _sub)

        _sub = perf_counter()
        land_units_assigned = collect_land_units_assigned(target)
        land_unit_details = calculate_unit_details(target, "land", modifier_totals, district_totals, tech_totals, city_totals, law_totals, external_modifiers_total, schema, district_details, nation_tagged_sources)
        record_timing("ts_land_units_ms", _sub)

        _sub = perf_counter()
        naval_units_assigned = collect_naval_units_assigned(target)
        naval_unit_details = calculate_unit_details(target, "naval", modifier_totals, district_totals, tech_totals, city_totals, law_totals, external_modifiers_total, schema, district_details, nation_tagged_sources)
        record_timing("ts_naval_units_ms", _sub)

        _sub = perf_counter()
        support_units_assigned = collect_support_units_assigned(target)
        support_unit_details = calculate_unit_details(target, "support", modifier_totals, district_totals, tech_totals, city_totals, law_totals, external_modifiers_total, schema, district_details, nation_tagged_sources)
        record_timing("ts_support_units_ms", _sub)

        unit_totals = sum_all_unit_totals(land_units_assigned, land_unit_details, naval_units_assigned, naval_unit_details, support_units_assigned, support_unit_details)

        prestige_modifiers = {}
        if target.get("empire", False):
            prestige_modifiers = calculate_prestige_modifiers(target, schema_properties)
    elif target_data_type == "nation_jobs":
        job_details = calculate_job_details(target, modifier_totals, district_totals, tech_totals, city_totals, law_totals, external_modifiers_total)
        # Show forced disease jobs (read-only) on the jobs edit page too.
        from helpers.disease_helpers import collect_disease_effects
        disease_job_details, _, _ = collect_disease_effects(target)
        if disease_job_details:
            job_details.update(disease_job_details)
        # Undead-horde nations: show the forced job (read-only) here too,
        # replacing the normal job list entirely.
        from helpers.undead_horde_helpers import collect_undead_horde_job
        horde_job_details, _ = collect_undead_horde_job(target)
        if horde_job_details:
            job_details = horde_job_details
    elif target_data_type == "character":
        positive_title_modifiers = calculate_title_modifiers(target.get("positive_titles", []), target_data_type, schema_properties)
        negative_title_modifiers = calculate_title_modifiers(target.get("negative_titles", []), target_data_type, schema_properties)
        title_modifiers = positive_title_modifiers.copy()
        for key, value in negative_title_modifiers.items():
            title_modifiers[key] = title_modifiers.get(key, 0) + value

        # Build one labeled tagged source per contributor (custom modifiers,
        # each title, each equipped artifact, race traits, ruled-nation
        # districts/laws, ...) instead of the single merged dict every other
        # non-nation target type falls back to in compute_nation_breakdowns —
        # this is what lets e.g. two artifacts that each grant +1 cunning show
        # as two separate tooltip lines instead of one merged "+2" line.
        from calculations.source_adapters import ModifierAdapter as _ModifierAdapter, TitleAdapter as _TitleAdapter, DistrictAdapter as _DistrictAdapter, LawAdapter as _LawAdapter
        character_tagged_sources = []
        for _mc in _ModifierAdapter.collect(target, target_data_type="character"):
            character_tagged_sources.append({"label": f"Modifier: {_mc.label}", "modifiers": dict(_mc.modifiers)})
        for _tc in _TitleAdapter.collect(target, "character", schema_properties):
            character_tagged_sources.append({"label": f"Title: {_tc.label}", "modifiers": dict(_tc.modifiers)})

        # District and law modifiers scoped to ruling characters — feed both
        # the flat totals used for the actual calculation, and individually
        # labeled tagged entries used for the breakdown tooltip.
        for _contrib in _DistrictAdapter.collect_for_character(target):
            for _k, _v in _contrib.modifiers.items():
                district_totals[_k] = district_totals.get(_k, 0) + _v
            character_tagged_sources.append({"label": f"Ruled Nation District: {_contrib.label}", "modifiers": dict(_contrib.modifiers)})
        for _contrib in _LawAdapter.collect_for_character(target):
            for _k, _v in _contrib.modifiers.items():
                district_totals[_k] = district_totals.get(_k, 0) + _v
            character_tagged_sources.append({"label": f"Ruled Nation Law: {_contrib.label}", "modifiers": dict(_contrib.modifiers)})

        # Race traits, religion, equipped artifacts (each listed individually),
        # region, and ruler bonuses from the ruled nation.
        character_tagged_sources.extend(_collect_external_labeled(target, schema, "character", _link_cache=_link_cache))
    elif target_data_type == "market":
        primary_resource = target.get("primary_resource", "")
        secondary_resource_one = target.get("secondary_resource_one", "")
        secondary_resource_two = target.get("secondary_resource_two", "")
        law_totals[primary_resource + "_production"] = law_totals.get("primary_resource_production", 0)
        law_totals[secondary_resource_one + "_production"] = law_totals.get("secondary_resource_production", 0)
        law_totals[secondary_resource_two + "_production"] = law_totals.get("secondary_resource_production", 0)
    record_timing("target_specific_calculations_ms", phase_start)

    attributes_to_precalculate = ["administration", "effective_territory", "current_territory", "route_capacity", "effective_pop_capacity", "pop_count", "land_unit_capacity"]

    phase_start = perf_counter()
    overall_total_modifiers = {}
    _karma_sources = [
        ("external",   external_modifiers_total),
        ("modifiers",  modifier_totals),
        ("districts",  district_totals),
        ("diseases",   disease_totals),
        ("tech",       tech_totals),
        ("loose_nodes",loose_node_totals),
        ("terrain",    territory_terrain_totals),
        ("cities",     city_totals),
        ("city_mods",  city_schema_totals),
        ("laws",       law_totals),
        ("jobs",       job_totals),
        ("units",      unit_totals),
        ("prestige",   prestige_modifiers),
        ("titles",     title_modifiers),
    ]
    for _label, d in _karma_sources:
        for key, value in d.items():
            overall_total_modifiers[key] = overall_total_modifiers.get(key, 0) + value
    calculated_values = {"district_details": district_details, "job_details": job_details, "land_unit_details": land_unit_details, "naval_unit_details": naval_unit_details, "support_unit_details": support_unit_details}

    # Expose the requirement-filtered details dicts on target itself (not just
    # calculated_values) so compute_working_pop_count/compute_unit_count below
    # can tell which jobs/units currently meet their requirements (e.g. still
    # have the district they need) and exclude the rest from the count fields,
    # the same way sum_job_totals/sum_unit_totals already exclude them from
    # resource production/upkeep.
    if target_data_type in ("nation", "nation_jobs"):
        target["job_details"] = job_details
    if target_data_type == "nation":
        target["land_unit_details"] = land_unit_details
        target["naval_unit_details"] = naval_unit_details
        target["support_unit_details"] = support_unit_details

    # Correct {resource}_nodes counts using tile-based truth.
    # Multiple buildings on one tile still activate its node only once. For
    # nomadic nations every territory node tile is automatically active.
    _cache = target.get("_calc_cache") or {}
    _territory_node_counts = _cache.get("territory_node_counts", {})
    if _territory_node_counts:
        _active_node_counts = _cache.get("active_node_counts", {})
        _is_nomadic = law_totals.get("nomadic", 0) > 0
        for _res, _territory_count in _territory_node_counts.items():
            _key = _res + "_nodes"
            _current = overall_total_modifiers.get(_key, 0)
            if _is_nomadic:
                _corrected = _territory_count
            else:
                _corrected = _active_node_counts.get(_res, 0)
            if _corrected != _current:
                overall_total_modifiers[_key] = _corrected

    record_timing("build_overall_modifiers_ms", phase_start)
    
    phase_start = perf_counter()
    for field in attributes_to_precalculate:
        base_value = schema_properties.get(field, {}).get("base_value", 0)
        calculated_values[field] = compute_field(
            field, target, base_value, schema_properties.get(field, {}),
            overall_total_modifiers
        )
        target[field] = calculated_values[field]
    record_timing("precalculate_core_fields_ms", phase_start)

    phase_start = perf_counter()
    effective_territory_modifiers = calculate_effective_territory_modifiers(target, schema_properties)

    route_capacity_modifiers = calculate_route_capacity_modifiers(target)

    effective_pop_capacity_modifiers = calculate_effective_pop_capacity_modifiers(target)

    for d in [effective_territory_modifiers, route_capacity_modifiers, effective_pop_capacity_modifiers]:
        for key, value in d.items():
            overall_total_modifiers[key] = overall_total_modifiers.get(key, 0) + value

    overall_total_modifiers = parse_meta_modifiers(target, overall_total_modifiers)

    if target_data_type == "nation" and target.get("infamy", 0) >= 50:
        overall_total_modifiers["defensive_pact_slots"] = overall_total_modifiers.get("defensive_pact_slots", 0) - 1
        overall_total_modifiers["military_alliance_slots"] = overall_total_modifiers.get("military_alliance_slots", 0) - 1

    if target_data_type == "nation":
        _apply_vassal_tribute_modifiers(target, overall_total_modifiers)

        # Persist per-category tech cost modifiers (e.g. military_technology_cost_modifier)
        # so tech cost consumers can apply them — these keys are dynamic and not schema fields.
        _tc_suffix = "_technology_cost_modifier"
        _tc_cat_mods = {
            k[:-len(_tc_suffix)]: v
            for k, v in overall_total_modifiers.items()
            if k.endswith(_tc_suffix) and v
        }
        calculated_values["technology_category_cost_modifiers"] = _tc_cat_mods
        target["technology_category_cost_modifiers"] = _tc_cat_mods

        # Same for district and city cost reductions.
        _cost_reductions = collect_build_cost_reductions(overall_total_modifiers)
        calculated_values["build_cost_reductions"] = _cost_reductions
        target["build_cost_reductions"] = _cost_reductions

    record_timing("capacity_and_meta_modifiers_ms", phase_start)

    phase_start = perf_counter()
    for field, field_schema in schema_properties.items():
        if isinstance(field_schema, dict) and field_schema.get("calculated") and field not in calculated_values.keys():
            base_value = field_schema.get("base_value", 0)
            calculated_values[field] = compute_field(
                field, target, base_value, field_schema,
                overall_total_modifiers
            )
            target[field] = calculated_values[field]
    record_timing("calculate_remaining_fields_ms", phase_start)

    if target_data_type == "nation":
        # compute_working_pop_count only reads target["jobs"] (the raw, persisted
        # assignment dict), so it never sees the disease-forced virtual jobs
        # merged into the local jobs_assigned copy above. Override with the
        # disease-inclusive total so the "Working Pops" summary matches the
        # jobs table, which already lists disease-forced rows. Exclude jobs
        # that no longer meet their requirements (e.g. the district they
        # need was dismantled) — job_details only contains jobs that still
        # qualify, same filter sum_job_totals uses for production/upkeep.
        _working_pop_count = sum(count for job, count in jobs_assigned.items() if job in job_details)
        calculated_values["working_pop_count"] = _working_pop_count
        target["working_pop_count"] = _working_pop_count

    if target_data_type == "market":
        # compute_resource_production and compute_market_resource_storage_capacity
        # only iterate json_data general/unique resources. Market primary/secondary
        # resources that fall outside those lists (e.g. bronze) are never included.
        # Inject them here — but only for resources NOT already covered by the
        # standard compute, to avoid double-counting.
        _std_resources = {
            r["key"]
            for r in json_data.get("general_resources", []) + json_data.get("unique_resources", [])
        }
        _market_resources = [
            r for r in [
                target.get("primary_resource", ""),
                target.get("secondary_resource_one", ""),
                target.get("secondary_resource_two", ""),
            ] if r and r not in _std_resources
        ]
        if _market_resources:
            _rp  = dict(calculated_values.get("resource_production", {}) or {})
            _cap = dict(calculated_values.get("market_resource_capacity", {}) or {})
            _storage = overall_total_modifiers.get("resource_storage_capacity", 0)
            for _mr in _market_resources:
                _prod = overall_total_modifiers.get(_mr + "_production", 0)
                _rp[_mr]  = _rp.get(_mr, 0) + _prod
                if _storage and _mr not in _cap:
                    _cap[_mr] = _storage
            calculated_values["resource_production"]      = _rp
            calculated_values["market_resource_capacity"] = _cap
            target["resource_production"]      = _rp
            target["market_resource_capacity"] = _cap

    if target_data_type == "merchant":
        # Some resources (e.g. Research) are nation-only and must never be
        # producible/storable by a merchant company, regardless of what a
        # generic modifier (titles, districts, etc.) grants. Zero them out
        # here as a structural backstop rather than trusting every modifier
        # source to know which resources merchants are allowed to touch.
        _ineligible = {
            r["key"]
            for r in json_data.get("general_resources", []) + json_data.get("unique_resources", [])
            if r.get("merchant_ineligible")
        }
        if _ineligible:
            for _field in ("resource_production", "resource_capacity"):
                _d = dict(calculated_values.get(_field, {}) or {})
                for _key in _ineligible:
                    if _key in _d:
                        _d[_key] = 0
                calculated_values[_field] = _d
                target[_field] = _d

    if target_data_type == "nation":
        _pfc = calculated_values.get("pop_flee_chance", 0)
        _pfc_clamped = max(0.0, min(1.0, _pfc))
        calculated_values["pop_flee_chance"] = _pfc_clamped
        target["pop_flee_chance"] = _pfc_clamped

    # Calculate progress per session for progress quests
    phase_start = perf_counter()
    if "progress_quests" in target:
        target["progress_quests"] = compute_field(
            "progress_quests", target, 0, {},
            overall_total_modifiers
        )
        calculated_values["progress_quests"] = target["progress_quests"]
    if "shared_quests" in target:
        target["shared_quests"] = compute_field(
            "shared_quests", target, 0, {},
            overall_total_modifiers
        )
        calculated_values["shared_quests"] = target["shared_quests"]
    record_timing("progress_quest_calc_ms", phase_start)
        
    phase_start = perf_counter()
    if target_data_type == "nation":
        food_consumption_per_pop = 1 + overall_total_modifiers.get("food_consumption_per_pop", 0)
        food_consumption = calculated_values.get("pop_count", 0) * food_consumption_per_pop
        if food_consumption_per_pop < 1:
            food_consumption = math.ceil(food_consumption)
        else:
            food_consumption = math.floor(food_consumption)
        food_consumption += overall_total_modifiers.get("food_consumption", 0)

        excess_food = calculated_values.get("resource_excess", {}).get("food", 0) + target.get("resource_storage", {}).get("food", 0)

        if excess_food < -food_consumption / 2:
            # Nation is Starving (producing/storing < 50% of consumption)
            overall_total_modifiers["land_attack"]  = overall_total_modifiers.get("land_attack",  0) - 2
            overall_total_modifiers["land_defense"] = overall_total_modifiers.get("land_defense", 0) - 2
            overall_total_modifiers["naval_attack"]  = overall_total_modifiers.get("naval_attack",  0) - 2
            overall_total_modifiers["naval_defense"] = overall_total_modifiers.get("naval_defense", 0) - 2
            modifier_totals["stability_loss_chance"] = modifier_totals.get("stability_loss_chance", 0) + 0.50
            # Zero out all non-food job production; large offset restores food jobs
            modifier_totals["job_resource_production"]         = modifier_totals.get("job_resource_production", 0) - 100
            modifier_totals["minimum_job_resource_production"] = -100
            modifier_totals["hunter_food_production"]          = modifier_totals.get("hunter_food_production",  0) + 100
            modifier_totals["farmer_food_production"]          = modifier_totals.get("farmer_food_production",  0) + 100
            modifier_totals["fisherman_food_production"]       = modifier_totals.get("fisherman_food_production", 0) + 100

        elif excess_food < 0:
            # Nation is Underfed (producing/storing 50–99% of consumption)
            overall_total_modifiers["land_attack"]  = overall_total_modifiers.get("land_attack",  0) - 1
            overall_total_modifiers["land_defense"] = overall_total_modifiers.get("land_defense", 0) - 1
            overall_total_modifiers["naval_attack"]  = overall_total_modifiers.get("naval_attack",  0) - 1
            overall_total_modifiers["naval_defense"] = overall_total_modifiers.get("naval_defense", 0) - 1
            modifier_totals["stability_loss_chance"] = modifier_totals.get("stability_loss_chance", 0) + 0.25
            # Reduce non-food yields by 1 (minimum 1 preserved by natural floor)
            modifier_totals["job_resource_production"] = modifier_totals.get("job_resource_production", 0) - 1
            modifier_totals["hunter_food_production"]  = modifier_totals.get("hunter_food_production",  0) + 1
            modifier_totals["farmer_food_production"]  = modifier_totals.get("farmer_food_production",  0) + 1
            modifier_totals["fisherman_food_production"] = modifier_totals.get("fisherman_food_production", 0) + 1

        if excess_food < 0:
            job_details = calculate_job_details(target, modifier_totals, district_totals, tech_totals, city_totals, law_totals, external_modifiers_total)
            if disease_job_details:
                job_details.update(disease_job_details)
            job_totals = sum_job_totals(target, jobs_assigned, job_details)
            calculated_values["job_details"] = job_details

            overall_total_modifiers = {}

            for d in [external_modifiers_total, modifier_totals, district_totals, tech_totals, loose_node_totals, territory_terrain_totals, city_totals, city_schema_totals, law_totals, job_totals, unit_totals, prestige_modifiers, title_modifiers]:
                for key, value in d.items():
                    overall_total_modifiers[key] = overall_total_modifiers.get(key, 0) + value

            for d in [effective_territory_modifiers, route_capacity_modifiers, effective_pop_capacity_modifiers]:
                for key, value in d.items():
                    overall_total_modifiers[key] = overall_total_modifiers.get(key, 0) + value

            # Re-apply all direct modifications to overall_total_modifiers that
            # were lost when it was reset to {} above.

            # Node count corrections from tile data
            _re_cache = target.get("_calc_cache") or {}
            _re_territory = _re_cache.get("territory_node_counts", {})
            _re_active = _re_cache.get("active_node_counts", {})
            _re_nomadic = law_totals.get("nomadic", 0) > 0
            for _res, _tcount in _re_territory.items():
                _key = _res + "_nodes"
                overall_total_modifiers[_key] = _tcount if _re_nomadic else _re_active.get(_res, 0)

            overall_total_modifiers = parse_meta_modifiers(target, overall_total_modifiers)

            if target.get("infamy", 0) >= 50:
                overall_total_modifiers["defensive_pact_slots"] = overall_total_modifiers.get("defensive_pact_slots", 0) - 1
                overall_total_modifiers["military_alliance_slots"] = overall_total_modifiers.get("military_alliance_slots", 0) - 1

            _apply_vassal_tribute_modifiers(target, overall_total_modifiers)

            calculated_values["stability_loss_chance"] = compute_field(
                "stability_loss_chance", target, schema_properties.get("stability_loss_chance", {}).get("base_value", 0), schema_properties.get("stability_loss_chance", {}),
                overall_total_modifiers
            )
            calculated_values["resource_production"] = compute_field(
                "resource_production", target, schema_properties.get("resource_production", {}).get("base_value", 0), schema_properties.get("resource_production", {}),
                overall_total_modifiers
            )
            target["resource_production"] = calculated_values["resource_production"]
            calculated_values["resource_excess"] = compute_field(
                "resource_excess", target, schema_properties.get("resource_excess", {}).get("base_value", 0), schema_properties.get("resource_excess", {}),
                overall_total_modifiers
            )
            calculated_values["land_attack"] = compute_field(
                "land_attack", target, schema_properties.get("land_attack", {}).get("base_value", 0), schema_properties.get("land_attack", {}),
                overall_total_modifiers
            )
            calculated_values["land_defense"] = compute_field(
                "land_defense", target, schema_properties.get("land_defense", {}).get("base_value", 0), schema_properties.get("land_defense", {}),
                overall_total_modifiers
            )
            calculated_values["naval_attack"] = compute_field(
                "naval_attack", target, schema_properties.get("naval_attack", {}).get("base_value", 0), schema_properties.get("naval_attack", {}),
                overall_total_modifiers
            )
            calculated_values["naval_defense"] = compute_field(
                "naval_defense", target, schema_properties.get("naval_defense", {}).get("base_value", 0), schema_properties.get("naval_defense", {}),
                overall_total_modifiers
            )

        else:
            #Nation is Sated
            pass
    record_timing("food_state_adjustments_ms", phase_start)

    if target_data_type == "nation":
        _etypes = (target.get("_calc_cache") or {}).get("effective_territory_types")
        if _etypes is not None:
            calculated_values["effective_territory_types"] = _etypes
        calculated_values["has_player"] = bool((target.get("_calc_cache") or {}).get("has_player"))

        # Must run after resource_excess (net production) is finalized above —
        # karma is based on projected post-tick storage, not current storage.
        calculate_karma_from_negative_stockpiles(target, overall_total_modifiers, calculated_values, schema_properties)

    phase_start = perf_counter()
    if return_breakdowns:
        component_sources = {
            "base": {},
            "modifiers": modifier_totals,
            "districts": district_totals,
            "cities": city_totals if target_data_type == "nation" else {},
            "laws": law_totals,
            "tech": tech_totals if target_data_type == "nation" else {},
            "jobs": job_totals if target_data_type == "nation" else {},
            "units": unit_totals if target_data_type == "nation" else {},
            "terrain": territory_terrain_totals if target_data_type == "nation" else {},
            "loose_nodes": loose_node_totals if target_data_type == "nation" else {},
            "external": external_modifiers_total,
            "prestige": prestige_modifiers if target_data_type == "nation" else {},
            "titles": title_modifiers,
        }
        breakdowns = compute_nation_breakdowns(
            target,
            schema_properties,
            component_sources,
            overall_total_modifiers,
            calculated_values,
            nation_tagged_sources if target_data_type == "nation"
            else character_tagged_sources if target_data_type == "character"
            else None,
            target_data_type=target_data_type,
        )
        record_timing("compute_breakdowns_ms", phase_start)
        local_timings["total_calculate_all_fields_ms"] = round((perf_counter() - calc_start) * 1000, 2)
        if instrumentation is not None:
            instrumentation.update(local_timings)
        target.pop("_calc_cache", None)
        return calculated_values, breakdowns

    record_timing("compute_breakdowns_ms", phase_start)
    local_timings["total_calculate_all_fields_ms"] = round((perf_counter() - calc_start) * 1000, 2)
    if instrumentation is not None:
        instrumentation.update(local_timings)

    target.pop("_calc_cache", None)
    return calculated_values

def _select_prestige_tier(tiers, prestige):
    """tiers is sorted ascending by min_prestige. The first and last tiers
    are open-ended — prestige below the first tier's max still gets the
    first tier (e.g. a collapsed empire well below 1 prestige), and
    anything at/above the last tier's min gets the last tier regardless of
    any theoretical upper bound — matching the original hardcoded
    `prestige > 90` / final `else` chain this replaced."""
    for tier in tiers[:-1]:
        if prestige <= tier["max_prestige"]:
            return tier
    return tiers[-1]


def calculate_prestige_modifiers(target, schema_properties):
    """Reads the tier table from json-data/prestige_tiers.json — see that
    file to rebalance karma/stability/strength/pop-capacity/territory by
    prestige range without touching this function.

    Note: each tier also carries a "build_cost_reduction_pct" value (the
    design calls for reducing district/city/wall/wonder costs at high
    prestige), but nothing in the codebase currently applies a cost
    modifier to any of those build costs at all — they're deducted as flat,
    unmodified amounts in several different route handlers. That value is
    intentionally NOT turned into a modifier key here: doing so would
    silently look like a working effect (visible in a nation's modifier
    breakdown) while doing nothing, exactly the same dead-modifier bug
    already found and fixed elsewhere (district_session_count,
    hunter_food_production_from_dock_or_farm). Wiring it up for real means
    auditing every build/purchase call site, which is its own task.
    """
    prestige = int(target.get("prestige", 50))
    gov_type = target.get("government_type", "Unknown")
    nomadic = schema_properties.get("government_type", {}).get("laws", {}).get(gov_type, {}).get("nomadic", 0)

    tiers = json_data.get("prestige_tiers", [])
    if not tiers:
        return {}
    tier = _select_prestige_tier(tiers, prestige)

    prestige_modifiers = {}
    if tier.get("karma"):
        prestige_modifiers["karma"] = tier["karma"]
    if tier.get("stability_gain_chance"):
        prestige_modifiers["stability_gain_chance"] = tier["stability_gain_chance"]
    if tier.get("stability_loss_chance"):
        prestige_modifiers["stability_loss_chance"] = tier["stability_loss_chance"]
    if tier.get("strength"):
        prestige_modifiers["strength"] = tier["strength"]
    if tier.get("effective_pop_capacity"):
        prestige_modifiers["effective_pop_capacity"] = tier["effective_pop_capacity"]

    territory = tier.get("effective_territory_nomadic") if nomadic > 0 else tier.get("effective_territory")
    if territory:
        prestige_modifiers["effective_territory"] = territory

    return prestige_modifiers

def collect_modifiers(target, target_data_type=None):
    modifiers = target.get("modifiers", [])
    if not target_data_type:
        return modifiers
    scope_defs = json_data.get("scope_definitions", {})
    def _keep(m):
        scope = m.get("scope", "")
        if not scope:
            return True
        scope_def = scope_defs.get(scope)
        if scope_def is None:
            return True  # unknown scope key (e.g. renamed/removed) — fail open
        # A scope only applies to the entity's OWN calculation if it actually
        # resolves to itself (resolution type "direct", e.g. nation_self) —
        # NOT merely because it shares the same target_type. nation_vassals
        # and nation_overlord both have target_type "nation" too, but they
        # resolve to a DIFFERENT linked nation (a vassal or an overlord), so
        # matching on target_type alone let a nation's own nation_vassals
        # modifier apply to itself in addition to correctly flowing to its
        # actual vassals via collect_external_requirements — e.g. Tsetsl's
        # own +50% compliance_loss_chance (scope nation_vassals, meant for
        # ITS vassals) was also hitting Tsetsl itself, on top of the
        # identical modifier correctly inherited from its overlord.
        return scope_def.get("resolution", {}).get("type") == "direct"
    return [m for m in modifiers if _keep(m)]

def collect_laws(target, schema):
    collected_laws = []
    laws_list = schema.get("laws", [])
    for law_name in laws_list:
        current_law_list = schema["properties"].get(law_name, {}).get("laws", {})
        target_law = target.get(law_name, "")
        law = current_law_list.get(target_law)
        if law:
            collected_laws.append(law)
    return collected_laws

def calculate_district_details(target, schema_properties, modifier_totals, law_totals, external_modifiers_total):
    district_details = {}
    for district_type, district_data in json_data["nation_imperial_districts"].items():
        district_details[district_type] = copy.deepcopy(district_data)
    return district_details

def nomad_territory_node_types(target, law_totals=None):
    """Set of node types anywhere in a NOMADIC nation's territory, or None
    for a non-nomad.

    Nomads have no fixed city grid tying a district to the one tile it sits
    on, so a district synergy's modifiers apply when the required node exists
    anywhere in territory (see territory_synergy_applies). Reads the
    preliminary territory_node_counts from _calc_cache, matching what
    DistrictAdapter.collect sees. law_totals, when given, is the nomad check
    (law "nomadic" > 0); otherwise falls back to the cached is_nomadic flag
    or the government_type law."""
    if law_totals is not None:
        nomadic = law_totals.get("nomadic", 0) > 0
    else:
        nomadic = bool(target.get("is_nomadic"))
        if not nomadic:
            try:
                laws = category_data["nations"]["schema"]["properties"]["government_type"]["laws"]
                nomadic = laws.get(target.get("government_type", ""), {}).get("nomadic", 0) > 0
            except Exception:
                nomadic = False
    if not nomadic:
        return None
    return set(((target.get("_calc_cache") or {}).get("territory_node_counts") or {}).keys())


def territory_synergy_applies(requirement, territory_node_types):
    """Nomad synergy rule: the requirement is met by any node type in
    territory ("any" needs at least one node at all)."""
    if not territory_node_types:
        return False
    reqs = requirement if isinstance(requirement, list) else [requirement]
    return "any" in reqs or bool(territory_node_types & set(reqs))


def collect_nation_districts(target, law_totals):
    collected_modifiers = []

    def synergy_matches(node, requirement):
        if not node:
            return False
        if isinstance(requirement, list):
            return "any" in requirement or node in requirement
        return requirement == "any" or node == requirement

    def get_synergies(dd):
        if "synergies" in dd:
            return dd["synergies"]
        req = dd.get("synergy_requirement", "")
        mods = dd.get("synergy_modifiers", {})
        if req or mods:
            return [{"requirement": req, "modifiers": mods, "node_active": dd.get("synergy_node_active", True)}]
        return []

    imperial_district_json_data = json_data["nation_imperial_districts"]

    if target.get("empire", False):
        imperial_district = target.get("imperial_district", {})
        imperial_district_type = imperial_district.get("type", "")
        imperial_district_node = imperial_district.get("node", "")
        imperial_dd = imperial_district_json_data.get(imperial_district_type, {})
        collected_modifiers.append(imperial_dd.get("modifiers", {}))
        node_bonus_applied = False
        # Nomads: synergy modifiers follow the territory-wide rule (same as
        # DistrictAdapter.collect); the node-active bump stays tied to the
        # district's own tile either way.
        territory_nodes = nomad_territory_node_types(target, law_totals)
        for syn in get_synergies(imperial_dd):
            requirement = syn.get("requirement", "")
            if territory_nodes is not None:
                bonus_applies = territory_synergy_applies(requirement, territory_nodes)
            else:
                bonus_applies = synergy_matches(imperial_district_node, requirement)
            if bonus_applies:
                collected_modifiers.append(syn.get("modifiers", {}))
            if synergy_matches(imperial_district_node, requirement) and syn.get("node_active", True) and imperial_district_node and not node_bonus_applied:
                collected_modifiers.append({imperial_district_node + "_nodes": 1})
                node_bonus_applied = True
        if not node_bonus_applied and imperial_district_node:
            collected_modifiers.append({imperial_district_node + "_nodes": 1})

    return collected_modifiers

def collect_merchant_districts(target, district_details):
    collected_modifiers = []

    for i in range(1, 4):
        production_district = target.get("production_district_" + str(i), "")
        if production_district:
            collected_modifiers.append(district_details.get(production_district, {}).get("modifiers", {}))
    
    collected_modifiers.append(district_details.get(target.get("specialty_district", ""), {}).get("modifiers", {}))
    collected_modifiers.append(district_details.get(target.get("luxury_district", ""), {}).get("modifiers", {}))

    return collected_modifiers

def collect_mercenary_districts(target, district_details):
    collected_modifiers = []

    for district in target.get("districts", []):
        collected_modifiers.append(district_details.get(district, {}).get("modifiers", {}))
    
    return collected_modifiers

def _get_all_titles():
    """Return combined title data from JSON files and the DB titles collection.

    calculate_title_modifiers calls this once per positive_titles/
    negative_titles evaluation — once for the nation itself and again for
    each ruling character via TitleAdapter — measured at 8 separate,
    otherwise-identical titles.find round trips for a single nation
    calculation. Cached per Flask request (titles don't change mid-request);
    falls back to a thread-local cache outside a request context (e.g. the
    session tick's background thread — see _district_defs_thread_cache's
    module comment for why a fresh-Thread-per-tick makes this safe). Without
    that fallback this was measured issuing 1,554 titles.find calls for a
    single 218-nation AI Decision Tick (2026-09-17 investigation)."""
    try:
        from flask import g as _g
        cached = getattr(_g, '_all_titles_cache', None)
        if cached is not None:
            return cached
        title_data = _fetch_all_titles()
        _g._all_titles_cache = title_data
        return title_data
    except RuntimeError:
        cached = getattr(_all_titles_thread_cache, 'title_data', None)
        if cached is not None:
            return cached
        title_data = _fetch_all_titles()
        _all_titles_thread_cache.title_data = title_data
        return title_data


def _fetch_all_titles():
    title_data = deepcopy(json_data["positive_titles"])
    title_data.update(json_data["negative_titles"])
    try:
        for t in mongo.db.titles.find({}, {"_id": 0}):
            key = t.get("name", "")
            if key:
                title_data[key] = t
    except Exception:
        pass
    return title_data


def calculate_title_modifiers(titles, target_data_type, schema_properties):
    title_modifiers = {}
    title_data = _get_all_titles()
    for title in titles:
        specific_title_data = copy.deepcopy(title_data.get(title, {}))
        for key, value in specific_title_data.get("modifiers", {}).items():
            if key.startswith(target_data_type + "_"):
                temp_key = key.replace(target_data_type + "_", "")
                if "_per_" in temp_key:
                    stats = ["rulership", "cunning", "charisma", "prowess", "magic", "strategy"]
                    split_key = temp_key.split("_per_")
                    modifier = split_key[0]
                    stat = split_key[1]
                    if stat in stats:
                        temp_key = modifier
                        calculated_target = calculate_all_fields(target, category_data["characters"]["schema"], "character")
                        value *= calculated_target.get(stat, 0)
                        value = max(value, 0)
                    title_modifiers[temp_key] = title_modifiers.get(temp_key, 0) + value
                else:
                    title_modifiers[temp_key] = title_modifiers.get(temp_key, 0) + value
    return title_modifiers

def collect_cities(target):
    nation_cities = target.get("cities", [])
    collected_modifiers = []
    city_json_data = json_data["cities"]
    wall_json_data = json_data["walls"]
    for city in nation_cities:
        city_type = city.get("type", "")
        if not city_type:
            continue
        city_node = city.get("node", "")
        city_modifiers = city_json_data.get(city_type, {}).get("modifiers", {})
        wall_modifiers = wall_json_data.get(city.get("wall", ""), {}).get("modifiers", {})
        collected_modifiers.append(city_modifiers)
        collected_modifiers.append(wall_modifiers)
        if city_node:
            collected_modifiers.append({city_node + "_nodes": 1})

    metro_bonus = (target.get("_calc_cache") or {}).get("metropolis_bonus", 0)
    if metro_bonus > 0:
        collected_modifiers.append({"effective_pop_capacity": metro_bonus})

    return collected_modifiers

def collect_city_schema_modifiers(target):
    """Collect _modifiers arrays from city JSON defs (supports conditional/scaled modifiers)."""
    result = []
    city_json = json_data["cities"]
    for city in target.get("cities", []):
        city_type = city.get("type", "")
        if not city_type:
            continue
        result.extend(city_json.get(city_type, {}).get("_modifiers", []))
    return result

_DEFAULT_TECHNOLOGIES = {"political_philosophy": {"researched": True}}

def _normalize_technologies(technologies):
    if not technologies or not isinstance(technologies, dict):
        return _DEFAULT_TECHNOLOGIES
    return technologies

def sum_tech_totals(technologies):
    technologies = _normalize_technologies(technologies)
    tech_totals = {}
    for tech, value in technologies.items():
        if value.get("researched", False):
            modifiers = json_data["tech"].get(tech, {}).get("modifiers", {})
            for key, value in modifiers.items():
                tech_totals[key] = tech_totals.get(key, 0) + value
    return tech_totals

def sum_loose_node_totals(loose_nodes, modifier_totals, external_modifiers_total, law_totals, tech_totals):
    node_totals = {}
    loose_node_value = 0
    production_of_available_nodes = 0
    nomadic = False
    if law_totals.get("nomadic", 0) > 0:
        nomadic = True
    
    loose_node_value += modifier_totals.get("loose_node_value", 0) + law_totals.get("loose_node_value", 0) + external_modifiers_total.get("loose_node_value", 0) + tech_totals.get("loose_node_value", 0)
    if nomadic:
        loose_node_value += modifier_totals.get("nomad_loose_node_value", 0) + law_totals.get("nomad_loose_node_value", 0) + external_modifiers_total.get("nomad_loose_node_value", 0) + tech_totals.get("nomad_loose_node_value", 0)
    
    production_of_available_nodes += modifier_totals.get("production_of_available_nodes", 0) + law_totals.get("production_of_available_nodes", 0) + external_modifiers_total.get("production_of_available_nodes", 0) + tech_totals.get("production_of_available_nodes", 0)
    if nomadic:
        production_of_available_nodes += modifier_totals.get("nomad_production_of_available_nodes", 0) + law_totals.get("nomad_production_of_available_nodes", 0) + external_modifiers_total.get("nomad_production_of_available_nodes", 0) + tech_totals.get("nomad_production_of_available_nodes", 0)

    for node, value in loose_nodes.items():
        node_totals[node + "_production"] = value * loose_node_value
        if value > 0:
            node_totals[node + "_production"] += production_of_available_nodes
    
    return node_totals


def _collect_all_terrain_rules(target):
    """Collect structured terrain production rules from all modifier sources on a nation."""
    from calculations.source_adapters import _extract_terrain_rules_from_list

    all_rules = []

    # Direct modifiers on the nation (modifier objects)
    direct_mods = target.get("modifiers", [])
    if isinstance(direct_mods, list):
        all_rules.extend(_extract_terrain_rules_from_list(direct_mods, "direct_modifiers"))

    # DB-driven district modifiers (def_key districts — not covered by legacy pipeline)
    for district in target.get("districts", []):
        if not isinstance(district, dict) or not district.get("def_key"):
            continue
        dd = _resolve_def(district)
        if not dd:
            continue
        label = dd.get("display_name", district["def_key"])
        all_rules.extend(_extract_terrain_rules_from_list(dd.get("modifiers", []), label))
        unlocked_upgrades = district.get("upgrades", [])
        if unlocked_upgrades:
            upgrade_map = {u["key"]: u for u in dd.get("upgrades", []) if u.get("key")}
            for upg_key in unlocked_upgrades:
                upg = upgrade_map.get(upg_key)
                if upg:
                    all_rules.extend(_extract_terrain_rules_from_list(
                        upg.get("modifiers", []), f"{label} ({upg_key})"
                    ))

    # Artifacts equipped by the nation's rulers
    target_id = str(target.get("_id", ""))
    if target_id:
        rulers = list(category_data["characters"]["database"].find(
            {"ruling_nation_org": target_id}, {"_id": 1}
        ))
        for ruler in rulers:
            artifacts = list(category_data["artifacts"]["database"].find(
                {"owner": str(ruler["_id"]), "equipped": True},
                {"modifiers": 1, "name": 1}
            ))
            for artifact in artifacts:
                artifact_mods = artifact.get("modifiers", [])
                if isinstance(artifact_mods, list):
                    label = f"Artifact: {artifact.get('name', 'Unknown Artifact')}"
                    all_rules.extend(_extract_terrain_rules_from_list(artifact_mods, label))

    return all_rules


def _collect_all_proximity_rules(target):
    """Collect node_proximity_terrain_override rules from all sources for a nation.

    Sources checked:
    - The nation's own modifiers[] array.
    - modifiers[] on artifacts equipped by the nation's ruler characters.
    """
    from calculations.source_adapters import _extract_proximity_rules_from_list

    all_rules = []

    direct_mods = target.get("modifiers", [])
    if isinstance(direct_mods, list):
        all_rules.extend(_extract_proximity_rules_from_list(direct_mods, "direct_modifiers"))

    target_id = str(target.get("_id", ""))
    if target_id:
        rulers = list(category_data["characters"]["database"].find(
            {"ruling_nation_org": target_id}, {"_id": 1}
        ))
        for ruler in rulers:
            artifacts = list(category_data["artifacts"]["database"].find(
                {"owner": str(ruler["_id"]), "equipped": True},
                {"modifiers": 1, "name": 1}
            ))
            for artifact in artifacts:
                artifact_mods = artifact.get("modifiers", [])
                if isinstance(artifact_mods, list):
                    label = f"Artifact: {artifact.get('name', 'Unknown Artifact')}"
                    all_rules.extend(_extract_proximity_rules_from_list(artifact_mods, label))

    return all_rules


def apply_proximity_terrain_overrides(target, proximity_rules, out_of_range=None):
    """Return a territory_types dict with node proximity and admin-range overrides applied.

    Always derives starting counts from actual tile data (idempotent).
    Works per-tile so multiple overlapping rules never double-count a tile.

    - proximity_rules: tiles near specific node resources count as a different terrain
    - out_of_range: tiles beyond the nation's admin range count as disconnected
    """
    from helpers.hex_map_helpers import hex_distance, get_node_resource_positions

    nation_name = target.get("name", "")
    if not nation_name:
        return dict(target.get("territory_types", {}))

    has_proximity = bool(proximity_rules)
    has_range     = bool(out_of_range)
    if not has_proximity and not has_range:
        return dict(target.get("territory_types", {}))

    owned_tiles = list(mongo.db.hex_map_tiles.find(
        {"owner": nation_name}, {"q": 1, "r": 1, "terrain": 1, "_id": 0}
    ))
    # Per-tile effective terrain (starts as actual terrain, then overridden)
    tile_terrain = {}
    for tile in owned_tiles:
        terrain = tile.get("terrain", "")
        if terrain:
            tile_terrain[(tile["q"], tile["r"])] = terrain

    # Proximity overrides — last matching rule wins for each tile
    for rule in (proximity_rules or []):
        if rule.get("rule_type") != "node_proximity_terrain_override":
            continue
        node_resource = rule.get("node_resource", "")
        terrain_as    = rule.get("terrain_as", "")
        distance      = int(rule.get("distance", 1))
        if not node_resource or not terrain_as:
            continue
        node_positions = get_node_resource_positions(node_resource)
        if not node_positions:
            continue
        for (tq, tr), terrain in list(tile_terrain.items()):
            if terrain == terrain_as:
                continue
            if any(hex_distance(tq, tr, nq, nr) <= distance for nq, nr in node_positions):
                tile_terrain[(tq, tr)] = terrain_as

    # Admin range override — out-of-range tiles count as disconnected (no resources)
    if has_range:
        for coord in out_of_range:
            if coord in tile_terrain:
                tile_terrain[coord] = "disconnected"

    territory_types = {}
    for terrain in tile_terrain.values():
        territory_types[terrain] = territory_types.get(terrain, 0) + 1

    return {k: v for k, v in territory_types.items() if v > 0}


def collect_territory_terrain(territory_types, terrain_rules):
    """Calculate resource production contributions from terrain tiles.

    territory_types is a {terrain: count} dict (already with any proximity
    overrides applied). terrain_rules is a list of structured rule dicts
    produced by _collect_all_terrain_rules().
    """
    terrain_json = json_data["terrains"]
    total_modifiers = {}

    for terrain, tile_count in territory_types.items():
        base_terrain = terrain_json.get(terrain, {})
        if not base_terrain:
            continue

        rules = [r for r in terrain_rules if r.get("terrain") == terrain]

        # Determine which resource this terrain produces (swap_resource wins; last one)
        resource = base_terrain.get("resource", "none")
        for r in rules:
            if r["rule_type"] == "swap_resource" and r.get("resource"):
                resource = r["resource"]
        if resource == "none":
            continue

        # Count required (additive deltas, clamped to ≥ 1)
        count_required = base_terrain.get("count_required", 4)
        for r in rules:
            if r["rule_type"] == "count_required_delta":
                count_required += int(r.get("value", 0))
        count_required = max(count_required, 1)

        base_production = tile_count // count_required

        def apply_multipliers(res, base_prod):
            m = 1.0
            for r in rules:
                if r["rule_type"] != "multiplier":
                    continue
                scoped_res = r.get("resource")
                if scoped_res is None or scoped_res == res:
                    m *= float(r.get("value", 1.0))
            return int(base_prod * m)

        # Base resource contribution
        production = apply_multipliers(resource, base_production)
        key = resource + "_production"
        total_modifiers[key] = total_modifiers.get(key, 0) + production

        # Extra resource contributions
        for r in rules:
            if r["rule_type"] != "extra_resource":
                continue
            extra_res = r.get("resource")
            cr = int(r.get("value", 1))
            if not extra_res or cr < 1:
                continue
            extra_prod = tile_count // cr
            extra_prod = apply_multipliers(extra_res, extra_prod)
            key = extra_res + "_production"
            total_modifiers[key] = total_modifiers.get(key, 0) + extra_prod

    return total_modifiers

def collect_jobs_assigned(target):
    return target.get("jobs", {})

def calculate_job_details(target, modifier_totals, district_totals, tech_totals, city_totals, law_totals, external_modifiers_total):
    job_details = json_data["jobs"]
    modifier_sources = [modifier_totals, district_totals, tech_totals, city_totals, law_totals, external_modifiers_total]
    general_resources = json_data["general_resources"]
    general_resources = [resource["key"] for resource in general_resources]
    unique_resources = json_data["unique_resources"]
    unique_resources = [resource["key"] for resource in unique_resources]

    # Pre-compute per-nation values shared across all job requirement checks.
    _job_region = target.get("region", "")
    try:
        _job_region_doc = category_data["regions"]["database"].find_one({"_id": ObjectId(_job_region)}, {"name": 1})
        _job_region_name = _job_region_doc["name"] if _job_region_doc else ""
    except Exception:
        _job_region_name = ""
    _job_def_keys = [d.get("def_key", "") for d in target.get("districts", []) if d.get("def_key")]

    new_job_details = {}
    for job, details in job_details.items():
        locked = modifier_totals.get("locks_" + job, 0) + district_totals.get("locks_" + job, 0) + city_totals.get("locks_" + job, 0) + law_totals.get("locks_" + job, 0) + external_modifiers_total.get("locks_" + job, 0)
        meets_job_requirements = check_job_requirements(target, details, external_modifiers_total, region_name=_job_region_name, def_keys=_job_def_keys)
        if not locked and meets_job_requirements:
            new_details = copy.deepcopy(details)
            original_job_production = details.get("production", {})
            all_resource_production = 0
            all_resource_upkeep = 0
            all_resource_production_multiplier = 1
            all_resource_upkeep_multiplier = 1
            minimum_production_bonus = 0
            minimum_production_bonus += modifier_totals.get("minimum_" + job + "_resource_production", 0) + district_totals.get("minimum_" + job + "_resource_production", 0) + city_totals.get("minimum_" + job + "_resource_production", 0) + law_totals.get("minimum_" + job + "_resource_production", 0) + external_modifiers_total.get("minimum_" + job + "_resource_production", 0)
            minimum_production_bonus += modifier_totals.get("minimum_job_resource_production", 0) + district_totals.get("minimum_job_resource_production", 0) + city_totals.get("minimum_job_resource_production", 0) + law_totals.get("minimum_job_resource_production", 0) + external_modifiers_total.get("minimum_job_resource_production", 0)
            for source in modifier_sources:
                for modifier, value in source.items():
                    if modifier.startswith("imperial_") and target.get("empire", False):
                        modifier = modifier.replace("imperial_", "")
                    if modifier.startswith(job) or modifier.startswith("job"):
                        resource = modifier.replace(job + "_", "").replace("job_", "").replace("_production", "").replace("_upkeep", "")
                        if resource != "resource" and modifier.endswith("production"):
                            new_details.setdefault("production", {})[resource] = new_details.get("production", {}).get(resource, 0) + value
                        elif resource != "resource" and modifier.endswith("upkeep"):
                            new_details.setdefault("upkeep", {})[resource] = new_details.get("upkeep", {}).get(resource, 0) + value
                        elif modifier.endswith("resource_production"):
                            all_resource_production = all_resource_production + value
                        elif modifier.endswith("resource_upkeep"):
                            all_resource_upkeep = all_resource_upkeep + value
                        elif modifier.endswith("resource_production_mult"):
                            all_resource_production_multiplier = all_resource_production_multiplier * value
                        elif modifier.endswith("resource_upkeep_mult"):
                            all_resource_upkeep_multiplier = all_resource_upkeep_multiplier * value
                        

            for resource in new_details.get("production", {}):
                if resource in general_resources or resource in unique_resources:
                    new_production = new_details["production"][resource]
                    new_production += all_resource_production
                    new_production = new_production * all_resource_production_multiplier
                    if all_resource_production_multiplier < 1:
                        new_production = math.ceil(new_production)
                    elif all_resource_production_multiplier > 1:
                        new_production = math.floor(new_production)
                    else:
                        # Keep fractional values (e.g. 1/3) so rounding happens after
                        # multiplying by assigned worker count in sum_job_totals.
                        pass
                    # Preserve fractional modifier-added production (e.g. Bureaucracy's 1/3 magic).
                    # Baseline minimum of 1 only applies to resources a job natively produces.
                    base_resource_minimum = 1 if original_job_production.get(resource, 0) > 0 else 0
                    resource_minimum = max(base_resource_minimum + minimum_production_bonus, 0)
                    new_production = max(new_production, resource_minimum)
                    new_details["production"][resource] = new_production

            for resource in new_details.get("upkeep", {}):
                if resource in general_resources or resource in unique_resources:
                    new_upkeep = new_details["upkeep"][resource]
                    new_upkeep += all_resource_upkeep
                    new_upkeep = new_upkeep * all_resource_upkeep_multiplier
                    if all_resource_upkeep_multiplier < 1:
                        new_upkeep = int(math.ceil(new_upkeep))
                    elif all_resource_upkeep_multiplier > 1:
                        new_upkeep = int(math.floor(new_upkeep))
                    else:
                        new_upkeep = int(round(new_upkeep))
                    new_details["upkeep"][resource] = new_upkeep

            # Job resource replacement: replace_{job}_{from}_with_{to} = max_total
            # Removes from_resource production entirely and adds to_resource at the
            # same per-pop rate. max_total (the modifier value) caps the TOTAL output
            # across all workers (enforced in sum_job_totals via _production_caps).
            _prefix = f"replace_{job}_"
            for source in modifier_sources:
                for mod_key, max_total in source.items():
                    if not mod_key.startswith(_prefix) or "_with_" not in mod_key:
                        continue
                    remainder = mod_key[len(_prefix):]
                    parts = remainder.split("_with_", 1)
                    if len(parts) != 2:
                        continue
                    res_from, res_to = parts
                    prod = new_details.get("production", {})
                    from_val = prod.get(res_from, 0)
                    if from_val > 0:
                        prod[res_from] = 0
                        prod[res_to] = prod.get(res_to, 0) + from_val
                        if max_total > 0:
                            caps = new_details.setdefault("_production_caps", {})
                            caps[res_to] = min(caps.get(res_to, max_total), max_total)

            new_job_details[job] = new_details

    return new_job_details

_PROSPERITY_EFFECTS = {
    # (tier, role): {modifier_key: value, ...}
    ("Wretched", "Savior"): {
        "karma":                    -4,
        "resource_production":      -1,
        "research_production":      -1,
        "land_defense":             -3,
        "naval_defense":            -3,
        "stability_loss_chance":    0.50,
    },
    ("Wretched", "Ravager"): {
        "karma":                    4,
        "land_attack":              3,
        "naval_attack":             3,
    },
    ("Despairing", "Savior"): {
        "karma":                    -4,
        "resource_production":      -1,
        "land_defense":             -2,
        "naval_defense":            -2,
        "stability_loss_chance":    0.35,
    },
    ("Despairing", "Ravager"): {
        "karma":                    4,
        "land_attack":              2,
        "naval_attack":             2,
    },
    ("Struggling", "Savior"): {
        "karma":                    -2,
        "research_production":      -1,
        "land_defense":             -1,
        "naval_defense":            -1,
        "stability_loss_chance":    0.25,
    },
    ("Struggling", "Ravager"): {
        "karma":                    2,
        "land_attack":              1,
        "naval_attack":             1,
    },
    ("Hopeful", "Savior"): {
        "karma":                    -2,
        "stability_loss_chance":    0.15,
    },
    ("Hopeful", "Ravager"): {
        "karma":                    2,
        "land_attack":              1,
        "naval_attack":             1,
    },
}

# One-off regional flavor mechanic: Ravagers whose nation sits in the Frigid Caps
# region use the Flaming Ravager effects (below) INSTEAD OF the generic Ravager
# row in _PROSPERITY_EFFECTS above — collect_prosperity_modifiers skips them.
# (research_production bonus, hazardous-hex-per-Magic-Point divisor, tech windfall qty)
FLAMING_RAVAGER_REGION = "Frigid Caps"
_FLAMING_RAVAGER_EFFECTS = {
    "Wretched":   (4, 6, 4),
    "Despairing": (3, 8, 2),
    "Struggling": (2, 10, 0),
    "Hopeful":    (1, 12, 0),
}

def collect_prosperity_modifiers(target):
    role = target.get("prosperity_role", "None")
    if not role or role == "None":
        return {}
    region_id = target.get("region", "")
    if not region_id:
        return {}
    try:
        region_doc = category_data["regions"]["database"].find_one(
            {"_id": ObjectId(region_id)}, {"name": 1, "prosperity": 1}
        )
        tier = region_doc.get("prosperity", "Hopeful") if region_doc else "Hopeful"
    except Exception:
        return {}
    # Frigid Caps Ravagers use collect_flaming_ravager_modifiers instead.
    if role == "Ravager" and region_doc and region_doc.get("name") == FLAMING_RAVAGER_REGION:
        return {}
    return dict(_PROSPERITY_EFFECTS.get((tier, role), {}))


def _flaming_ravager_effect(target):
    """Resolve the (research_bonus, hex_divisor, windfall_qty) tuple for this
    target if it's a Ravager in Frigid Caps at a tier with an effect, else None."""
    if target.get("prosperity_role") != "Ravager":
        return None
    region_id = target.get("region", "")
    if not region_id:
        return None
    try:
        region_doc = category_data["regions"]["database"].find_one(
            {"_id": ObjectId(region_id)}, {"name": 1, "prosperity": 1}
        )
    except Exception:
        return None
    if not region_doc or region_doc.get("name") != FLAMING_RAVAGER_REGION:
        return None
    return _FLAMING_RAVAGER_EFFECTS.get(region_doc.get("prosperity", "Hopeful"))


def collect_flaming_ravager_modifiers(target):
    """One-off regional bonus REPLACING collect_prosperity_modifiers' generic
    Ravager effects for nations in the Frigid Caps region: extra research
    production and (at the worse tiers) a resource windfall each time they
    finish researching a technology. The Magic-from-hazardous-terrain half of
    this effect is computed separately by collect_flaming_ravager_terrain_modifiers,
    since it needs the admin-range/proximity-corrected terrain counts that
    aren't ready yet at this point in calculate_all_fields.

    The "increased volcano success chance" flavor for this mechanic is
    narrative/GM-adjudicated and not modeled here. The "Renaissance ends
    Prosperity" trigger's session counter lives in region_renaissance_tick
    (helpers/tick_helpers.py); this function only reads the region's current
    prosperity tier.
    """
    effect = _flaming_ravager_effect(target)
    if not effect:
        return {}
    research_bonus, _hex_divisor, windfall_qty = effect
    mods = {"research_production": research_bonus}
    if windfall_qty:
        mods["resource_windfall_on_tech_researched"] = windfall_qty
    return mods


def collect_flaming_ravager_terrain_modifiers(target, effective_territory_types):
    """Magic-from-hazardous-terrain half of collect_flaming_ravager_modifiers.
    Must be called with the SAME corrected terrain-count dict used elsewhere for
    terrain-derived bonuses (target["_calc_cache"]["effective_territory_types"]
    after it's computed in calculate_all_fields) — the raw territory_types field
    on the nation document does not account for admin range / proximity overrides
    and can be stale relative to the nation's actual owned tiles.
    """
    effect = _flaming_ravager_effect(target)
    if not effect:
        return {}
    _research_bonus, hex_divisor, _windfall_qty = effect
    territory_types = effective_territory_types or {}
    hazardous_hexes = territory_types.get("hazardous_land", 0) + territory_types.get("hazardous_water", 0)
    magic_bonus = hazardous_hexes // hex_divisor
    return {"magic_production": magic_bonus} if magic_bonus else {}

def check_job_requirements(target, job_details, overall_total_modifiers, region_name=None, def_keys=None):
    requirements = job_details.get("requirements", {})
    meets_requirements = True
    if region_name is None:
        region = target.get("region", "")
        try:
            region_name = category_data["regions"]["database"].find_one({"_id": ObjectId(region)}, {"name": 1})["name"]
        except Exception:
            region_name = ""
    if def_keys is None:
        def_keys = [d.get("def_key", "") for d in target.get("districts", []) if d.get("def_key")]

    for requirement, value in requirements.items():
        if requirement == "district":
            has_district = False
            for def_key in def_keys:
                    if def_key in value:
                        has_district = True
                        break
            if not has_district:
                meets_requirements = False
        elif requirement == "region":
            if region_name not in value:
                meets_requirements = False
        elif requirement == "modifier":
            for modifier in value:
                if overall_total_modifiers.get(modifier, 0) <= 0:
                    meets_requirements = False
        elif requirement == "wonder":
            for wonder_name in value:
                wonderdb = category_data["wonders"]["database"]
                wonder_doc = wonderdb.find_one({"name": wonder_name})
                # A wonder nobody has built yet can't be owned by anyone —
                # that's an unmet requirement, not a crash (find_one()
                # returning None is the normal case for any wonder that
                # simply hasn't been constructed yet by any nation). A
                # wonder the nation owns but has toggled inactive doesn't
                # satisfy the requirement either, same as an unequipped
                # artifact not satisfying check_unit_requirements's
                # "artifact" requirement.
                if (
                    not wonder_doc
                    or not wonder_doc.get("active", True)
                    or str(target.get("_id", "")) != wonder_doc.get("owner_nation", "")
                ):
                    meets_requirements = False
        elif requirement == "empire":
            if target.get("empire", False) != value:
                meets_requirements = False
        elif requirement == "name":
            if target.get("name", "") not in value:
                meets_requirements = False
        elif requirement == "accepted_disease":
            # Job only available to nations that have "accepted" the named
            # race-changing disease — i.e. their primary race carries the
            # disease's derived-race prefix (e.g. "Vampiric ..." for Vampirism).
            from helpers.disease_helpers import nation_accepts_disease_by_name
            if not nation_accepts_disease_by_name(target, value):
                meets_requirements = False

    return meets_requirements


def purge_invalid_district_jobs(nation, jobs_json=None):
    """Zero out any job assignments whose required district is no longer present.

    When a district is removed from a nation, pops assigned to a job that
    required that district become stuck: the job is inaccessible (fails
    check_job_requirements) so it can't be edited or cleared via the UI.
    This function corrects that by resetting those counts to 0.

    Returns the list of job names that were zeroed out.
    """
    if jobs_json is None:
        jobs_json = json_data.get("jobs", {})

    jobs_dict = nation.get("jobs", {})
    if not isinstance(jobs_dict, dict):
        return []

    district_def_keys = {
        d.get("def_key")
        for d in nation.get("districts", [])
        if d.get("def_key")
    }

    zeroed = []
    for job_name, count in list(jobs_dict.items()):
        if not count or count <= 0:
            continue
        required_districts = (
            jobs_json.get(job_name, {})
            .get("requirements", {})
            .get("district", [])
        )
        if required_districts and not any(d in district_def_keys for d in required_districts):
            jobs_dict[job_name] = 0
            zeroed.append(job_name)

    return zeroed


def collect_land_units_assigned(target):
    return target.get("land_units", {})

def collect_naval_units_assigned(target):
    return target.get("naval_units", {})

def collect_support_units_assigned(target):
    return target.get("support_units", {})

def _db_prerequisites_to_requirements(prerequisites):
    """Convert DB prerequisites array [{type, value}] to the JSON requirements dict format."""
    requirements = {}
    for pre in prerequisites or []:
        ptype = pre.get("type", "")
        val = pre.get("value", "")
        if not ptype:
            continue
        # Blank artifact values are kept as empty string so check_unit_requirements can hide the unit
        if not val and ptype != "artifact":
            continue
        # Map DB type names to JSON requirement keys used by check_unit_requirements
        if ptype == "technology":
            key = "research"
        elif ptype == "nation":
            key = "name"
        else:
            key = ptype
        requirements.setdefault(key, []).append(val)
    return requirements

_UNIT_STAT_NAMES = [
    "attack", "defense", "hp", "morale", "damage",
    "retaliation_damage", "range", "speed", "armor",
]

# attack/defense cap at base + this flat bonus rather than double like every
# other stat (see _apply_unit_stat_modifiers' cap-enforcement block).
_UNIT_STAT_FLAT_CAP_BONUS_STATS = {"attack", "defense"}
_UNIT_STAT_FLAT_CAP_BONUS = 4

def _get_unit_stat_prefixes(unit_type_str, is_support, is_magical, roles, base_name):
    """Return all modifier prefixes that apply to this unit.

    Prefixes follow this naming convention (all combinations that apply):
      unit, all_unit                        (every unit; all_unit is what the
                                             "All Units" unit_category builds)
      [magical|mundane_][land|naval|support_][role_]unit
      [land|naval|support_]non_ruler_unit   (all processed units are non-ruler)
      civilian_unit                         (hardcoded for units named 'Civilian')

    roles: dict with keys 'melee', 'ranged', 'cavalry' (booleans)
    base_name: raw unit name (without era prefix) for special cases
    """
    # "all_unit": a conditional_unit_buff with unit_category "all" ("All
    # Units" in the editors) builds "all_unit_{stat}" from its
    # field_template; without this prefix no unit ever matched it.
    prefixes = ["unit", "all_unit", "non_ruler_unit"]
    magic_tag = "magical" if is_magical else "mundane"

    if is_support:
        type_base = "support"
    elif unit_type_str == "Land":
        type_base = "land"
    elif unit_type_str == "Naval":
        type_base = "naval"
    else:
        type_base = None

    if type_base:
        prefixes.append(f"{type_base}_unit")
        prefixes.append(f"{type_base}_non_ruler_unit")
        prefixes.append(f"{magic_tag}_{type_base}_unit")

        # Role-based prefixes: land_melee_unit, land_cavalry_unit, etc.
        for role in ("melee", "ranged", "cavalry"):
            if roles.get(role):
                prefixes.append(f"{type_base}_{role}_unit")

    prefixes.append(f"{magic_tag}_unit")

    # Role-only prefixes (type-agnostic): melee_unit, cavalry_unit, etc.
    for role in ("melee", "ranged", "cavalry"):
        if roles.get(role):
            prefixes.append(f"{role}_unit")

    # Hardcoded: civilian_unit matches any unit whose base name is "Civilian"
    if base_name and base_name.lower() == "civilian":
        prefixes.append("civilian_unit")

    return prefixes


# ---------------------------------------------------------------------------
# Universal labeled modifier helpers
# ---------------------------------------------------------------------------

_EXTERNAL_FIELD_LABEL_MAP = {
    "overlord": "Overlord",
    "primary_religion": "Religion",
    "wonders": "Wonder",
    "region": "Region",
    "vassals": "Vassal",
    "markets": "Market",
    "owned_markets": "Owned Market",
    "pops": "Pop",
    "artifacts": "Artifact",
    "ruling_nation_org": "Ruled Nation",
}


def _field_label_prefix(field_name):
    """Human-readable label prefix for an external_calculation_requirements field."""
    return _EXTERNAL_FIELD_LABEL_MAP.get(field_name, field_name.replace("_", " ").title())


def _strip_modifier_key(key, target_data_type, modifier_prefix):
    """Strip the target_data_type (with optional modifier_prefix) from a modifier key.

    Returns (stripped_key, matched).  If neither prefix matches, matched=False and
    stripped_key equals the original key.
    """
    if modifier_prefix:
        full_prefix = f"{modifier_prefix}_{target_data_type}_"
        if key.startswith(full_prefix):
            return key[len(full_prefix):], True
    std_prefix = f"{target_data_type}_"
    if key.startswith(std_prefix):
        return key[len(std_prefix):], True
    return key, False


def _apply_special_mod_multipliers(stripped_key, val, obj, linked_schema):
    """Apply _per_market_tier and _per_member special multipliers.

    Returns (final_key, final_val).
    """
    final_key = stripped_key
    final_val = val

    if "_per_market_tier" in final_key:
        schema_props = (linked_schema or {}).get("properties", {})
        tier_mult = (
            schema_props.get("tier", {})
            .get("laws", {})
            .get(obj.get("tier", "I"), {})
            .get("market_tier_multiplier", 1)
        )
        if tier_mult > 0:
            final_val = val * tier_mult
        elif "market" in schema_props and obj.get("market"):
            mkt = mongo.db["markets"].find_one({"_id": ObjectId(obj["market"])})
            if mkt:
                tier_mult = (
                    category_data["markets"]["schema"]
                    .get("properties", {})
                    .get("tier", {})
                    .get("laws", {})
                    .get(mkt.get("tier", "I"), {})
                    .get("market_tier_multiplier", 1)
                )
                final_val = val * tier_mult
        final_key = final_key.replace("_per_market_tier", "")

    if "_per_member" in final_key:
        member_count = mongo.db["market_links"].count_documents({"market": str(obj.get("_id", ""))})
        final_val = final_val * member_count
        final_key = final_key.replace("_per_member", "")

    return final_key, final_val


def _extract_labeled_from_object(obj, required_fields, linked_schema, target_data_type,
                                  modifier_prefix, base_label, field_name="", target=None,
                                  required_scope=None):
    """Extract labeled modifier entries from a single linked object.

    Returns [{"label": str, "modifiers": dict}].

    Plain modifiers (external_modifiers arrays, modifier arrays, titles, nodes) are
    grouped under *base_label*.  Enum-law fields get their own sub-label that includes
    the selected value so the tooltip is self-explanatory.

    Keys that cannot be matched to target_data_type produce a DEBUG print and are
    skipped so they don't silently corrupt totals.

    required_scope mirrors collect_external_modifiers_from_object's own parameter
    of the same name (see its docstring) — needed whenever the linked entity is the
    SAME type as the target (e.g. a nation reading its overlord's "modifiers" array)
    and could otherwise have several scopes that all share the same target_type
    (nation_self AND nation_vassals both target "nation"), which a plain target_type
    check can't tell apart.
    """
    schema_props = (linked_schema or {}).get("properties", {})
    plain_mods = {}        # accumulated under base_label
    per_field_entries = [] # entries needing their own enum sub-label

    for req_field in required_fields:
        if isinstance(req_field, dict):
            # Nested requirement (e.g., {"artifacts": [...]}) – handled elsewhere.
            continue

        if req_field not in obj:
            continue

        req_field_schema = schema_props.get(req_field, {})
        field_type = req_field_schema.get("bsonType", "")

        # ── external_modifiers array ──────────────────────────────────────
        if field_type == "array" and req_field == "external_modifiers":
            for modifier in obj[req_field]:
                if modifier.get("type") != target_data_type:
                    continue
                key = modifier.get("modifier", "")
                val = modifier.get("value", 0)
                if key and val:
                    scaling = modifier.get("scaling", "flat")
                    scaling_x = float(modifier.get("scaling_x") or 1)
                    scaling_extra = modifier.get("scaling_extra") or ""
                    if scaling and scaling != "flat" and target is not None:
                        raw_val = val
                        val = val * get_scaling_multiplier(scaling, target, scaling_x=scaling_x, scaling_extra=scaling_extra)
                    plain_mods[key] = plain_mods.get(key, 0) + val

        # ── enum field with laws (stances, traits, types …) ──────────────
        elif field_type == "enum" and req_field_schema.get("laws"):
            field_value = obj.get(req_field, "")
            if not field_value:
                continue
            law_mods = req_field_schema["laws"].get(field_value, {})
            entry_mods = {}
            for key, val in law_mods.items():
                stripped, matched = _strip_modifier_key(key, target_data_type, modifier_prefix)
                if not matched:
                    continue
                final_key, final_val = _apply_special_mod_multipliers(stripped, val, obj, linked_schema)
                if final_val:
                    entry_mods[final_key] = entry_mods.get(final_key, 0) + final_val
            if entry_mods:
                field_label = req_field_schema.get("label", req_field.replace("_", " ").title())
                sub_label = f"{base_label} ({field_label}: {field_value})"
                per_field_entries.append({"label": sub_label, "modifiers": entry_mods})

        # ── modifiers array (new scope-based or old {field, value}) ──────
        elif field_type == "array" and req_field == "modifiers":
            _scope_defs_local = json_data.get("scope_definitions", {})
            from calculations.source_adapters import _resolve_modifier_type as _res_mod_type_ext
            for modifier in obj[req_field]:
                scope = modifier.get("scope", "")
                if required_scope:
                    # This requirement only wants ONE specific scope (e.g.
                    # nation_vassals on an overlord) — see this function's
                    # own docstring and collect_external_modifiers_from_object's
                    # matching check, which this mirrors.
                    if scope != required_scope:
                        continue
                    mod_field = _res_mod_type_ext(modifier)
                    mod_val = modifier.get("value", 0)
                    if mod_field and mod_val:
                        scaling = modifier.get("scaling", "flat")
                        scaling_x = float(modifier.get("scaling_x") or 1)
                        scaling_extra = modifier.get("scaling_extra") or ""
                        if scaling and scaling != "flat" and target is not None:
                            mod_val = mod_val * get_scaling_multiplier(scaling, target, scaling_x=scaling_x, scaling_extra=scaling_extra)
                        plain_mods[mod_field] = plain_mods.get(mod_field, 0) + mod_val
                elif scope:
                    tgt = _scope_defs_local.get(scope, {}).get("target_type", "")
                    if tgt != target_data_type:
                        continue
                    mod_field = _res_mod_type_ext(modifier)
                    mod_val = modifier.get("value", 0)
                    if mod_field and mod_val:
                        scaling = modifier.get("scaling", "flat")
                        scaling_x = float(modifier.get("scaling_x") or 1)
                        scaling_extra = modifier.get("scaling_extra") or ""
                        if scaling and scaling != "flat" and target is not None:
                            raw_mod_val = mod_val
                            mod_val = mod_val * get_scaling_multiplier(scaling, target, scaling_x=scaling_x, scaling_extra=scaling_extra)
                        plain_mods[mod_field] = plain_mods.get(mod_field, 0) + mod_val
                else:
                    mod_field = modifier.get("field", "")
                    mod_val = modifier.get("value", 0)
                    stripped, matched = _strip_modifier_key(mod_field, target_data_type, modifier_prefix)
                    if matched and mod_val:
                        scaling = modifier.get("scaling", "flat")
                        scaling_x = float(modifier.get("scaling_x") or 1)
                        scaling_extra = modifier.get("scaling_extra") or ""
                        if scaling and scaling != "flat" and target is not None:
                            raw_mod_val = mod_val
                            mod_val = mod_val * get_scaling_multiplier(scaling, target, scaling_x=scaling_x, scaling_extra=scaling_extra)
                        plain_mods[stripped] = plain_mods.get(stripped, 0) + mod_val

        # ── title arrays ──────────────────────────────────────────────────
        elif field_type == "array" and req_field in ("positive_titles", "negative_titles"):
            title_mods = calculate_title_modifiers(obj[req_field], target_data_type, schema_props)
            for k, v in title_mods.items():
                if v:
                    plain_mods[k] = plain_mods.get(k, 0) + v

        # ── wonder node (json_resource_enum) ─────────────────────────────
        elif field_type == "json_resource_enum" and req_field == "node":
            resource = obj.get(req_field)
            if resource:
                plain_mods[f"{resource}_nodes"] = plain_mods.get(f"{resource}_nodes", 0) + 1

        # ── catch-all: unknown field type ─────────────────────────────────
        else:
            print(
                f"[MODIFIER DEBUG] Unknown field type in labeled extraction: "
                f"field_name='{field_name}', source_label='{base_label}', "
                f"req_field='{req_field}', field_type='{field_type}', "
                f"obj_keys={list(obj.keys())[:10]}"
            )

    result = []
    if plain_mods:
        result.append({"label": base_label, "modifiers": plain_mods})
    result.extend(per_field_entries)
    return result


def _collect_external_labeled(target, schema, target_data_type, _link_cache=None):
    """Build labeled tagged sources for all external_calculation_requirements.

    Skips 'rulers' and 'primary_race' because those are already handled with
    richer labeling inside _build_unit_tagged_sources.

    _link_cache: optional shared memo dict (see _memo_linked_find) — this
    function walks the exact same schema-driven linked-collection reads as
    collect_external_requirements for the exact same target, just to build
    labels instead of totals, so passing the same cache the caller used
    there (calculate_all_fields does) skips re-reading them a second time.

    Returns [{"label": str, "modifiers": dict}].
    """
    SKIP_FIELDS = {"rulers", "primary_race"}
    tagged = []
    external_reqs = schema.get("external_calculation_requirements", {})
    schema_properties = schema.get("properties", {})

    # ── Global modifiers ─────────────────────────────────────────────────
    try:
        _gml_sd = json_data.get("scope_definitions", {})
        from calculations.source_adapters import _resolve_modifier_type as _rmt_gml
        for global_mod in _memo_linked_find(_link_cache, "global_modifiers", {}):
            mods = {}
            for modifier in global_mod.get("external_modifiers", []):
                if modifier.get("type") == target_data_type:
                    key = modifier.get("modifier", "")
                    val = modifier.get("value", 0)
                    if key and val:
                        mods[key] = mods.get(key, 0) + val
            for modifier in global_mod.get("modifiers", []):
                scope = modifier.get("scope", "")
                if scope and _gml_sd.get(scope, {}).get("target_type", "") == target_data_type:
                    key = _rmt_gml(modifier)
                    val = modifier.get("value", 0)
                    if key and val:
                        mods[key] = mods.get(key, 0) + val
            if mods:
                tagged.append({
                    "label": f"Global: {global_mod.get('name', 'Global Modifier')}",
                    "modifiers": mods,
                })
    except Exception as exc:
        print(f"[MODIFIER DEBUG] Error processing global modifiers: {exc}")

    # ── Per-field external requirements ──────────────────────────────────
    for field_name, required_fields in external_reqs.items():
        if field_name in SKIP_FIELDS:
            continue

        field_schema = schema_properties.get(field_name, {})
        collections = field_schema.get("collections")
        if not collections:
            continue

        modifier_prefix = None
        required_scope = None
        if isinstance(required_fields, dict):
            modifier_prefix = required_fields.get("modifier_prefix")
            required_scope = required_fields.get("required_scope")
            required_fields = required_fields.get("fields", [])

        if required_fields is None:
            required_fields = []
        elif not isinstance(required_fields, list):
            required_fields = [required_fields]

        # Filter out nested dicts (handled elsewhere / skipped for now)
        plain_required = [f for f in required_fields if isinstance(f, str)]
        if not plain_required:
            continue

        label_prefix = _field_label_prefix(field_name)

        for collection in collections:
            linked_schema = category_data.get(collection, {}).get("schema", {})
            try:
                # ── join-table pattern (markets, owned_markets, vassals via linkCollection) ──
                if field_schema.get("linkCollection") and field_schema.get("linkQueryTarget"):
                    link_collection = field_schema["linkCollection"]
                    link_query_target = field_schema["linkQueryTarget"]
                    query_target = field_schema.get("queryTarget")
                    if not query_target:
                        continue

                    links = _memo_linked_find(_link_cache, link_collection, {link_query_target: str(target.get("_id", ""))})
                    for link in links:
                        # Resolve target object to get a name for the label
                        tgt_obj_name = "Unknown"
                        tgt_obj = None
                        if query_target in link:
                            tgt_obj = _memo_linked_find_one(_link_cache, collection, link[query_target])
                            if tgt_obj:
                                tgt_obj_name = tgt_obj.get("name", tgt_obj.get("display_name", "Unknown"))

                        obj_label = f"{label_prefix}: {tgt_obj_name}"
                        link_schema = category_data.get(link_collection, {}).get("schema", {})

                        # Extract from the link row itself
                        tagged.extend(_extract_labeled_from_object(
                            link, plain_required, link_schema,
                            target_data_type, modifier_prefix, obj_label, field_name, target=target,
                            required_scope=required_scope,
                        ))
                        # Extract from the target object
                        if tgt_obj is not None:
                            tagged.extend(_extract_labeled_from_object(
                                tgt_obj, plain_required, linked_schema,
                                target_data_type, modifier_prefix, obj_label, field_name, target=target,
                                required_scope=required_scope,
                            ))

                # ── queryTargetAttribute pattern (wonders, vassals, owned_markets) ──
                elif field_schema.get("queryTargetAttribute"):
                    query_attr = field_schema["queryTargetAttribute"]
                    if "_id" not in target:
                        continue
                    linked_objects = _memo_linked_find(_link_cache, collection, {query_attr: str(target["_id"])})
                    for obj in linked_objects:
                        if not obj.get("equipped", True):
                            continue
                        obj_name = obj.get("name", obj.get("display_name", "Unknown"))
                        obj_label = f"{label_prefix}: {obj_name}"
                        tagged.extend(_extract_labeled_from_object(
                            obj, plain_required, linked_schema,
                            target_data_type, modifier_prefix, obj_label, field_name, target=target,
                            required_scope=required_scope,
                        ))

                # ── simple direct-link pattern (overlord, religion, region) ──
                else:
                    object_id = target.get(field_name)
                    if not object_id:
                        continue
                    obj = _memo_linked_find_one(_link_cache, collection, object_id)
                    if not obj:
                        continue
                    obj_name = obj.get("name", obj.get("display_name", "Unknown"))
                    obj_label = f"{label_prefix}: {obj_name}"
                    tagged.extend(_extract_labeled_from_object(
                        obj, plain_required, linked_schema,
                        target_data_type, modifier_prefix, obj_label, field_name, target=target,
                        required_scope=required_scope,
                    ))

            except Exception as exc:
                print(
                    f"[MODIFIER DEBUG] Error processing field '{field_name}' "
                    f"collection '{collection}': {exc}"
                )

    return tagged


def _build_unit_tagged_sources(target, schema, district_details, district_contributions=None, law_totals=None, _link_cache=None):
    """Build a comprehensive list of labeled modifier sources for nation/unit breakdown.

    district_contributions: pre-computed SourceContribution list from DistrictAdapter.collect.
    When provided, DB-driven districts are NOT reprocessed — avoids scaling/target mismatches.

    _link_cache: see _memo_linked_find — threaded through to _collect_external_labeled
    so it can reuse collect_external_requirements's already-fetched linked objects
    (calculate_all_fields creates one cache and passes it to both).

    Returns list of {"label": str, "modifiers": dict}.  Each entry represents one
    distinct source (a law option, a district, a nation modifier, a technology, a city,
    a ruler modifier, an artifact, a racial trait, or any external source).
    """
    tagged = []
    schema_properties = schema.get("properties", {})

    # Laws
    _tagged_scope_defs = json_data.get("scope_definitions", {})
    for law_name in schema.get("laws", []):
        law_field = schema_properties.get(law_name, {})
        selected = target.get(law_name, "")
        law_data = law_field.get("laws", {}).get(selected)
        if law_data:
            law_label = law_field.get("label", law_name)
            tag_label = f"{law_label}: {selected}"
            # Flat modifiers — exclude _-prefixed keys like _modifiers
            flat_mods = {k: v for k, v in law_data.items() if not k.startswith("_")}
            # Resolve scaling _modifiers into flat values for nation scope
            for _m in law_data.get("_modifiers", []):
                _scope = _m.get("scope", "")
                if _scope and _tagged_scope_defs.get(_scope, {}).get("target_type", "nation") != "nation":
                    continue
                for _k, _v in sum_modifier_totals([_m], target).items():
                    if _v:
                        flat_mods[_k] = flat_mods.get(_k, 0) + _v
            if flat_mods:
                tagged.append({"label": tag_label, "modifiers": flat_mods})

    # Districts
    _territory_nodes = nomad_territory_node_types(target, law_totals)

    def _synergy_matches(node, requirement):
        # Whether a synergy's modifiers apply -- territory-wide for nomads,
        # the district's own tile otherwise (same rule as the calculation).
        if _territory_nodes is not None:
            return territory_synergy_applies(requirement, _territory_nodes)
        if not node:
            return False
        if isinstance(requirement, list):
            return "any" in requirement or node in requirement
        return requirement == "any" or node == requirement

    def _get_synergies(dd):
        if "synergies" in dd:
            return dd["synergies"]
        req = dd.get("synergy_requirement", "")
        mods = dd.get("synergy_modifiers", {})
        if req or mods:
            return [{"requirement": req, "modifiers": mods}]
        return []

    # DB-driven districts: reuse pre-computed SourceContribution objects from
    # DistrictAdapter.collect (passed in as district_contributions) so that
    # scaling, target, and auto-fill logic are identical to the calculation path.
    if district_contributions:
        for _dc in district_contributions:
            tagged.append({"label": _dc.label, "modifiers": dict(_dc.modifiers)})

    for district in target.get("districts", []):
        if not isinstance(district, dict):
            continue
        district_node = district.get("node", "")

        if district.get("def_key"):
            # Already handled by district_contributions above
            continue

        # Legacy type-based district
        district_type = district.get("type", "")
        if not district_type:
            continue
        district_data = district_details.get(district_type, {})
        district_name = district_data.get("display_name", district_type)
        mods = district_data.get("modifiers", {})
        if mods:
            tagged.append({"label": f"District: {district_name}", "modifiers": mods})
        for syn in _get_synergies(district_data):
            if _synergy_matches(district_node, syn.get("requirement", "")):
                synergy_mods = syn.get("modifiers", {})
                if synergy_mods:
                    tagged.append({"label": f"District: {district_name} (Synergy)", "modifiers": synergy_mods})

    if target.get("empire", False):
        imperial_district = target.get("imperial_district", {})
        imperial_type = imperial_district.get("type", "")
        imperial_node = imperial_district.get("node", "")
        imperial_data = json_data["nation_imperial_districts"].get(imperial_type, {})
        imperial_name = imperial_data.get("display_name", imperial_type)
        mods = imperial_data.get("modifiers", {})
        if mods:
            tagged.append({"label": f"District: {imperial_name}", "modifiers": mods})
        for syn in _get_synergies(imperial_data):
            if _synergy_matches(imperial_node, syn.get("requirement", "")):
                synergy_mods = syn.get("modifiers", {})
                if synergy_mods:
                    tagged.append({"label": f"District: {imperial_name} (Synergy)", "modifiers": synergy_mods})

    # Technologies
    for tech_key, tech_val in _normalize_technologies(target.get("technologies")).items():
        if tech_val.get("researched"):
            tech_data = json_data["tech"].get(tech_key, {})
            mods = tech_data.get("modifiers", {})
            if mods:
                tech_name = tech_data.get("display_name", tech_key)
                tagged.append({"label": f"Technology: {tech_name}", "modifiers": mods})

    # Cities
    city_json = json_data["cities"]
    wall_json = json_data["walls"]
    from calculations.source_adapters import _resolve_modifier_type as _res_city_mod
    for city in target.get("cities", []):
        city_type = city.get("type", "")
        if not city_type:
            continue
        city_data = city_json.get(city_type, {})
        city_name = city_data.get("display_name", city_type)
        city_mods = city_data.get("modifiers", {})
        if city_mods:
            tagged.append({"label": f"City: {city_name}", "modifiers": city_mods})
        wall_data = wall_json.get(city.get("wall", ""), {})
        wall_mods = wall_data.get("modifiers", {})
        if wall_mods:
            wall_name = wall_data.get("display_name", city.get("wall", ""))
            tagged.append({"label": f"City: {wall_name}", "modifiers": wall_mods})
        for m in city_data.get("_modifiers", []):
            condition_scaling = m.get("condition_scaling") or ""
            if condition_scaling:
                try:
                    cond_x     = float(m.get("condition_scaling_x") or 1)
                    cond_extra = m.get("condition_scaling_extra") or ""
                    cond_op    = m.get("condition_operator") or ">="
                    cond_val   = float(m.get("condition_value") or 0)
                    actual     = get_scaling_multiplier(condition_scaling, target, scaling_x=cond_x, scaling_extra=cond_extra)
                    met = (
                        (cond_op == ">=" and actual >= cond_val) or
                        (cond_op == ">"  and actual >  cond_val) or
                        (cond_op == "<=" and actual <= cond_val) or
                        (cond_op == "<"  and actual <  cond_val) or
                        (cond_op == "==" and actual == cond_val)
                    )
                    if not met:
                        continue
                except Exception:
                    continue
            field = _res_city_mod(m)
            value = m.get("value", 0)
            if field and value:
                scaling = m.get("scaling", "flat")
                scaling_x = float(m.get("scaling_x") or 1)
                scaling_extra = m.get("scaling_extra") or ""
                if scaling and scaling != "flat":
                    value = value * get_scaling_multiplier(scaling, target, scaling_x=scaling_x, scaling_extra=scaling_extra)
                if condition_scaling:
                    cond_op  = m.get("condition_operator") or ">="
                    cond_val = m.get("condition_value") or 0
                    _COND_LABEL_MAP = {
                        "per_x_money_income":         "income",
                        "per_x_minority_cultures":    "culturally homogeneous" if cond_op in ("<=","<") and float(cond_val) == 0 else "minority cultures",
                        "per_x_minority_religions":   "religiously homogeneous" if cond_op in ("<=","<") and float(cond_val) == 0 else "minority religions",
                        "per_x_primary_culture_pops_world": "culture pops",
                        "per_x_units":                "units",
                        "per_x_pops":                 "pops",
                        "per_x_resource_produced":    (m.get("condition_scaling_extra") or "resource") + " produced",
                    }
                    cond_name = _COND_LABEL_MAP.get(condition_scaling, condition_scaling.replace("per_x_", "").replace("_", " "))
                    if cond_op in ("<=","<") and float(cond_val) == 0:
                        cond_label = f" ({cond_name})"
                    else:
                        cond_label = f" ({cond_name} {cond_op} {int(float(cond_val))})"
                else:
                    cond_label = ""
                tagged.append({"label": f"City: {city_name}{cond_label}", "modifiers": {field: value}})

    # Nation modifiers — delegate to ModifierAdapter.collect for consistent
    # condition checking, scope filtering, and scaling resolution.
    from calculations.source_adapters import ModifierAdapter as _MA
    for _mc in _MA.collect(target, target_data_type="nation"):
        tagged.append({"label": f"Modifier: {_mc.label}", "modifiers": dict(_mc.modifiers)})

    # External: rulers, their modifiers, titles, and artifacts
    from calculations.source_adapters import _resolve_modifier_type as _res_mod_type
    nation_id = str(target.get("_id", ""))
    if nation_id:
        char_schema_props = category_data.get("characters", {}).get("schema", {}).get("properties", {})
        rulers = list(category_data["characters"]["database"].find(
            {"ruling_nation_org": nation_id},
            {"name": 1, "modifiers": 1, "positive_titles": 1, "negative_titles": 1},
        ))
        for ruler in rulers:
            ruler_name = ruler.get("name", "Unknown Ruler")

            # Ruler modifiers — support both new scope-based and legacy "nation_" prefix formats
            for mod in ruler.get("modifiers", []):
                scope = mod.get("scope", "")
                if scope:
                    # New format: use scope to determine target type
                    tgt = json_data.get("scope_definitions", {}).get(scope, {}).get("target_type", "")
                    if tgt != "nation":
                        continue
                    field = _res_mod_type(mod)
                else:
                    # Legacy format: field name with "nation_" prefix
                    raw = mod.get("field", "") or mod.get("key", "")
                    if not raw or not raw.startswith("nation_"):
                        continue
                    field = raw[len("nation_"):]
                value = mod.get("value", 0)
                if field and value:
                    scaling = mod.get("scaling", "flat")
                    scaling_x = float(mod.get("scaling_x") or 1)
                    scaling_extra = mod.get("scaling_extra") or ""
                    if scaling and scaling != "flat":
                        value = value * get_scaling_multiplier(scaling, target, scaling_x=scaling_x, scaling_extra=scaling_extra)
                    tagged.append({
                        "label": f"Ruler: {ruler_name}",
                        "modifiers": {field: value},
                    })

            # Ruler titles
            all_titles = ruler.get("positive_titles", []) + ruler.get("negative_titles", [])
            if all_titles:
                title_mods = calculate_title_modifiers(all_titles, "nation", char_schema_props)
                if title_mods:
                    tagged.append({"label": f"Ruler: {ruler_name} (Titles)", "modifiers": title_mods})

            # Artifacts equipped by this ruler
            ruler_id = str(ruler["_id"])
            artifacts = list(category_data["artifacts"]["database"].find(
                {"owner": ruler_id, "equipped": True},
                {"name": 1, "external_modifiers": 1, "modifiers": 1},
            ))
            _scope_defs = json_data.get("scope_definitions", {})
            for artifact in artifacts:
                artifact_name = artifact.get("name", "Unknown Artifact")
                for ext_mod in artifact.get("external_modifiers", []):
                    if ext_mod.get("type") == "nation":
                        mod_key = ext_mod.get("modifier", "")
                        mod_val = ext_mod.get("value", 0)
                        if mod_key and mod_val:
                            tagged.append({
                                "label": f"Artifact: {artifact_name}",
                                "modifiers": {mod_key: mod_val},
                            })
                for art_mod in artifact.get("modifiers", []):
                    scope = art_mod.get("scope", "")
                    if not scope:
                        continue
                    if _scope_defs.get(scope, {}).get("target_type", "") != "nation":
                        continue
                    field = _res_mod_type(art_mod)
                    value = art_mod.get("value", 0)
                    if field and value:
                        scaling = art_mod.get("scaling", "flat")
                        scaling_x = float(art_mod.get("scaling_x") or 1)
                        scaling_extra = art_mod.get("scaling_extra") or ""
                        if scaling and scaling != "flat":
                            value = value * get_scaling_multiplier(scaling, target, scaling_x=scaling_x, scaling_extra=scaling_extra)
                        tagged.append({
                            "label": f"Artifact: {artifact_name}",
                            "modifiers": {field: value},
                        })

    # Primary race traits (positive_trait / negative_trait)
    primary_race_id = target.get("primary_race")
    if primary_race_id:
        try:
            race = category_data["races"]["database"].find_one(
                {"_id": ObjectId(primary_race_id)},
                {"name": 1, "positive_trait": 1, "negative_trait": 1},
            )
            if race:
                race_name = race.get("name", "Unknown Race")
                race_schema_props = category_data["races"]["schema"].get("properties", {})
                for trait_field in ("positive_trait", "negative_trait"):
                    trait_value = race.get(trait_field, "")
                    if not trait_value or trait_value == "None":
                        continue
                    trait_laws = race_schema_props.get(trait_field, {}).get("laws", {})
                    raw_mods = trait_laws.get(trait_value, {})
                    # Strip "nation_" prefix; skip keys that don't apply to nations
                    stripped = {k[len("nation_"):]: v for k, v in raw_mods.items() if k.startswith("nation_")}
                    if stripped:
                        tagged.append({"label": f"Race: {race_name} ({trait_value})", "modifiers": stripped})
        except Exception:
            pass

    # Prestige (empire only)
    if target.get("empire", False):
        prestige_mods = calculate_prestige_modifiers(target, schema_properties)
        if prestige_mods:
            prestige_val = int(target.get("prestige", 50))
            tagged.append({"label": f"Prestige ({prestige_val})", "modifiers": prestige_mods})

    # Prosperity role modifiers
    prosperity_mods = collect_prosperity_modifiers(target)
    if prosperity_mods:
        role = target.get("prosperity_role", "None")
        region_id = target.get("region", "")
        try:
            region_doc = category_data["regions"]["database"].find_one(
                {"_id": ObjectId(region_id)}, {"prosperity": 1}
            )
            tier = region_doc.get("prosperity", "Hopeful") if region_doc else "Hopeful"
        except Exception:
            tier = "Hopeful"
        tagged.append({"label": f"Prosperity: {role} ({tier})", "modifiers": prosperity_mods})

    # Flaming Ravager (Frigid Caps one-off) modifiers — flat research/windfall part
    # only. The Magic-from-terrain part is added in _build_computed_contributions,
    # which runs later and has guaranteed-fresh effective_territory_types; adding
    # it here too would double-count it (this tagged list predates that data).
    flaming_ravager_mods = collect_flaming_ravager_modifiers(target)
    if flaming_ravager_mods:
        tagged.append({"label": "Flaming Ravager (Frigid Caps)", "modifiers": flaming_ravager_mods})

    # All remaining external sources (global mods, religion, wonders, region,
    # overlord/vassal stances, markets) — labeled automatically.
    tagged.extend(_collect_external_labeled(target, schema, "nation", _link_cache=_link_cache))

    return tagged


def _apply_unit_stat_modifiers(base_stats, unit_type_str, is_support, is_magical, roles, base_name, tagged_sources):
    """Compute effective_stats and per-stat breakdown from tagged modifier sources.

    tagged_sources: list of {"label": str, "modifiers": dict}
    Returns: (effective_stats, stat_breakdown)
      effective_stats: dict of stat → final value (None if stat is disabled)
      stat_breakdown:  dict of stat → [{"label": str, "value": num}, ...] (only modified stats)

    'strength' is a shorthand that applies to both attack and defense.
    Stats whose base value is None (flag disabled) are skipped.
    Bare 'strength' (e.g. from military_funding laws) applies to all units.
    Type-scoped bare strength (e.g. 'land_strength') applies only to matching types.
    """
    effective = dict(base_stats)
    breakdown = {stat: [] for stat in _UNIT_STAT_NAMES}
    prefixes = _get_unit_stat_prefixes(unit_type_str, is_support, is_magical, roles, base_name)

    def _add_to_stat(current, delta):
        """Add `delta` to a stat's current value, which is almost always a
        plain number but can be a "{min}-{max}" range string for a unit
        with an asymmetric range (see load_db_units' range_val) -- the only
        stat ever formatted that way. A flat bonus bumps both ends, kept
        in the same string shape, rather than crashing on str + float
        (found live 2026-10-25: Range's land-unit range buff, non-
        functional until that same fix, had never actually reached this
        line for any variable-range unit before)."""
        if isinstance(current, str):
            lo_s, hi_s = current.split("-", 1) if "-" in current else (current, current)
            try:
                lo, hi = float(lo_s) + delta, float(hi_s) + delta
            except ValueError:
                return current  # not a number/range string -- leave untouched

            def _fmt(x):
                return int(x) if float(x).is_integer() else x

            return f"{_fmt(lo)}-{_fmt(hi)}"
        return (current or 0) + delta

    if is_support:
        bare_strength_keys = {"strength", "support_strength"}
        bare_attack_key = None
        bare_defense_key = None
    elif unit_type_str == "Land":
        bare_strength_keys = {"strength", "land_strength"}
        bare_attack_key = "land_attack"
        bare_defense_key = "land_defense"
    elif unit_type_str == "Naval":
        bare_strength_keys = {"strength", "naval_strength"}
        bare_attack_key = "naval_attack"
        bare_defense_key = "naval_defense"
    else:
        bare_strength_keys = {"strength"}
        bare_attack_key = None
        bare_defense_key = None

    def _add_strength(val, label):
        if effective.get("attack") is not None:
            effective["attack"] = (effective["attack"] or 0) + val
            breakdown["attack"].append({"label": label, "value": val})
        if effective.get("defense") is not None:
            effective["defense"] = (effective["defense"] or 0) + val
            breakdown["defense"].append({"label": label, "value": val})

    def _add_single(stat, val, label):
        if effective.get(stat) is not None:
            effective[stat] = _add_to_stat(effective[stat], val)
            breakdown[stat].append({"label": label, "value": val})

    for source in tagged_sources:
        label = source["label"]
        for modifier, value in source["modifiers"].items():
            if not value:
                continue
            if modifier in bare_strength_keys:
                _add_strength(value, label)
                continue
            # land_attack/land_defense/naval_attack/naval_defense also feed the
            # nation-wide aggregate stats (compute_land_attack etc.) — applying
            # them here too keeps individual unit rows (e.g. prosperity role
            # bonuses/penalties) consistent with that aggregate.
            if bare_attack_key and modifier == bare_attack_key:
                _add_single("attack", value, label)
                continue
            if bare_defense_key and modifier == bare_defense_key:
                _add_single("defense", value, label)
                continue
            for prefix in prefixes:
                if modifier == f"{prefix}_strength":
                    _add_strength(value, label)
                    break
                matched = False
                for stat in _UNIT_STAT_NAMES:
                    if modifier == f"{prefix}_{stat}":
                        if effective.get(stat) is not None:
                            effective[stat] = _add_to_stat(effective[stat], value)
                            breakdown[stat].append({"label": label, "value": value})
                        matched = True
                        break
                if matched:
                    break

    # Enforce each stat's maximum: double its (unmodified) base value, except
    # attack/defense which instead cap at base + 4 (2026-10-26 request) --
    # e.g. 1 base speed caps at 2, 0 base armor caps at 0 (modifiers can never
    # raise it), 0 base attack caps at 4. This is an upper bound only --
    # modifiers remain free to push a stat below its base, same as before
    # this existed. A "Capped" breakdown entry is recorded when the cap
    # actually reduced the total, so the per-stat tooltip (Base + entries)
    # still sums to the displayed value -- except for the 'range' stat's
    # "{min}-{max}" string shape (see _add_to_stat), where a single delta
    # can't represent two independently clamped bounds, so no breakdown
    # entry is added there.
    for stat in _UNIT_STAT_NAMES:
        base_value = base_stats.get(stat)
        current = effective.get(stat)
        if current is None:
            continue
        if isinstance(current, str) or isinstance(base_value, str):
            cur_lo_s, cur_hi_s = current.split("-", 1) if (isinstance(current, str) and "-" in current) else (current, current)
            base_lo_s, base_hi_s = base_value.split("-", 1) if (isinstance(base_value, str) and "-" in base_value) else (base_value, base_value)
            try:
                cur_lo, cur_hi = float(cur_lo_s), float(cur_hi_s)
                base_lo, base_hi = float(base_lo_s), float(base_hi_s)
            except (TypeError, ValueError):
                continue
            new_lo, new_hi = min(cur_lo, base_lo * 2), min(cur_hi, base_hi * 2)
            if (new_lo, new_hi) != (cur_lo, cur_hi):
                def _fmt(x):
                    return int(x) if float(x).is_integer() else x
                effective[stat] = new_lo if new_lo == new_hi else f"{_fmt(new_lo)}-{_fmt(new_hi)}"
            continue

        cap = (base_value or 0) + _UNIT_STAT_FLAT_CAP_BONUS if stat in _UNIT_STAT_FLAT_CAP_BONUS_STATS else (base_value or 0) * 2
        if current > cap:
            breakdown[stat].append({"label": "Capped", "value": cap - current})
            effective[stat] = cap

    stat_breakdown = {stat: entries for stat, entries in breakdown.items() if entries}
    return effective, stat_breakdown


def calculate_unit_strength(stats, melee=False, cavalry=False, ranged=False, is_support=False):
    """Score a unit's raw combat power from its stats alone, ignoring cost,
    upkeep, traits and district requirements entirely -- using the exact
    per-stat point weights from the unit creator's point-cost formula
    (templates/units_item.html's calculateCost), so a unit's power score
    always lines up with how "expensive" its stats would be to build.

    `stats` is normally a unit's effective_stats (post nation-buff), so
    buffs like land_attack/land_strength that raise a stat raise this score
    too; pass base_stats instead for an unbuffed figure (e.g. mercenaries,
    which have no per-nation buff pipeline of their own).

    Attack/defense are deliberately excluded: the unit creator's formula
    never prices them (base is always 0 -- only nation buffs ever raise
    them), so there is no per-point weight here to reuse for them.
    """
    is_infantry = melee and not cavalry and not is_support

    def _numeric(stat):
        val = stats.get(stat)
        return val if isinstance(val, (int, float)) else None

    strength = 0

    hp = _numeric("hp")
    if hp is not None:
        strength += max(0, hp - 1 - (2 if is_infantry else 0))

    morale = _numeric("morale")
    if morale is not None:
        strength += (morale - 1) * 2

    damage = _numeric("damage")
    if damage is not None:
        strength += damage * 3

    retaliation_damage = _numeric("retaliation_damage")
    if retaliation_damage is not None:
        strength += retaliation_damage * 2

    speed = _numeric("speed")
    if speed is not None:
        strength += max(0, (speed - (1 if cavalry else 0)) * 2)

    armor = _numeric("armor")
    if armor is not None:
        strength += armor * 4

    rng = stats.get("range")
    if rng is not None:
        if isinstance(rng, str) and "-" in rng:
            lo_s, hi_s = rng.split("-", 1)
        else:
            lo_s = hi_s = rng
        try:
            lo, hi = float(lo_s), float(hi_s)
        except (TypeError, ValueError):
            lo = hi = None
        if lo is not None:
            strength += (hi - lo) * 2 + max(0, hi - 1 - (1 if ranged else 0)) * 4

    return int(strength) if float(strength).is_integer() else strength


def load_db_units(unit_type=None):
    """Load units from MongoDB and return them in the JSON calculation-compatible format.
    unit_type: 'land' or 'naval' (lowercase) to filter by type, or None for all.
    Ruler units are always excluded (they are not field units).
    Units whose name appears in multiple eras are keyed/displayed as "Era Name".
    """
    # Cache per unit_type — Flask g when in a request, thread-local fallback
    # otherwise (e.g. the session tick's background thread) — to avoid
    # re-querying on every nation during a tick.
    _cache_key = f"_unit_cache_{unit_type}"
    try:
        from flask import g as _g
        _cached = getattr(_g, _cache_key, None)
        if _cached is not None:
            return _cached
        _use_g = True
    except RuntimeError:
        _use_g = False
        _cached = getattr(_unit_cache_local, _cache_key, None)
        if _cached is not None:
            return _cached

    query = {"unit_class": {"$ne": "Ruler Unit"}}
    if unit_type == "support":
        query["unit_type"] = "Land"
        query["support"] = True
    elif unit_type == "land":
        query["unit_type"] = "Land"
        query["support"] = {"$ne": True}
    elif unit_type:
        query["unit_type"] = unit_type.capitalize()
    units_list = list(category_data["units"]["database"].find(query))

    # Detect names that appear across multiple eras
    name_eras = {}
    for unit in units_list:
        name = unit.get("name", "")
        era = unit.get("era", "")
        if name:
            name_eras.setdefault(name, set()).add(era)
    multi_era_names = {n for n, eras in name_eras.items() if len(eras) > 1}

    db_units = {}
    for unit in units_list:
        name = unit.get("name", "")
        if not name:
            continue
        era = unit.get("era", "")
        # Prefix era for units whose name collides across multiple eras
        if name in multi_era_names and era:
            key = f"{era} {name}"
            display_name = f"{era} {name}"
        else:
            key = name
            display_name = name
        upkeep = {}
        if unit.get("has_upkeep") and unit.get("upkeep"):
            for row in unit["upkeep"]:
                res = row.get("resource", "")
                cost = row.get("cost", 0)
                if res:
                    upkeep[res] = cost
        recruitment_cost = {}
        if unit.get("has_recruitment_cost") and unit.get("recruitment_cost") is not None:
            recruitment_cost = {"money": unit["recruitment_cost"]}
        requirements = _db_prerequisites_to_requirements(unit.get("prerequisites", []))

        # Range display: None if no range, single value if min==max, else "min-max"
        if unit.get("has_range"):
            min_r = unit.get("minimum_range")
            max_r = unit.get("maximum_range")
            if min_r is not None and max_r is not None:
                range_val = max_r if min_r == max_r else f"{min_r}-{max_r}"
            elif max_r is not None:
                range_val = max_r
            else:
                range_val = None
        else:
            range_val = None

        traits = unit.get("traits") or []
        is_magical = any(t.lower() == "magical" for t in traits)
        is_support = bool(unit.get("support"))

        db_units[key] = {
            "display_name": display_name,
            "base_name": name,  # raw name without era prefix, for civilian_unit matching
            "unit_type": unit.get("unit_type", ""),
            "unit_class": unit.get("unit_class", ""),
            "era": era,
            "is_support": is_support,
            "is_magical": is_magical,
            "melee": bool(unit.get("melee")),
            "ranged": bool(unit.get("ranged")),
            "cavalry": bool(unit.get("cavalry")),
            "recruitment_cost": recruitment_cost,
            "upkeep": upkeep,
            "requirements": requirements,
            "base_stats": {
                # attack/defense default has_* to True: these fields were added later,
                # so existing DB units that predate them should still show 0 (not None).
                "attack":              unit.get("attack", 0)             if unit.get("has_attack", True)              else None,
                "defense":             unit.get("defense", 0)            if unit.get("has_defense", True)             else None,
                "hp":                  unit.get("hp")                    if unit.get("has_hp")                        else None,
                "morale":              unit.get("morale")                if unit.get("has_morale")                    else None,
                "damage":              unit.get("damage")                if unit.get("has_damage")                    else None,
                "retaliation_damage":  unit.get("retaliation_damage")    if unit.get("has_retaliation_damage")        else None,
                "range":               range_val,
                "speed":               unit.get("speed")                 if unit.get("has_speed")                     else None,
                "armor":               unit.get("armor")                 if unit.get("has_armor")                     else None,
            },
        }

    if _use_g:
        try:
            from flask import g as _g
            setattr(_g, _cache_key, db_units)
        except RuntimeError:
            pass
    else:
        setattr(_unit_cache_local, _cache_key, db_units)
    return db_units


def _get_cached_district_defs_by_key():
    """All district_defs keyed by "key", cached per Flask request (mirrors
    _get_cached_all_tiles's/load_db_units's g-based half). _resolve_def is
    called from many different places per single nation calculation (once
    per district per requirement check, job lookup, etc.) — measured at 63
    separate uncached district_defs.find_one calls for a nation with only 7
    districts. The whole collection is small (49 documents at last count)
    and never mutated mid-request by anything a nation calculation
    triggers, so one bulk fetch replaces all of those round trips.

    Falls back to a thread-local cache outside a Flask request (e.g. the
    session tick's background thread) — see _district_defs_thread_cache's
    module comment for why this is safe despite Python's thread-pool-reused
    worker threads elsewhere: every tick starts a brand new Thread, so
    there's no other tick/request left to leak stale data into."""
    try:
        from flask import g as _g
        cached = getattr(_g, '_district_defs_cache', None)
        if cached is not None:
            return cached
        by_key = {d["key"]: d for d in mongo.db.district_defs.find({}) if d.get("key")}
        _g._district_defs_cache = by_key
        return by_key
    except RuntimeError:
        cached = getattr(_district_defs_thread_cache, 'by_key', None)
        if cached is not None:
            return cached
        by_key = {d["key"]: d for d in mongo.db.district_defs.find({}) if d.get("key")}
        _district_defs_thread_cache.by_key = by_key
        return by_key


def _resolve_def(district_instance):
    """Return the district definition dict for a nation district instance.

    Checks def_key (MongoDB district_defs collection) first, then falls back
    to the legacy type key in the JSON files.
    """
    if not isinstance(district_instance, dict):
        return {}
    def_key = district_instance.get("def_key")
    if def_key:
        return _get_cached_district_defs_by_key().get(def_key, {})
    legacy_type = district_instance.get("type", "")
    if not legacy_type:
        return {}
    for fname in ["nation_imperial_districts", "mercenary_districts",
                  "merchant_production_districts", "merchant_specialty_districts", "merchant_luxury_districts"]:
        data = json_data.get(fname, {}).get(legacy_type)
        if data:
            return data
    return {}


def _check_requirements_dict(nation, requirements):
    """Evaluate a requirements dict (as produced by _db_prerequisites_to_requirements) against a nation."""
    nation_district_def_keys = [d.get("def_key", "") for d in nation.get("districts", []) if isinstance(d, dict)]
    nation_district_categories = set()
    for dk in nation_district_def_keys:
        if dk:
            dd = _resolve_def({"def_key": dk})
            cat = dd.get("category", "")
            if cat:
                nation_district_categories.add(cat)

    for requirement, value in requirements.items():
        if requirement == "district":
            has_district = any(
                d in nation_district_def_keys or d in nation_district_categories
                for d in value
            )
            if not has_district:
                return False
        elif requirement == "research":
            for tech in value:
                if not nation.get("technologies", {}).get(tech, {}).get("researched", False):
                    return False
        elif requirement == "race":
            nation_id = str(nation.get("_id", ""))
            has_race = False
            for race_name in value:
                race_doc = category_data["races"]["database"].find_one({"name": race_name}, {"_id": 1})
                if race_doc:
                    pop = category_data["pops"]["database"].find_one(
                        {"nation": nation_id, "race": str(race_doc["_id"])}, {"_id": 1}
                    )
                    if pop:
                        has_race = True
                        break
            if not has_race:
                return False
        elif requirement == "name":
            if not any(n in nation.get("name", "") for n in value):
                return False
    return True


WATER_TERRAINS = {"shallow_water", "deep_water", "hazardous_water"}


def _hex_neighbors(q, r):
    """Return the 6 hex neighbors for axial coordinates."""
    return [(q+1, r), (q-1, r), (q, r+1), (q, r-1), (q+1, r-1), (q-1, r+1)]


def _compute_legal_placement(nation, owned_tiles=None):
    """Compute which tile types have legal placement spots and what nodes are available.

    owned_tiles: optional pre-fetched list of this nation's tiles (same
    projection as the internal query below). Callers processing many nations
    in one pass should batch-fetch all hex_map_tiles once and pass the
    per-nation slice here instead of letting every call query the DB.

    A legal tile (for districts) is: owned by the nation, has no existing building
    (district/city/wonder), and is adjacent to at least one tile that DOES have a
    building — districts expand contiguously outward from existing buildings.

    Cities are not bound by that adjacency rule — they can be founded anywhere in
    owned territory, so "legal_city_tiles" includes every owned, building-free,
    non-water tile regardless of distance from existing buildings. City placement
    scoring (_score_tile) then picks the best one by node-claiming potential.

    Returns {
        "has_land": bool, "has_coastal": bool, "has_water": bool,
        "land_nodes": [resource_key, ...],
        "coastal_nodes": [resource_key, ...],
        "water_nodes": [resource_key, ...],
        "legal_land_tiles": [...],    # adjacency-restricted, for land districts
        "legal_coastal_tiles": [...], # subset of legal_land_tiles that's also
                                       # adjacent to water/river, for
                                       # tile_requirement="coastal" districts
                                       # (dock/shipyard/wharf) — every entry
                                       # is the SAME dict object as its
                                       # legal_land_tiles counterpart, so any
                                       # in-place field added to one (oor,
                                       # nearby_oor, ...) is visible via both
        "legal_city_tiles": [...],  # any owned empty land tile, for cities
        "legal_water_tiles": [...], # adjacency-restricted water tiles, for water districts
    }.
    Results are cached on the nation dict as _legal_placement_cache.
    """
    if "_legal_placement_cache" in nation:
        return nation["_legal_placement_cache"]

    _empty_result = {
        "has_land": False, "has_coastal": False, "has_water": False,
        "land_nodes": [], "coastal_nodes": [], "water_nodes": [],
        "legal_land_tiles": [],
        "legal_coastal_tiles": [],
        "legal_city_tiles": [],
        "legal_water_tiles": [],
        "metropolis_coords": [],
        "capital_coord": None,
        "oor_tiles": set(),
        "owned_oor_terrains": {},
        "owned_oor_nodes": [],
        "admin_range": 0,
    }
    result = dict(_empty_result)
    try:
        from app_core import mongo
        nation_name = nation.get("name", "")
        if not nation_name:
            nation["_legal_placement_cache"] = result
            return result

        if owned_tiles is None:
            owned_tiles = list(mongo.db.hex_map_tiles.find(
                {"owner": nation_name},
                {"q": 1, "r": 1, "terrain": 1, "district": 1, "city": 1, "wonder": 1,
                 "capital": 1, "node": 1, "_id": 0}
            ))

        tile_map = {}
        node_map = {}
        building_coords = set()
        water_coords = set()
        metropolis_coords = []

        for t in owned_tiles:
            coord = (t["q"], t["r"])
            terrain = t.get("terrain", "")
            tile_map[coord] = terrain

            node = t.get("node")
            if node and isinstance(node, dict):
                node_key = node.get("resource_type") or node.get("resource", "")
                if node_key and node_key != "none":
                    node_map[coord] = node_key
            elif node and isinstance(node, str) and node != "none":
                node_map[coord] = node

            has_building = bool(
                t.get("district") or t.get("city") or t.get("wonder")
            )
            if has_building:
                building_coords.add(coord)
            if terrain in WATER_TERRAINS or terrain == "river":
                water_coords.add(coord)

            city_ref = t.get("city")
            if city_ref and isinstance(city_ref, dict) and city_ref.get("type") == "metropolis":
                metropolis_coords.append(coord)

        result["metropolis_coords"] = metropolis_coords

        # Find capital tile
        capital_coord = None
        for t in owned_tiles:
            if t.get("capital"):
                capital_coord = (t["q"], t["r"])
                break
        result["capital_coord"] = capital_coord

        if not building_coords:
            capital_tile = None
            for t in owned_tiles:
                if t.get("capital"):
                    capital_tile = (t["q"], t["r"])
                    break
            if capital_tile:
                building_coords.add(capital_tile)
            else:
                nation["_legal_placement_cache"] = result
                return result

        # Legal = empty tile. Districts additionally require adjacency to a
        # building; cities don't, so legal_city_tiles is collected for every
        # owned empty non-water tile regardless of adjacency.
        for coord, terrain in tile_map.items():
            if coord in building_coords:
                continue

            node_res = node_map.get(coord)
            is_water = terrain in WATER_TERRAINS
            is_river = terrain == "river"
            is_adjacent_water = any(
                n in water_coords for n in _hex_neighbors(*coord)
            )

            adj_nodes = []
            adj_water_or_building = 0
            for nq, nr in _hex_neighbors(*coord):
                adj_node = node_map.get((nq, nr))
                if adj_node:
                    adj_nodes.append(adj_node)
                nb_terrain = tile_map.get((nq, nr), "")
                if (nb_terrain in WATER_TERRAINS or nb_terrain == "river"
                        or (nq, nr) in building_coords):
                    adj_water_or_building += 1

            if not is_water:
                result["legal_city_tiles"].append({
                    "coord": coord,
                    "node": node_res,
                    "adj_nodes": adj_nodes,
                    "adj_water_or_building": adj_water_or_building,
                })

            # The capital hex may only ever be built on with a city (above) —
            # never a district. The building_coords bootstrap seeding earlier
            # only protects it while it's the nation's ONLY building; once any
            # other building exists elsewhere, an unbuilt capital is otherwise
            # indistinguishable from a plain empty owned tile in this loop, so
            # the exclusion has to be explicit here too.
            if coord == capital_coord:
                continue

            adjacent_to_building = any(
                n in building_coords for n in _hex_neighbors(*coord)
            )
            if not adjacent_to_building:
                continue

            # Rivers count as both land and water
            if is_water or is_river:
                result["has_water"] = True
                if node_res:
                    result["water_nodes"].append(node_res)
                result["legal_water_tiles"].append({
                    "coord": coord,
                    "node": node_res,
                    "adj_nodes": adj_nodes,
                    "adj_water_or_building": adj_water_or_building,
                })
            if not is_water:  # land tiles and rivers
                result["has_land"] = True
                if node_res:
                    result["land_nodes"].append(node_res)
                if is_adjacent_water or is_river:
                    result["has_coastal"] = True
                    if node_res:
                        result["coastal_nodes"].append(node_res)

                land_tile_info = {
                    "coord": coord,
                    "node": node_res,
                    "adj_nodes": adj_nodes,
                    "adj_water_or_building": adj_water_or_building,
                }
                result["legal_land_tiles"].append(land_tile_info)
                if is_adjacent_water or is_river:
                    # Same dict object, not a copy — the .oor/nearby_oor
                    # population below (and any other in-place mutation of
                    # legal_land_tiles entries) is iterated once and must be
                    # visible through both lists rather than duplicated.
                    result["legal_coastal_tiles"].append(land_tile_info)

        # Compute out-of-range tiles for admin distance awareness
        admin = nation.get("administration", 1)
        nomadic = nation.get("government_type", "") in ("Nomadic", "nomadic")
        admin_range = admin * (8 if nomadic else 4)
        result["admin_range"] = admin_range

        try:
            from helpers.hex_map_helpers import compute_admin_range_out_of_range
            oor = compute_admin_range_out_of_range(nation_name, admin, nomadic, owned_tiles)
            result["oor_tiles"] = oor
            # Count OOR terrain and nodes for city placement value estimation
            oor_terrains = {}
            oor_nodes = []
            for coord in oor:
                t = tile_map.get(coord, "")
                if t:
                    oor_terrains[t] = oor_terrains.get(t, 0) + 1
                n = node_map.get(coord)
                if n:
                    oor_nodes.append({"coord": coord, "resource": n})
            result["owned_oor_terrains"] = oor_terrains
            result["owned_oor_nodes"] = oor_nodes
        except Exception:
            pass

        # Mark each legal land tile as in-range or OOR
        oor_set = result["oor_tiles"]
        for tile_info in result["legal_land_tiles"]:
            tile_info["oor"] = tile_info["coord"] in oor_set

        # For every legal tile (land/water/city), compute how many of the
        # nation's currently out-of-range owned tiles would actually become
        # reachable if a building were placed here — a real single-source
        # admin-range Dijkstra from the candidate alone, using the exact same
        # "entering the tile is sufficient" boundary rule as
        # compute_admin_range_out_of_range (limit = admin_range, in-range
        # when dist-to-entrance < limit). This replaces a previous raw
        # hex-neighbor proximity count, which ignored terrain movement cost
        # entirely and double-counted tiles reachable via more than one
        # neighbor. Restricted to owned_tiles only, matching the OOR set
        # computation above (paths don't cross foreign/unowned territory).
        all_candidate_tiles = (
            result["legal_land_tiles"] + result["legal_water_tiles"] + result["legal_city_tiles"]
        )
        if oor_set and all_candidate_tiles:
            try:
                from helpers.hex_map_helpers import _dijkstra_from_sources, terrain_move_cost_table
                IMPASSABLE = 9999
                INF = float("inf")
                terrain_data = json_data.get("terrains", {})
                terrain_move_costs = terrain_move_cost_table(terrain_data, IMPASSABLE)
                portal_map = {}
                for t in owned_tiles:
                    p = t.get("portal")
                    if p and p.get("color"):
                        portal_map.setdefault(p["color"], []).append((t["q"], t["r"]))

                reach_cache = {}
                for tile_info in all_candidate_tiles:
                    coord = tile_info["coord"]
                    if coord not in reach_cache:
                        dist = _dijkstra_from_sources({coord}, tile_map, portal_map, terrain_move_costs)
                        count = 0
                        nodes = []
                        for oor_coord in oor_set:
                            d = dist.get(oor_coord, INF)
                            if d == INF:
                                continue
                            entry_cost = terrain_move_costs.get(tile_map.get(oor_coord, ""), IMPASSABLE)
                            if (d - entry_cost) < admin_range:
                                count += 1
                                n = node_map.get(oor_coord)
                                if n:
                                    nodes.append(n)
                        reach_cache[coord] = (count, nodes)
                    tile_info["nearby_oor"], tile_info["nearby_oor_nodes"] = reach_cache[coord]
            except Exception:
                for tile_info in all_candidate_tiles:
                    tile_info["nearby_oor"] = 0
                    tile_info["nearby_oor_nodes"] = []
        else:
            for tile_info in all_candidate_tiles:
                tile_info["nearby_oor"] = 0
                tile_info["nearby_oor_nodes"] = []

    except Exception:
        result = dict(_empty_result)
        result["has_land"] = True

    nation["_legal_placement_cache"] = result
    return result


def _nation_has_tile_type(nation, tile_requirement, free_placement=False):
    """Check if nation has a legal placement tile matching the requirement.
    If free_placement is True, any owned tile of the right type counts (not just building-adjacent).
    """
    if free_placement:
        territory = nation.get("territory_types", {})
        if not tile_requirement or tile_requirement == "land":
            return any(count > 0 for t, count in territory.items() if t not in WATER_TERRAINS)
        elif tile_requirement == "water":
            return any(count > 0 for t, count in territory.items() if t in WATER_TERRAINS or t == "river")
        elif tile_requirement == "coastal":
            legal = _compute_legal_placement(nation)
            return legal["has_coastal"]
        return True

    legal = _compute_legal_placement(nation)
    if not tile_requirement or tile_requirement == "land":
        return legal["has_land"]
    elif tile_requirement == "water":
        return legal["has_water"]
    elif tile_requirement == "coastal":
        return legal["has_coastal"]
    return True


def check_district_requirements(nation, district_def):
    """Return True if the nation meets all requirements to build the given district definition."""
    tile_req = district_def.get("tile_requirement", "land")
    free_placement = district_def.get("free_placement", False)
    if not _nation_has_tile_type(nation, tile_req, free_placement=free_placement):
        return False

    tier = district_def.get("tier", 1)
    if tier > 1:
        needed_tier = tier - 1
        category = district_def.get("category", "")
        has_prev = False
        for inst in nation.get("districts", []):
            dd = _resolve_def(inst)
            if dd.get("category") == category and dd.get("tier") == needed_tier:
                has_prev = True
                break
        if not has_prev:
            return False

    # Uniqueness check — skip entirely if allow_multiple is set (no cap at
    # all); otherwise the nation may hold up to map_count instances
    # (default 1, e.g. "outpost" is 2) before this def becomes unbuildable.
    # Must mirror score_buildable_districts's own existing_count-vs-
    # map_count pre-check exactly — that one only decides whether the AI
    # bothers to *consider* this def at all, this one is the actual
    # authoritative gate every caller (AI or otherwise) goes through, so a
    # def with map_count > 1 previously became permanently unbuildable
    # past the first instance the moment this stricter, count-blind check
    # ran, regardless of what the pre-check allowed.
    if not district_def.get("allow_multiple", False):
        existing_count = sum(
            1 for inst in nation.get("districts", [])
            if isinstance(inst, dict) and _resolve_def(inst).get("key") == district_def.get("key")
        )
        if existing_count >= district_def.get("map_count", 1):
            return False

    reqs = _db_prerequisites_to_requirements(district_def.get("requirements", []))
    return _check_requirements_dict(nation, reqs)


def get_district_support_map(nation):
    """Set of (category, tier) pairs that have at least one ACTIVE
    district instance on this nation -- "active" meaning present, and (for
    tier > 1) itself supported by an active tier-(N-1) district of the same
    category. Built bottom-up by increasing tier so each tier's check only
    ever looks at already-resolved lower tiers -- this is what makes
    support cascade: if a nation's tier-1 production district is lost,
    tier-2 production districts correctly drop out of this set too (no
    active tier-1 to point to), and any tier-3 checked against THEM
    correctly loses support on the next pass, without walking the chain
    recursively per-district. Legacy (type-only) districts have no
    category/tier and never contribute.

    A "district_support_override" modifier directly on the nation acts as
    a simulated, unconditionally-active district of its chosen
    district_category/tier -- an admin's way to bypass the chain (e.g. an
    event or law granting a nation credit for a district it never built)
    without editing districts at all. It's folded in as a seed alongside
    real districts, so it participates in the same bottom-up cascade: an
    override at tier 1 still lets a REAL tier 2 (and, through that, a real
    tier 3) become active, exactly as if the tier 1 existed for real.
    """
    present = defaultdict(list)
    for inst in nation.get("districts", []):
        if not isinstance(inst, dict) or not inst.get("def_key"):
            continue
        dd = _resolve_def(inst)
        cat, tier = dd.get("category"), dd.get("tier")
        if cat and tier:
            present[(cat, tier)].append(inst)

    overrides = set()
    for m in nation.get("modifiers", []) or []:
        if not isinstance(m, dict) or m.get("modifier_type") != "district_support_override":
            continue
        cat = m.get("district_category", "")
        try:
            tier = int(m.get("tier", 0))
        except (TypeError, ValueError):
            continue
        if cat and tier:
            overrides.add((cat, tier))

    active_pairs = set()
    for cat, tier in sorted(set(present.keys()) | overrides, key=lambda ct: ct[1]):
        if (cat, tier) in overrides or tier <= 1 or (cat, tier - 1) in active_pairs:
            active_pairs.add((cat, tier))
    return active_pairs


def get_district_inactive_reason(nation, district_instance, support_map=None):
    """"" if district_instance is fully supported, else a player-facing
    explanation of what's missing.

    Mirrors check_district_requirements' tier-chain rule (a tier-N district
    needs a tier-(N-1) district of the same category) but evaluated
    continuously against the nation's CURRENT districts instead of only at
    build time -- so losing the supporting district (e.g. to territory
    loss) is reflected immediately instead of leaving the dependent
    district's bonuses active forever. Unlike check_district_requirements'
    one-shot build check, this requires the tier-(N-1) district to itself
    be ACTIVE, not merely present -- see get_district_support_map -- so a
    broken chain two tiers down (tier-1 lost, stranding tier-2, which was
    itself supporting a tier-3) correctly disables the tier-3 too.

    `support_map`: pass a precomputed get_district_support_map(nation)
    result when checking many districts on the same nation, to avoid
    rebuilding it per-district (e.g. DistrictAdapter.collect, which checks
    every district on a nation during a single field calculation).
    """
    if not isinstance(district_instance, dict) or not district_instance.get("def_key"):
        return ""
    dd = _resolve_def(district_instance)
    tier = dd.get("tier", 1)
    if tier <= 1:
        return ""
    category = dd.get("category", "")
    if not category:
        return ""
    needed_tier = tier - 1

    if support_map is None:
        support_map = get_district_support_map(nation)
    if (category, needed_tier) in support_map:
        return ""

    options = sorted(
        d.get("display_name", d.get("key"))
        for d in _get_cached_district_defs_by_key().values()
        if d.get("category") == category and d.get("tier") == needed_tier
    )
    category_label = category.replace("_", " ").title()
    options_label = " or ".join(options) if options else f"Tier {needed_tier} {category_label}"
    return (
        f"Inactive: requires an active Tier {needed_tier} {category_label} district "
        f"({options_label}) to support this Tier {tier} district."
    )


def check_upgrade_requirements(nation, upgrade_def):
    """Return True if the nation meets all requirements to unlock the given upgrade."""
    reqs = _db_prerequisites_to_requirements(upgrade_def.get("requirements", []))
    return _check_requirements_dict(nation, reqs)


def check_unit_requirements(target, unit_details,
                             _district_def_keys=None, _district_categories=None,
                             _unlocked_units=None):
    """Return True if target meets all requirements to use this unit.

    _district_def_keys / _district_categories: optional pre-computed sets
    passed by callers that check many units against the same nation (e.g.
    calculate_unit_details). Without them this function queries the DB once
    per district per call — 300+ queries across 41 units × 8 districts is
    the dominant hotspot in both change approval and nation page load.
    _unlocked_units: set of unit names granted via unit_access modifiers,
    which bypass all other requirements.
    """
    # Unit access override — bypasses all other requirements
    if _unlocked_units:
        base_name = unit_details.get("base_name", "")
        display_name = unit_details.get("display_name", "")
        if base_name in _unlocked_units or display_name in _unlocked_units:
            return True

    # Imperial units require the nation to be an empire
    if "Imperial" in (unit_details.get("unit_class") or "") and not target.get("empire", False):
        return False

    requirements = unit_details.get("requirements", {})
    meets_requirements = True
    if _district_def_keys is None:
        nation_district_def_keys = {d.get("def_key", "") for d in target.get("districts", []) if isinstance(d, dict) and d.get("def_key")}
    else:
        nation_district_def_keys = _district_def_keys
    if _district_categories is None:
        nation_district_categories = set()
        for dk in nation_district_def_keys:
            dd = _resolve_def({"def_key": dk})
            cat = dd.get("category", "")
            if cat:
                nation_district_categories.add(cat)
    else:
        nation_district_categories = _district_categories

    check_name = False
    check_defensive_pact = False
    check_military_alliance = False

    for requirement, value in requirements.items():
        if requirement == "district":
            has_district = any(
                d in nation_district_def_keys or d in nation_district_categories
                for d in value
            )
            if not has_district:
                meets_requirements = False
        elif requirement == "research":
            technologies = _normalize_technologies(target.get("technologies"))
            for tech in value:
                if not technologies.get(tech, {}).get("researched", False):
                    meets_requirements = False
                    break
        elif requirement == "spell":
            meets_requirements = False
        elif requirement == "artifact":
            nation_id = str(target.get("_id", ""))
            # check_unit_requirements is called once per unit type a nation
            # could recruit — a target with the nation's own _calc_cache
            # already has ruler_ids resolved once for the whole
            # calculate_all_fields call (see _build_nation_calc_cache), so
            # reuse that instead of re-querying characters for the same
            # ruling_nation_org on every single unit with an artifact
            # requirement (measured live on Khanya: 5 separate identical
            # characters.find calls for 5 artifact-gated units).
            _calc_cache = target.get("_calc_cache") or {}
            ruler_ids = _calc_cache.get("ruler_ids")
            if ruler_ids is None:
                ruler_ids = [
                    str(c["_id"])
                    for c in category_data["characters"]["database"].find(
                        {"ruling_nation_org": nation_id}, {"_id": 1}
                    )
                ] if nation_id else []
            for art_val in value:
                if not art_val:
                    # Blank/unknown artifact prerequisite — hide the unit
                    meets_requirements = False
                    break
                if not nation_id:
                    meets_requirements = False
                    break
                if not ruler_ids:
                    meets_requirements = False
                    break
                has_artifact = category_data["artifacts"]["database"].find_one({
                    "owner": {"$in": ruler_ids},
                    "name": art_val,
                    "equipped": True
                })
                if not has_artifact:
                    meets_requirements = False
                    break
        elif requirement == "name":
            check_name = True
        elif requirement == "defensive_pact":
            check_defensive_pact = True
        elif requirement == "military_alliance":
            check_military_alliance = True
        elif requirement == "mercenary":
            meets_requirements = False
        elif requirement == "race":
            nation_id = str(target.get("_id", ""))
            if not nation_id:
                meets_requirements = False
            else:
                has_race = False
                for race_name in value:
                    race_doc = category_data["races"]["database"].find_one(
                        {"name": race_name}, {"_id": 1}
                    )
                    if race_doc:
                        race_id = str(race_doc["_id"])
                        pop = category_data["pops"]["database"].find_one(
                            {"nation": nation_id, "race": race_id}, {"_id": 1}
                        )
                        if pop:
                            has_race = True
                            break
                if not has_race:
                    meets_requirements = False
    
    if check_name or check_defensive_pact or check_military_alliance:
        related = False
        if check_name:
            for name in requirements.get("name", []):
                if name in target.get("name", ""):
                    related = True
        
        if check_defensive_pact:
            defensive_pacts = []
            defensive_pacts = list(mongo.db.diplo_relations.find({"nation_1": str(target.get("_id", "")), "pact_type": {"$eq": "Defensive Pact"}}, {"nation_1": 1, "nation_2": 1}))
            defensive_pacts += list(mongo.db.diplo_relations.find({"nation_2": str(target.get("_id", "")), "pact_type": {"$eq": "Defensive Pact"}}, {"nation_1": 1, "nation_2": 1}))

            # Convert defensive pact IDs to nation objects with names — one
            # batched $in query instead of one find_one per pact partner
            # (this function is called once per unit type being checked, so
            # a nation with several defensive pacts previously re-resolved
            # the same partner names on every single unit).
            partner_ids = []
            for pact in defensive_pacts:
                nid = pact.get("nation_1") if pact.get("nation_1") != str(target.get("_id", "")) else pact.get("nation_2")
                if nid:
                    partner_ids.append(nid)
            defensive_pact_names = set()
            if partner_ids:
                for _n in mongo.db.nations.find(
                    {"_id": {"$in": [ObjectId(nid) for nid in partner_ids]}}, {"name": 1}
                ):
                    defensive_pact_names.add(_n.get("name", "Unknown Nation"))

            for required_defensive_pact in requirements.get("defensive_pact", []):
                if required_defensive_pact in defensive_pact_names:
                    related = True

        if check_military_alliance:
            military_alliances = []
            military_alliances = list(mongo.db.diplo_relations.find({"nation_1": str(target.get("_id", "")), "pact_type": {"$eq": "Military Alliance"}}, {"nation_1": 1, "nation_2": 1}))
            military_alliances += list(mongo.db.diplo_relations.find({"nation_2": str(target.get("_id", "")), "pact_type": {"$eq": "Military Alliance"}}, {"nation_1": 1, "nation_2": 1}))

            # Same batched $in approach as the defensive_pact branch above.
            partner_ids = []
            for alliance in military_alliances:
                nid = alliance.get("nation_1") if alliance.get("nation_1") != str(target.get("_id", "")) else alliance.get("nation_2")
                if nid:
                    partner_ids.append(nid)
            military_alliance_names = set()
            if partner_ids:
                for _n in mongo.db.nations.find(
                    {"_id": {"$in": [ObjectId(nid) for nid in partner_ids]}}, {"name": 1}
                ):
                    military_alliance_names.add(_n.get("name", "Unknown Nation"))

            for required_military_alliance in requirements.get("military_alliance", []):
                if required_military_alliance in military_alliance_names:
                    related = True
        
        if not related:
            meets_requirements = False

    return meets_requirements

MAX_UNIT_RECRUITMENT_DISCOUNT = 0.5


def _nation_in_offensive_war(target):
    """True if the nation is an Attacker in a war that is live this session
    (same liveness check as nation_war_support_tick)."""
    nation_id = str(target.get("_id", "") or "")
    if not nation_id:
        return False
    try:
        gm = mongo.db.global_modifiers.find_one({"name": "global_modifiers"})
        current_session = gm.get("session_counter", 0) if gm else 0
        war_ids = []
        for link in mongo.db.war_links.find({"participant": nation_id, "stance": "Attacker"}, {"war": 1}):
            try:
                war_ids.append(ObjectId(link["war"]))
            except Exception:
                pass
        if not war_ids:
            return False
        for war in mongo.db.wars.find({"_id": {"$in": war_ids}}, {"session_declared": 1, "session_ended": 1}):
            ended = war.get("session_ended")
            if war.get("session_declared", 0) <= current_session and (ended is None or ended >= current_session):
                return True
    except Exception:
        return False
    return False


def _nation_market_unit_discounts(target):
    """[{"label", "land", "naval"}] -- one entry per market the nation belongs
    to whose market_type law grants member_land_unit_discount and/or
    member_naval_unit_discount."""
    entries = []
    nation_id = str(target.get("_id", "") or "")
    if not nation_id:
        return entries
    try:
        market_ids = []
        for link in mongo.db.market_links.find({"member": nation_id}, {"market": 1}):
            try:
                market_ids.append(ObjectId(link["market"]))
            except Exception:
                pass
        if not market_ids:
            return entries
        laws = (category_data.get("markets", {}).get("schema", {}).get("properties", {})
                .get("market_type", {}).get("laws", {}))
        for market in mongo.db.markets.find({"_id": {"$in": market_ids}}, {"name": 1, "market_type": 1}):
            market_type = market.get("market_type", "")
            law = laws.get(market_type, {})
            land = law.get("member_land_unit_discount", 0) or 0
            naval = law.get("member_naval_unit_discount", 0) or 0
            if land or naval:
                entries.append({
                    "label": f"Market: {market.get('name', 'Unknown')} ({market_type})",
                    "land": land,
                    "naval": naval,
                })
    except Exception:
        pass
    return entries


def _recruitment_discount_keys(src, domain, offensive_war):
    """This source's total recruitment discount for a unit domain."""
    value = (src.get("unit_recruitment_discount", 0) or 0) + (src.get(f"{domain}_unit_discount", 0) or 0)
    if offensive_war:
        value += src.get("unit_recruitment_discount_during_offensive_war", 0) or 0
    return value


def calculate_unit_recruitment_discount(target, unit_type, modifier_sources, tagged_sources=None):
    """Return (discount, sources) for a unit type.

    discount: fraction off recruitment cost (positive = cheaper, negative =
    pricier), capped at MAX_UNIT_RECRUITMENT_DISCOUNT. Sums, across all
    modifier sources: unit_recruitment_discount (all units),
    land_unit_discount / naval_unit_discount (support units are Land units),
    unit_recruitment_discount_during_offensive_war (only while the nation is
    an Attacker in a live war), plus market membership's
    member_land_unit_discount / member_naval_unit_discount.

    sources: [{"label", "value"}] naming where the uncapped total came from.
    Labels come from tagged_sources; if those don't add up to the
    modifier_sources total (some source isn't tagged), an "Other" entry
    makes up the difference so the list always sums to the real total.

    Market and war lookups are memoized on the target's _calc_cache, since
    this runs once per unit type."""
    domain = "naval" if unit_type == "naval" else "land"

    cache = target.get("_calc_cache")
    if not isinstance(cache, dict):
        cache = {}
        target["_calc_cache"] = cache
    ctx = cache.get("_recruitment_discount_ctx")
    if ctx is None:
        ctx = {"markets": _nation_market_unit_discounts(target), "offensive_war": None}
        cache["_recruitment_discount_ctx"] = ctx

    needs_war_check = any(src.get("unit_recruitment_discount_during_offensive_war") for src in modifier_sources)
    if needs_war_check and ctx["offensive_war"] is None:
        ctx["offensive_war"] = _nation_in_offensive_war(target)
    offensive_war = bool(needs_war_check and ctx["offensive_war"])

    modifier_total = sum(_recruitment_discount_keys(src, domain, offensive_war) for src in modifier_sources)

    sources = []
    tagged_total = 0
    for ts in tagged_sources or []:
        mods = ts.get("modifiers", {}) or {}
        value = _recruitment_discount_keys(mods, domain, offensive_war)
        if value:
            label = ts.get("label", "Unknown")
            if offensive_war and mods.get("unit_recruitment_discount_during_offensive_war"):
                label += " (incl. offensive war)"
            sources.append({"label": label, "value": value})
            tagged_total += value
    leftover = modifier_total - tagged_total
    if abs(leftover) > 1e-9:
        sources.append({"label": "Other", "value": leftover})

    for m in ctx["markets"]:
        value = m.get(domain, 0)
        if value:
            sources.append({"label": m["label"], "value": value})

    total = sum(s["value"] for s in sources)
    return min(total, MAX_UNIT_RECRUITMENT_DISCOUNT), sources


def _fmt_discount(value):
    pct = round(value * 100, 1)
    pct = int(pct) if pct == int(pct) else pct
    return f"{pct}% off" if value >= 0 else f"+{-pct}% cost"


def _fmt_money(value):
    return f"${int(value) if value == int(value) else value}"


def build_recruitment_cost_breakdown(base_cost, final_cost, discount, sources):
    """Tooltip rows for the nation page's unit Cost cell (rendered by
    context-tooltips.js as "label: value"; "Before Cap"/"Total" rows get a
    separator)."""
    rows = [{"label": "Base", "value": _fmt_money(base_cost)}]
    for s in sources:
        rows.append({"label": s["label"], "value": _fmt_discount(s["value"])})
    uncapped = sum(s["value"] for s in sources)
    if uncapped > discount + 1e-9:
        rows.append({"label": "Before Cap", "value": _fmt_discount(uncapped)})
        rows.append({"label": "Cap", "value": f"{int(MAX_UNIT_RECRUITMENT_DISCOUNT * 100)}% off max"})
    rows.append({"label": "Total", "value": f"{_fmt_money(final_cost)} ({_fmt_discount(discount)})" if discount else _fmt_money(final_cost)})
    return rows


def apply_recruitment_discount(cost, discount):
    """Discounted cost, rounded the same way as upkeep multipliers: up when
    the cost is reduced, down when it is increased."""
    value = cost * (1 - discount)
    if discount > 0:
        return int(math.ceil(value - 1e-9))
    if discount < 0:
        return int(math.floor(value + 1e-9))
    return cost


# The most a district's or city's cost can be reduced, for each resource.
MAX_BUILD_COST_REDUCTION = 0.5


def collect_build_cost_reductions(totals):
    """{"district": {resource: fraction off}, "city": {...}} from a nation's
    summed modifiers, leaving out zeros. "all" applies to every resource.

    Sums the Cost Reduction modifier (json-data/modifier_types.json's
    build_cost_reduction) and the race traits' district_cost / city_cost
    (Industrious, Clumsy), where a negative number means cheaper. Uncapped:
    build_cost caps the sum for each resource."""
    reductions = {}
    resources = next(
        f["options"] for f in json_data["modifier_types"]["build_cost_reduction"]["extra_fields"]
        if f["key"] == "resource"
    )
    for build_type in ("district", "city"):
        by_resource = {}
        for resource in (option["key"] for option in resources):
            value = sum(
                totals.get(f"{applies_to}_{resource}_cost_reduction", 0) or 0
                for applies_to in (build_type, "both")
            )
            if resource == "all":
                value -= totals.get(f"{build_type}_cost", 0) or 0
            if value:
                by_resource[resource] = round(value, 6)
        reductions[build_type] = by_resource
    return reductions


def build_cost(nation, build_type, cost):
    """What a district or city ("district" / "city") costs this nation, from
    its listed cost. Reductions add up, to at most MAX_BUILD_COST_REDUCTION for
    each resource; a reduced amount is rounded up."""
    reductions = ((nation or {}).get("build_cost_reductions") or {}).get(build_type) or {}
    if not reductions:
        return dict(cost or {})
    return {
        resource: apply_recruitment_discount(
            amount,
            min(reductions.get("all", 0) + reductions.get(resource, 0), MAX_BUILD_COST_REDUCTION),
        ) if isinstance(amount, (int, float)) else amount
        for resource, amount in (cost or {}).items()
    }


# The Bastion district: its owner picks up to three unit names, and those units
# get +1 to each of these stats, plus a recruitment discount while the
# district's synergy is active.
BASTION_KEY = "bastion"
BASTION_UNIT_FIELDS = ("unit_slot_1", "unit_slot_2", "unit_slot_3")
BASTION_UNIT_STATS = ("damage", "retaliation_damage", "hp", "morale", "speed")
BASTION_RECRUITMENT_DISCOUNT = 0.25


def bastion_unit_names(district):
    """The unit names picked in a Bastion's slots, each listed once."""
    if not isinstance(district, dict) or district.get("def_key") != BASTION_KEY:
        return []
    return list(dict.fromkeys(district[f] for f in BASTION_UNIT_FIELDS if district.get(f)))


def _collect_bastion_bonuses(target, law_totals):
    """{unit name: {"stats": [tagged source], "discounts": [discount source]}}
    for the units picked in the nation's active Bastions. Names are
    load_db_units() keys, so a name used in several eras includes the era."""
    bonuses = {}
    for district in target.get("districts") or []:
        names = bastion_unit_names(district)
        if not names or get_district_inactive_reason(target, district):
            continue
        dd = _resolve_def(district)
        if not dd:
            continue

        # Same rules as DistrictAdapter.collect: the tile's node decides, or
        # anywhere in territory for nomads.
        territory_nodes = nomad_territory_node_types(target, law_totals)
        node_map = (target.get("_calc_cache") or {}).get("district_node_map") or {}
        node = node_map.get(district.get("_id", "")) or district.get("node", "")
        nodes = territory_nodes if territory_nodes is not None else ({node} if node else set())
        synergy_active = any(territory_synergy_applies(s.get("requirement", ""), nodes) for s in dd.get("synergies") or [])

        label = f"{dd.get('display_name', 'Bastion')} (Chosen Unit)"
        for name in names:
            entry = bonuses.setdefault(name, {"stats": [], "discounts": []})
            entry["stats"].append({"label": label, "modifiers": {f"unit_{stat}": 1 for stat in BASTION_UNIT_STATS}})
            if synergy_active:
                entry["discounts"].append({"label": f"{label} Synergy", "value": BASTION_RECRUITMENT_DISCOUNT})
    return bonuses


def calculate_unit_details(target, unit_type, modifier_totals, district_totals, tech_totals, city_totals, law_totals, external_modifiers_total, schema=None, district_details=None, tagged_sources=None):
    unit_details = load_db_units(unit_type)

    modifier_sources = [modifier_totals, district_totals, city_totals, tech_totals, law_totals, external_modifiers_total]
    if tagged_sources is None:
        tagged_sources = _build_unit_tagged_sources(target, schema or {}, district_details or {})
    general_resources = json_data["general_resources"]
    general_resources = [resource["key"] for resource in general_resources]
    unique_resources = json_data["unique_resources"]
    unique_resources = [resource["key"] for resource in unique_resources]

    # Pre-compute district sets once for the whole unit loop instead of
    # re-querying district_defs once per district per unit (was ~300 DB
    # queries per calculate_unit_details call for nations with many districts).
    _district_def_keys = {
        d.get("def_key", "")
        for d in target.get("districts", [])
        if isinstance(d, dict) and d.get("def_key")
    }
    _district_categories = set()
    for dk in _district_def_keys:
        dd = _resolve_def({"def_key": dk})
        cat = dd.get("category", "")
        if cat:
            _district_categories.add(cat)

    # Collect unit access overrides (unit_access modifier bypasses all requirements)
    _unlocked_units = set()
    for src in modifier_sources:
        for k, v in src.items():
            if k.startswith("unit_access_") and v > 0:
                _unlocked_units.add(k[len("unit_access_"):])

    recruitment_discount, recruitment_discount_sources = calculate_unit_recruitment_discount(
        target, unit_type, modifier_sources, tagged_sources)
    bastion_bonuses = _collect_bastion_bonuses(target, law_totals)

    new_unit_details = {}
    for unit, details in unit_details.items():
        if check_unit_requirements(target, details, _district_def_keys, _district_categories, _unlocked_units):
            new_details = copy.deepcopy(details)
            has_name_req = bool(details.get("requirements", {}).get("name"))
            all_resource_upkeep = 0
            all_resource_upkeep_multiplier = 1
            for source in modifier_sources:
                for modifier, value in source.items():
                    if modifier.startswith(unit) or modifier.startswith("unit") or modifier.startswith(unit_type + "_unit") or (modifier.startswith("imperial_unit") and new_details.get("upkeep", {}).get("prestige", 0) > 0) or (modifier.startswith("unique_imperial_unit") and has_name_req and new_details.get("upkeep", {}).get("prestige", 0) > 0):
                        resource = modifier.replace(unit + "_", "").replace("unique_imperial_unit_", "").replace("imperial_unit_", "").replace(unit_type + "_unit_", "").replace("unit_", "").replace("_upkeep", "")
                        if resource != "resource" and modifier.endswith("upkeep"):
                            new_details.setdefault("upkeep", {})[resource] = new_details.get("upkeep", {}).get(resource, 0) + value
                        elif modifier.endswith("resource_upkeep"):
                            all_resource_upkeep = all_resource_upkeep + value
                        elif modifier.endswith("resource_upkeep_mult"):
                            all_resource_upkeep_multiplier = all_resource_upkeep_multiplier * value
            
            original_details = copy.deepcopy(new_details)

            for resource in original_details.get("upkeep", {}):
                if (resource in general_resources or resource in unique_resources) and new_details.get("upkeep", {}).get(resource, 0) <= 0:
                    del new_details["upkeep"][resource]
                elif resource in general_resources or resource in unique_resources:
                    new_upkeep = new_details["upkeep"][resource]
                    new_upkeep += all_resource_upkeep
                    new_upkeep = new_upkeep * all_resource_upkeep_multiplier
                    if all_resource_upkeep_multiplier < 1:
                        new_upkeep = int(math.ceil(new_upkeep))
                    elif all_resource_upkeep_multiplier > 1:
                        new_upkeep = int(math.floor(new_upkeep))
                    else:
                        new_upkeep = int(round(new_upkeep))
                    new_details["upkeep"][resource] = new_upkeep

            _base_money_cost = (new_details.get("recruitment_cost") or {}).get("money")
            # load_db_units(unit_type) only adds the era when the name repeats
            # within that type, but the picks come from the list of all types.
            _bastion = (bastion_bonuses.get(unit)
                        or bastion_bonuses.get(f"{new_details.get('era')} {new_details.get('base_name')}")
                        or {"stats": [], "discounts": []})
            if _base_money_cost is not None:
                _discount, _discount_sources = recruitment_discount, recruitment_discount_sources
                if _bastion["discounts"]:
                    _discount_sources = recruitment_discount_sources + _bastion["discounts"]
                    _discount = min(sum(s["value"] for s in _discount_sources), MAX_UNIT_RECRUITMENT_DISCOUNT)
                    # Bastion costs round to the nearest whole number (.5 up)
                    _final_cost = int(math.floor(_base_money_cost * (1 - _discount) + 0.5 + 1e-9))
                else:
                    _final_cost = apply_recruitment_discount(_base_money_cost, _discount)
                new_details["base_recruitment_cost"] = {"money": _base_money_cost}
                new_details["recruitment_discount"] = _discount
                new_details["recruitment_cost"] = {"money": _final_cost}
                new_details["recruitment_cost_breakdown"] = build_recruitment_cost_breakdown(
                    _base_money_cost, _final_cost, _discount, _discount_sources)

            new_details["effective_stats"], new_details["stat_breakdown"] = _apply_unit_stat_modifiers(
                new_details["base_stats"],
                new_details.get("unit_type", ""),
                new_details.get("is_support", False),
                new_details.get("is_magical", False),
                {"melee": new_details.get("melee", False), "ranged": new_details.get("ranged", False), "cavalry": new_details.get("cavalry", False)},
                new_details.get("base_name", ""),
                tagged_sources + _bastion["stats"],
            )

            new_unit_details[unit] = new_details

    return new_unit_details

def _modifier_source_active(obj):
    """Whether a linked modifier source (artifact, wonder, etc.) is currently
    contributing its effects to whatever it's linked to. Different source
    types use different field names for the same on/off toggle -- artifacts
    use "equipped" (you can carry one unequipped), wonders use "active"
    ("equipped" doesn't make sense for a fixed structure) -- but either one
    defaults to True when absent, and the object stays active unless the
    specific field it uses is explicitly set False."""
    return obj.get("equipped", True) and obj.get("active", True)


def _memo_linked_find(link_cache, collection, query):
    """Memoize mongo.db[collection].find(query) within one
    calculate_all_fields call. collect_external_requirements and
    _collect_external_labeled independently walk the exact same
    external_calculation_requirements schema for the exact same target —
    one to sum flat modifier totals, the other to build labeled tooltip
    sources — and so issue the exact same linked-collection reads twice
    over (measured live on Khanya: 5 duplicate markets.find calls alone).
    `link_cache` is a plain dict callers create once per calculate_all_fields
    call and pass to both; None (the default, for direct callers/tests that
    don't pass one) disables memoization entirely rather than changing
    behavior."""
    if link_cache is None:
        return list(mongo.db[collection].find(query))
    key = ("find", collection, tuple(sorted(query.items())))
    if key not in link_cache:
        link_cache[key] = list(mongo.db[collection].find(query))
    return link_cache[key]


def _memo_linked_find_one(link_cache, collection, object_id):
    """Same memoization as _memo_linked_find, for the find_one({"_id": ...})
    lookups in the same two functions.

    object_id may be a sentinel string like "None" or "Unknown" (used in
    several schemas for an unset link) rather than an actual ObjectId
    string, so invalid ids are treated as "nothing linked" instead of
    raising."""
    if not ObjectId.is_valid(object_id):
        return None
    if link_cache is None:
        return mongo.db[collection].find_one({"_id": ObjectId(object_id)})
    key = ("find_one", collection, str(object_id))
    if key not in link_cache:
        link_cache[key] = mongo.db[collection].find_one({"_id": ObjectId(object_id)})
    return link_cache[key]


def collect_external_requirements(target, schema, target_data_type, _link_cache=None):
    external_reqs = schema.get("external_calculation_requirements", {})
    collected_modifiers = []

    # Add global modifiers
    _gm_sd = json_data.get("scope_definitions", {})
    from calculations.source_adapters import _resolve_modifier_type as _rmt_gm
    global_modifiers = _memo_linked_find(_link_cache, "global_modifiers", {})
    for global_mod in global_modifiers:
        for modifier in global_mod.get("external_modifiers", []):
            if modifier.get("type") == target_data_type:
                key = modifier.get("modifier", "")
                val = modifier.get("value", 0)
                scaling = modifier.get("scaling", "flat")
                scaling_x = float(modifier.get("scaling_x") or 1)
                scaling_extra = modifier.get("scaling_extra") or ""
                if scaling and scaling != "flat":
                    val = val * get_scaling_multiplier(scaling, target, scaling_x=scaling_x, scaling_extra=scaling_extra)
                collected_modifiers.append({key: val})
        for modifier in global_mod.get("modifiers", []):
            scope = modifier.get("scope", "")
            if scope and _gm_sd.get(scope, {}).get("target_type", "") == target_data_type:
                field = _rmt_gm(modifier)
                val = modifier.get("value", 0)
                scaling = modifier.get("scaling", "flat")
                scaling_x = float(modifier.get("scaling_x") or 1)
                scaling_extra = modifier.get("scaling_extra") or ""
                if scaling and scaling != "flat":
                    val = val * get_scaling_multiplier(scaling, target, scaling_x=scaling_x, scaling_extra=scaling_extra)
                if field and val:
                    collected_modifiers.append({field: val})

    for field, required_fields in external_reqs.items():
        field_schema = schema["properties"].get(field, {})

        collections = field_schema.get("collections")
        if not collections:
            continue

        # Handle new format with modifier_prefix
        modifier_prefix = None
        fields_as_modifiers = []
        required_scope = None
        if isinstance(required_fields, dict):
            modifier_prefix = required_fields.get("modifier_prefix")
            fields_as_modifiers = required_fields.get("fields_as_modifiers", [])
            # Restricts a "modifiers" requirement to entries with this exact
            # scope — needed whenever the linked entity is the SAME type as
            # the target (e.g. collecting a nation's own scope-based
            # modifiers from its overlord) and could otherwise have several
            # scopes all sharing the same target_type (nation_self AND
            # nation_vassals both target "nation"), which the plain
            # target_type check below can't tell apart.
            required_scope = required_fields.get("required_scope")
            required_fields = required_fields.get("fields", [])

        if required_fields is None:
            required_fields = []
        elif not isinstance(required_fields, list):
            required_fields = [required_fields]

        # Skip expensive linked-object scans when no fields are requested.
        if not required_fields and not fields_as_modifiers:
            continue

        for collection in collections:
            linked_object_schema = category_data.get(collection, {}).get("schema", {})

            # Handle indirect links through join tables
            if field_schema.get("linkCollection") and field_schema.get("linkQueryTarget"):
                link_collection = field_schema["linkCollection"]
                link_query_target = field_schema["linkQueryTarget"]
                query_target = field_schema.get("queryTarget")
                
                if query_target:
                    # Find all links in the join table
                    links = _memo_linked_find(_link_cache, link_collection, {link_query_target: str(target.get("_id", ""))})

                    for link in links:
                        # Check the link object itself for modifiers
                        collected_modifiers.extend(collect_external_modifiers_from_object(link, required_fields, category_data.get(link_collection, {}).get("schema", {}), target_data_type, modifier_prefix, fields_as_modifiers, target=target, required_scope=required_scope))

                        # Get the target object and check it too
                        if query_target in link:
                            target_id = link[query_target]
                            target_object = _memo_linked_find_one(_link_cache, collection, target_id)
                            if target_object:
                                collected_modifiers.extend(collect_external_modifiers_from_object(target_object, required_fields, linked_object_schema, target_data_type, modifier_prefix, fields_as_modifiers, target=target, required_scope=required_scope))

            elif field_schema.get("queryTargetAttribute"):
                query_target = field_schema["queryTargetAttribute"]
                linked_objects = []

                if "_id" in target:
                    linked_objects = _memo_linked_find(_link_cache, collection, {query_target: str(target.get("_id", ""))})

                for object in linked_objects:
                    if _modifier_source_active(object):
                        collected_modifiers.extend(collect_external_modifiers_from_object(object, required_fields, linked_object_schema, target_data_type, modifier_prefix, fields_as_modifiers, target=target, required_scope=required_scope))
            else:
                object_id = target.get(field)
                if not object_id:
                    continue

                object = _memo_linked_find_one(_link_cache, collection, object_id)
                if not object:
                    continue
                collected_modifiers.extend(collect_external_modifiers_from_object(object, required_fields, linked_object_schema, target_data_type, modifier_prefix, fields_as_modifiers, target=target, required_scope=required_scope))

    return collected_modifiers

def collect_external_modifiers_from_object(object, required_fields, linked_object_schema, target_data_type, modifier_prefix=None, fields_as_modifiers=[], target=None, required_scope=None):
    collected_modifiers = []
    _outer_schema = linked_object_schema  # preserve original schema for the fields_as_modifiers pass

    for req_field in required_fields:
        if isinstance(req_field, dict):
            for key, value in req_field.items():
                req_field_schema = _outer_schema["properties"].get(key, {})
                collections = req_field_schema.get("collections")
                if not collections:
                    continue

                for collection in collections:
                    nested_schema = category_data.get(collection, {}).get("schema", {})

                    # Handle indirect links through join tables
                    if req_field_schema.get("linkCollection") and req_field_schema.get("linkQueryTarget"):
                        link_collection = req_field_schema["linkCollection"]
                        link_query_target = req_field_schema["linkQueryTarget"]
                        query_target = req_field_schema.get("queryTarget")

                        if query_target:
                            # Find all links in the join table
                            links = list(mongo.db[link_collection].find({link_query_target: str(object["_id"])}))

                            for link in links:
                                # Check the link object itself for modifiers
                                collected_modifiers.extend(collect_external_modifiers_from_object(link, value, category_data.get(link_collection, {}).get("schema", {}), target_data_type, modifier_prefix, target=target, required_scope=required_scope))

                                # Get the target object and check it too
                                if query_target in link:
                                    target_id = link[query_target]
                                    target_object = mongo.db[collection].find_one({"_id": ObjectId(target_id)})
                                    if target_object:
                                        collected_modifiers.extend(collect_external_modifiers_from_object(target_object, value, nested_schema, target_data_type, modifier_prefix, target=target, required_scope=required_scope))

                    elif req_field_schema.get("queryTargetAttribute"):
                        query_target = req_field_schema["queryTargetAttribute"]
                        linked_objects = list(mongo.db[collection].find({query_target: str(object["_id"])}))
                        for nested_obj in linked_objects:
                            if _modifier_source_active(nested_obj):
                                collected_modifiers.extend(collect_external_modifiers_from_object(nested_obj, value, nested_schema, target_data_type, modifier_prefix, target=target, required_scope=required_scope))
            continue
        else:
            req_field_schema = linked_object_schema["properties"].get(req_field, {})
            if req_field in object:
                field_type = linked_object_schema["properties"].get(req_field, {}).get("bsonType")

                if field_type == "array" and req_field == "external_modifiers":
                    for modifier in object[req_field]:
                        if modifier.get("type") == target_data_type:
                            key = modifier.get("modifier", "")
                            val = modifier.get("value", 0)
                            scaling = modifier.get("scaling", "flat")
                            scaling_x = float(modifier.get("scaling_x") or 1)
                            scaling_extra = modifier.get("scaling_extra") or ""
                            if scaling and scaling != "flat" and target is not None:
                                val = val * get_scaling_multiplier(scaling, target, scaling_x=scaling_x, scaling_extra=scaling_extra)
                            collected_modifiers.append({key: val})

                elif field_type == "array" and req_field == "modifiers":
                    _sd = json_data.get("scope_definitions", {})
                    _mtype_data = json_data.get("modifier_types", {})
                    from calculations.source_adapters import _resolve_modifier_type as _rmt, _is_terrain_rule as _itr
                    for modifier in object[req_field]:
                        if _itr(modifier):
                            continue  # terrain rules handled separately
                        scope = modifier.get("scope", "")
                        if required_scope:
                            # This requirement only wants ONE specific scope (e.g.
                            # nation_vassals on an overlord) — a plain target_type
                            # check isn't enough here because the linked object is
                            # the SAME entity type as the target and can have
                            # several scopes that all share that target_type (e.g.
                            # nation_self and nation_vassals both target "nation"),
                            # which would otherwise leak the overlord's OWN
                            # self-scoped modifiers into every vassal's calculation.
                            if scope != required_scope:
                                continue
                        elif scope:
                            # Scoped modifier: must match target_data_type
                            if _sd.get(scope, {}).get("target_type", "") != target_data_type:
                                continue
                        else:
                            # No scope: use applicable_to from the modifier_type definition
                            # to filter (same approach as collect_modifiers, which keeps
                            # no-scope modifiers for the nation's own modifiers array).
                            mod_type = modifier.get("modifier_type", "")
                            if mod_type:
                                applicable_to = _mtype_data.get(mod_type, {}).get("applicable_to", [])
                                if applicable_to and target_data_type not in applicable_to:
                                    continue
                        # "All Attributes" (extra field sourced from "attributes",
                        # value literally "attribute") must expand into all six
                        # stat fields — mirrors sum_modifier_totals's identical
                        # expand_all_attrs handling for a nation/character's own
                        # modifiers array. Without this, _resolve_modifier_type
                        # substitutes the literal string "attribute" into the
                        # {attribute}/{attribute}_cap template, producing a bogus
                        # "attribute"/"attribute_cap" field that nothing reads —
                        # e.g. an equipped artifact's "+1 to all attributes"
                        # modifier would silently do nothing.
                        mod_type = modifier.get("modifier_type", "")
                        type_def = _mtype_data.get(mod_type, {})
                        expand_all_attrs = any(
                            ef.get("source") == "attributes" and str(modifier.get(ef["key"]) or "") == "attribute"
                            for ef in type_def.get("extra_fields", [])
                        )
                        field = _rmt(modifier)
                        val = modifier.get("value", 0)
                        if val and (field or expand_all_attrs):
                            scaling = modifier.get("scaling", "flat")
                            scaling_x = float(modifier.get("scaling_x") or 1)
                            scaling_extra = modifier.get("scaling_extra") or ""
                            if scaling and scaling != "flat" and target is not None:
                                val = val * get_scaling_multiplier(scaling, target, scaling_x=scaling_x, scaling_extra=scaling_extra)
                            if expand_all_attrs:
                                for stat in _ALL_CHAR_STATS:
                                    expanded = field.replace("attribute", stat)
                                    if expanded:
                                        collected_modifiers.append({expanded: val})
                            elif field:
                                collected_modifiers.append({field: val})

                elif field_type == "enum" and req_field_schema.get("laws"):
                    law_modifiers = req_field_schema["laws"].get(object[req_field], {})
                    for key, value in law_modifiers.items():
                        # Check for custom prefix first
                        found_modifier = False
                        if modifier_prefix and key.startswith(f"{modifier_prefix}_{target_data_type}_"):
                            modifier = key.replace(f"{modifier_prefix}_{target_data_type}_", "")
                            found_modifier = True
                        # Fall back to standard target_data_type prefix
                        elif key.startswith(f"{target_data_type}_"):
                            modifier = key.replace(f"{target_data_type}_", "")
                            found_modifier = True
                        if found_modifier:
                            if "_per_market_tier" in modifier:
                                if linked_object_schema.get("properties", {}).get("tier", {}).get("laws", {}).get(object.get("tier", "I"), {}).get("market_tier_multiplier", 1) > 0:
                                    value *= linked_object_schema.get("properties", {}).get("tier", {}).get("laws", {}).get(object.get("tier", "I"), {}).get("market_tier_multiplier", 1)
                                    modifier = modifier.replace("_per_market_tier", "")
                                elif "market" in linked_object_schema.get("properties", {}):
                                    market = mongo.db["markets"].find_one({"_id": ObjectId(object["market"])})
                                    if market:
                                        value *= category_data["markets"]["schema"]["properties"].get("tier", {}).get("laws", {}).get(market.get("tier", "I"), {}).get("market_tier_multiplier", 1)
                                        modifier = modifier.replace("_per_market_tier", "")
                            if "_per_member" in modifier:
                                member_count = mongo.db["market_links"].count_documents({"market": str(object["_id"])})
                                value *= member_count
                                modifier = modifier.replace("_per_member", "")
                            collected_modifiers.append({modifier: value})

                elif field_type == "array" and req_field == "modifiers":
                    for modifier in object[req_field]:
                        # Check for custom prefix first
                        if modifier_prefix and modifier.get("field").startswith(f"{modifier_prefix}_{target_data_type}_"):
                            field = modifier["field"].replace(f"{modifier_prefix}_{target_data_type}_", "")
                            collected_modifiers.append({field: modifier["value"]})
                        # Fall back to standard target_data_type prefix
                        if modifier.get("field").startswith(target_data_type + "_"):
                            field = modifier["field"].replace(target_data_type + "_", "")
                            collected_modifiers.append({field: modifier["value"]})
                
                elif field_type == "array" and (req_field == "positive_titles" or req_field == "negative_titles"):
                    calculated_title_modifiers = calculate_title_modifiers(object[req_field], target_data_type, linked_object_schema["properties"])
                    for key, value in calculated_title_modifiers.items():
                        #calculate_title_modifers already filters based on the prefix
                        collected_modifiers.append({key: value})
                
                elif field_type == "json_resource_enum" and req_field == "node":
                    collected_modifiers.append({object[req_field] + "_nodes": 1})
    
    for field in fields_as_modifiers:
        full_modifier = modifier_prefix + "_" + field
        if full_modifier in object:
            collected_modifiers.append({field: object[full_modifier]})

    return collected_modifiers

def calculate_effective_territory_modifiers(target, schema_properties):
    effective_territory = int(target.get("effective_territory", 0))
    current_territory = int(target.get("current_territory", 0))

    over_capacity = current_territory - effective_territory

    modifiers = {}

    gov_type = target.get("government_type", "Unknown")
    nomadic = schema_properties.get("government_type", {}).get("laws", {}).get(gov_type, {}).get("nomadic", 0)

    if nomadic > 0:
        return modifiers

    if over_capacity >= 30:
        modifiers["karma"] = -8
        modifiers["stability_loss_chance"] = 1.0
        modifiers["land_attack"]   = -3
        modifiers["land_defense"]  = -3
        modifiers["naval_attack"]  = -3
        modifiers["naval_defense"] = -3
    elif over_capacity >= 20:
        modifiers["karma"] = -6
        modifiers["stability_loss_chance"] = 0.5
        modifiers["land_attack"]   = -2
        modifiers["land_defense"]  = -2
        modifiers["naval_attack"]  = -2
        modifiers["naval_defense"] = -2
    elif over_capacity >= 10:
        modifiers["karma"] = -4
        modifiers["stability_loss_chance"] = 0.3
        modifiers["land_attack"]   = -1
        modifiers["land_defense"]  = -1
        modifiers["naval_attack"]  = -1
        modifiers["naval_defense"] = -1
    elif over_capacity >= 5:
        modifiers["karma"] = -2
        modifiers["stability_loss_chance"] = 0.2
        modifiers["land_attack"]   = -1
        modifiers["land_defense"]  = -1
        modifiers["naval_attack"]  = -1
        modifiers["naval_defense"] = -1
    elif over_capacity > 0:
        modifiers["karma"] = -2
        modifiers["stability_loss_chance"] = 0.1

    return modifiers

def calculate_route_capacity_modifiers(target):
    road_capacity = int(target.get("route_capacity", 0) or target.get("road_capacity", 0))
    current_territory = int(target.get("road_usage", 0))

    over_capacity = current_territory - road_capacity

    modifiers = {}

    if over_capacity >= 20:
        scale = 1 + (over_capacity - 20) // 10
        modifiers["wood_consumption"]  = scale
        modifiers["stone_consumption"] = scale
        modifiers["mount_consumption"] = scale
    elif over_capacity >= 10:
        modifiers["wood_consumption"]  = 1
        modifiers["stone_consumption"] = 1
    elif over_capacity > 0:
        modifiers["wood_consumption"]  = 1
    
    return modifiers

def calculate_effective_pop_capacity_modifiers(target):
    effective_pop_capacity = int(target.get("effective_pop_capacity", 0))
    pop_count = int(target.get("pop_count", 0))
    excess = max(0, pop_count - effective_pop_capacity)

    if excess <= 0:
        return {}

    return {
        "stability_loss_chance": 0.25 * excess,
        "food_consumption":      float(excess),
        "pop_flee_chance":       0.05 * excess,
    }

_ALL_CHAR_STATS = ["rulership", "cunning", "charisma", "prowess", "magic", "strategy"]

def sum_modifier_totals(modifiers, target=None):
    totals = {}
    modifier_types_data = json_data.get("modifier_types", {})
    for m in modifiers:
        modifier_type = m.get("modifier_type", "")
        expand_all_attrs = False
        if modifier_type and modifier_type in modifier_types_data:
            type_def = modifier_types_data[modifier_type]
            if type_def.get("is_terrain_rule"):
                continue  # terrain rules are handled separately in collect_territory_terrain
            field = type_def.get("field_template", modifier_type)
            for extra_field in type_def.get("extra_fields", []):
                key = extra_field["key"]
                _raw = m.get(key)
                val = "" if _raw is None else str(_raw)
                if extra_field.get("source") == "attributes" and val == "attribute":
                    expand_all_attrs = True
                field = field.replace(f"{{{key}}}", val)
        else:
            # Backwards compat: old format stored with "field" or "key"
            field = m.get("field", m.get("key", modifier_type))
        value = m.get("value", 0)

        # Conditional modifier: skip if condition is not met
        condition_scaling = m.get("condition_scaling") or ""
        if condition_scaling and target is not None:
            try:
                cond_x     = float(m.get("condition_scaling_x") or 1)
                cond_extra = m.get("condition_scaling_extra") or ""
                cond_op    = m.get("condition_operator") or ">="
                cond_val   = float(m.get("condition_value") or 0)
                actual     = get_scaling_multiplier(condition_scaling, target, scaling_x=cond_x, scaling_extra=cond_extra)
                met = (
                    (cond_op == ">="  and actual >= cond_val) or
                    (cond_op == ">"   and actual >  cond_val) or
                    (cond_op == "<="  and actual <= cond_val) or
                    (cond_op == "<"   and actual <  cond_val) or
                    (cond_op == "=="  and actual == cond_val)
                )
                if not met:
                    continue
            except Exception:
                continue

        scaling = m.get("scaling", "flat")
        scaling_x = float(m.get("scaling_x") or 1)
        scaling_extra = m.get("scaling_extra") or ""
        if scaling and scaling != "flat" and target is not None:
            raw_value = value
            value = value * get_scaling_multiplier(scaling, target, scaling_x=scaling_x, scaling_extra=scaling_extra)
        max_value = m.get("max_value")
        if max_value is not None:
            try:
                value = min(value, float(max_value))
            except (TypeError, ValueError):
                pass
        if expand_all_attrs:
            for stat in _ALL_CHAR_STATS:
                expanded = field.replace("attribute", stat)
                if expanded:
                    totals[expanded] = totals.get(expanded, 0) + value
        elif field:
            totals[field] = totals.get(field, 0) + value
    return totals

def sum_law_totals(laws):
    totals = {}
    for law in laws:
        for key, value in law.items():
            if key.startswith('_'):
                continue
            totals[key] = totals.get(key, 0) + value
    return totals

def sum_district_totals(districts):
    totals = {}
    for d in districts:
        for key, value in d.items():
            totals[key] = totals.get(key, 0) + value
    return totals

def sum_city_totals(cities):
    totals = {}
    for d in cities:
        for key, value in d.items():
            totals[key] = totals.get(key, 0) + value
    return totals

def sum_job_totals(target, jobs_assigned, job_details):
    if not jobs_assigned:
        return {}

    totals = {}
    original_job_details = json_data["jobs"]
    general_resources = json_data["general_resources"]
    general_resources = [resource["key"] for resource in general_resources]
    unique_resources = json_data["unique_resources"]
    unique_resources = [resource["key"] for resource in unique_resources]

    for job, count in jobs_assigned.items():
        original_job_production = original_job_details.get(job, {}).get("production", {})
        original_job_upkeep = original_job_details.get(job, {}).get("upkeep", {})
        for field, val in job_details.get(job, {}).get("production", {}).items():
            round_result = False
            if field == "money":
                field = "money_income"
                round_result = True
            elif field in general_resources or field in unique_resources:
                field = field + "_production"
                round_result = True

            if job == "astronomer":
                pop_count = compute_pop_count("pop_count", target, 0, {}, {})
                if count == pop_count:
                    count += 6
                elif count > pop_count / 2:
                    count += 3
            
            total_value = val * count

            # Enforce total production caps from job_resource_replacement
            _caps = job_details.get(job, {}).get("_production_caps", {})
            _raw_field = field.replace("_production", "") if field.endswith("_production") else field
            if _raw_field in _caps:
                total_value = min(total_value, _caps[_raw_field])

            if round_result:
                if val > original_job_production.get(field, 0):
                    total_value = int(math.floor(total_value))
                elif val < original_job_production.get(field, 0):
                    total_value = int(math.ceil(total_value))
                else:
                    total_value = int(round(total_value))

            totals[field] = totals.get(field, 0) + total_value

        for field, val in job_details.get(job, {}).get("upkeep", {}).items():
            if field == "money":
                field = "money_income"
                val = -val
            elif field in general_resources or field in unique_resources:
                field = field + "_consumption"
            else:
                val = -val
            
            total_value = val * count
            
            if val > original_job_upkeep.get(field, 0):
                total_value = int(math.floor(total_value))
            elif val < original_job_upkeep.get(field, 0):
                total_value = int(math.ceil(total_value))
            else:
                total_value = int(round(total_value))

            totals[field] = totals.get(field, 0) + total_value
        
    return totals

def sum_all_unit_totals(land_units_assigned, land_unit_details, naval_units_assigned, naval_unit_details, support_units_assigned, support_unit_details):
    totals = {}
    for unit_totals in [
        sum_unit_totals(land_units_assigned, land_unit_details),
        sum_unit_totals(naval_units_assigned, naval_unit_details),
        sum_unit_totals(support_units_assigned, support_unit_details),
    ]:
        for key, value in unit_totals.items():
            totals[key] = totals.get(key, 0) + value
    return totals

def _unit_upkeep_resource_keys():
    return {
        resource["key"]
        for resource in json_data["general_resources"] + json_data["unique_resources"]
    }


def unit_upkeep_totals(unit, count, unit_details, original_unit_details, resource_keys):
    """{field: amount} that `count` of one unit's upkeep adds to the nation's
    totals: resources as {resource}_consumption, money as negative
    money_income, prestige as negative prestige_gain, anything else as a
    negative of itself. Used by sum_unit_totals for the real totals and by
    the breakdowns, so their per-unit lines always add up to the totals."""
    original_unit_upkeep = original_unit_details.get(unit, {}).get("upkeep", {})
    totals = {}
    for field, val in unit_details.get(unit, {}).get("upkeep", {}).items():
        if field == "money":
            field = "money_income"
            val = -val
        elif field == "prestige":
            field = "prestige_gain"
            val = -val
        elif field in resource_keys:
            field = field + "_consumption"
        else:
            val = -val

        total_value = val * count

        if val > original_unit_upkeep.get(field, 0):
            total_value = int(math.floor(total_value))
        elif val < original_unit_upkeep.get(field, 0):
            total_value = int(math.ceil(total_value))
        else:
            total_value = int(round(total_value))

        totals[field] = totals.get(field, 0) + total_value
    return totals


def sum_unit_totals(units_assigned, unit_details):
    if not units_assigned:
        return {}

    original_unit_details = load_db_units()
    resource_keys = _unit_upkeep_resource_keys()

    totals = {}
    for unit, count in units_assigned.items():
        for field, total_value in unit_upkeep_totals(unit, count, unit_details, original_unit_details, resource_keys).items():
            totals[field] = totals.get(field, 0) + total_value
    
    return totals

def sum_external_modifier_totals(external_modifiers):
    totals = {}
    for modifier in external_modifiers:
        for field, val in modifier.items():
            totals[field] = totals.get(field, 0) + val
    return totals

def calculate_karma_from_negative_stockpiles(target, overall_total_modifiers, calculated_values, schema_properties):
    """Penalize karma based on projected storage AFTER the next tick (current
    storage + this session's net production/resource_excess), not merely
    storage that's already negative right now — a nation about to run a
    resource dry should feel it before the deficit actually lands, and one
    that's already producing enough to climb back out shouldn't keep getting
    punished for a hole it's actively filling.

    Must run after resource_excess is finalized (calculate_all_fields computes
    it via the generic calculated-fields pass, and again in the food-shortage
    branch above), and mutates overall_total_modifiers directly rather than
    modifier_totals — the karma field's own compute_field call already ran by
    this point, so karma is explicitly recomputed here to pick up the change.
    """
    if not target.get("has_player"):  # Only apply to player nations
        return

    resource_excess = calculated_values.get("resource_excess", {}) or {}
    storage = target.get("resource_storage", {}) or {}

    penalty = 0
    for resource in json_data["general_resources"] + json_data["unique_resources"]:
        key = resource["key"]
        if key == "research":
            continue
        projected = storage.get(key, 0) + resource_excess.get(key, 0)
        if projected < 0:
            penalty += projected

    if penalty:
        overall_total_modifiers["karma"] = overall_total_modifiers.get("karma", 0) + penalty
        calculated_values["karma"] = compute_field(
            "karma", target, schema_properties.get("karma", {}).get("base_value", 0),
            schema_properties.get("karma", {}), overall_total_modifiers
        )
        target["karma"] = calculated_values["karma"]

def parse_meta_modifiers(target, overall_total_modifiers):
    meta_mods = json_data["meta_mods"]
    for mod_key, mod_details in meta_mods.items():
        if overall_total_modifiers.get(mod_key, 0) > 0:
            for field, value in mod_details.get("modifiers", {}).items():
                overall_total_modifiers[field] = overall_total_modifiers.get(field, 0) + value
    return overall_total_modifiers


_TRIBUTE_RESOURCES = ["food", "wood", "stone"]


def _calc_tribute(pop_count, vassal_type, overall_total_modifiers):
    """Return {resource: tribute_amount} for a vassal, one entry per _TRIBUTE_RESOURCES.

    Base: max(1, pops // 10).  Tributary doubles base and minimum.
    Modifiers: vassal_tribute_flat / vassal_tribute_multiplier apply to all tribute
               resources; vassal_tribute_flat_{resource} / vassal_tribute_multiplier_{resource}
               apply to that resource only, stacking additively with the all-resource ones.
    """
    base = max(1, pop_count // 10)
    if vassal_type == "Tributary":
        amount = max(2, base * 2)
    else:
        amount = base
    global_flat = overall_total_modifiers.get("vassal_tribute_flat", 0)
    global_mult = overall_total_modifiers.get("vassal_tribute_multiplier", 0)
    result = {}
    for resource in _TRIBUTE_RESOURCES:
        flat = global_flat + overall_total_modifiers.get(f"vassal_tribute_flat_{resource}", 0)
        mult = 1 + global_mult + overall_total_modifiers.get(f"vassal_tribute_multiplier_{resource}", 0)
        result[resource] = max(0, int(round((amount + flat) * mult)))
    return result


def _apply_vassal_tribute_modifiers(target, overall_total_modifiers):
    """Inject vassal tribute into overall_total_modifiers before production/consumption
    fields are computed.

    Vassals:  food/wood/stone consumption += tribute amount.
    Overlords: food/wood/stone production += sum of all vassals' tributes.

    Mercantile/Provincial transfers (luxury production / research) used to compute
    "how much does the vassal keep" by reading target["resource_production"] — the
    value STORED from the vassal's PREVIOUS calculation pass, not the value being
    computed right now. Since the overlord's gain (below) in turn reads the vassal's
    CURRENTLY STORED resource_production, and nations are recalculated in a fixed
    (alphabetical) order every tick, this created a permanent one-session oscillation
    that never settles: the vassal's own stored luxury production flips between its
    full node value and 0 every single tick, and the overlord's gain flips roughly
    out of phase with it — confirmed live 2026-10-11 ("Flaerk Collective" never
    reliably receiving furs from its Mercantile vassal "Workshop Caretakers").

    Fixed by computing the vassal's GROSS (pre-transfer) production fresh, every
    pass, via the real compute_resource_production function (not a duplicated
    formula — avoids drifting out of sync with it), and persisting that gross
    snapshot on mercantile_luxury_production / provincial_research_production.
    The overlord reads THAT snapshot instead of the already-net resource_production,
    so both sides agree within the same pass regardless of calculation order.
    """
    # ── Vassal side (this nation pays tribute) ────────────────────────────
    overlord_id = str(target.get("overlord") or "")

    # Always reset first so a nation that stops being a Mercantile/Provincial
    # vassal (or never was one) doesn't keep a stale snapshot from a
    # previous session lingering on its document forever.
    target["mercantile_luxury_production"] = {}
    target["provincial_research_production"] = 0

    if overlord_id:
        pop_count  = target.get("pop_count", 0)
        vassal_type = target.get("vassal_type", "None")
        tribute_by_resource = _calc_tribute(pop_count, vassal_type, overall_total_modifiers)
        for resource, tribute in tribute_by_resource.items():
            overall_total_modifiers[f"{resource}_consumption"] = (
                overall_total_modifiers.get(f"{resource}_consumption", 0) + tribute
            )
        if vassal_type == "Provincial":
            gross_production = compute_resource_production(
                "resource_production", target, 0, {}, overall_total_modifiers
            )
            gross_research = gross_production.get("research", 0)
            target["provincial_research_production"] = gross_research
            if gross_research > 0:
                overall_total_modifiers["research_production"] = (
                    overall_total_modifiers.get("research_production", 0) - gross_research
                )
        elif vassal_type == "Mercantile":
            # Full transfer, not the 50%-lossy split Provincial uses for research:
            # a Mercantile vassal's own luxury production is gained entirely by its
            # overlord instead, so it's removed from the vassal's own totals here.
            gross_production = compute_resource_production(
                "resource_production", target, 0, {}, overall_total_modifiers
            )
            gross_luxury = {}
            for _lux in json_data.get("luxury_resources", []):
                _lux_key = _lux["key"]
                own_amount = gross_production.get(_lux_key, 0)
                if own_amount > 0:
                    gross_luxury[_lux_key] = own_amount
                    overall_total_modifiers[f"{_lux_key}_production"] = (
                        overall_total_modifiers.get(f"{_lux_key}_production", 0) - own_amount
                    )
            target["mercantile_luxury_production"] = gross_luxury

    # ── Overlord side (this nation receives tribute from vassals) ─────────
    if "_id" not in target:
        return
    nation_id_str = str(target["_id"])
    try:
        vassals = list(mongo.db.nations.find(
            {"overlord": nation_id_str},
            {"pop_count": 1, "vassal_type": 1, "modifiers": 1, "mercantile_luxury_production": 1},
        ))
    except Exception:
        return
    for vassal in vassals:
        v_pop   = vassal.get("pop_count", 0)
        v_type  = vassal.get("vassal_type", "None")
        # Combine the overlord's own modifiers (e.g. a "Harsh Overlord" trait raising
        # tribute from every vassal) with this specific vassal's own vassal_tribute_flat/
        # multiplier modifiers (e.g. a vassal-side effect that reduces what it pays) —
        # otherwise a vassal's own tribute modifier would lower their consumption but
        # never be reflected in what the overlord actually collects from them.
        v_own_totals = sum_modifier_totals(vassal.get("modifiers", []), vassal)
        v_combined_modifiers = {
            "vassal_tribute_flat": (
                overall_total_modifiers.get("vassal_tribute_flat", 0)
                + v_own_totals.get("vassal_tribute_flat", 0)
            ),
            "vassal_tribute_multiplier": (
                overall_total_modifiers.get("vassal_tribute_multiplier", 0)
                + v_own_totals.get("vassal_tribute_multiplier", 0)
            ),
        }
        for resource in _TRIBUTE_RESOURCES:
            for key in (f"vassal_tribute_flat_{resource}", f"vassal_tribute_multiplier_{resource}"):
                v_combined_modifiers[key] = (
                    overall_total_modifiers.get(key, 0) + v_own_totals.get(key, 0)
                )
        v_tribute_by_resource = _calc_tribute(v_pop, v_type, v_combined_modifiers)
        for resource, v_tribute in v_tribute_by_resource.items():
            overall_total_modifiers[f"{resource}_production"] = (
                overall_total_modifiers.get(f"{resource}_production", 0) + v_tribute
            )
        if v_type == "Mercantile":
            # Read the vassal's GROSS (pre-transfer) snapshot, not
            # resource_production — that field is already net of the
            # vassal's own transfer-out, so reading it here would read 0
            # whenever the vassal side correctly zeroed itself, and the
            # overlord would never actually gain anything. See this
            # function's docstring for the full oscillation this replaces.
            v_production = vassal.get("mercantile_luxury_production", {}) or {}
            for _lux in json_data.get("luxury_resources", []):
                _lux_key = _lux["key"]
                v_amount = v_production.get(_lux_key, 0)
                if v_amount > 0:
                    overall_total_modifiers[f"{_lux_key}_production"] = (
                        overall_total_modifiers.get(f"{_lux_key}_production", 0) + v_amount
                    )



def _build_computed_contributions(
    target, schema_properties, overall_totals, calculated_values,
    tagged_sources, component_sources,
):
    """Build SourceContribution objects for dynamic computed values not in raw modifiers.

    These cover terrain production, node production, jobs, naval bonuses, stability
    extras (karma/pop/territory), food/research consumption, and money income per-pop.
    """
    import math as _math
    from calculations.source_contribution import SourceContribution

    contribs = []
    pop_count = int(calculated_values.get("pop_count", target.get("pop_count", 0)) or 0)
    all_res = json_data.get("general_resources", []) + json_data.get("unique_resources", [])

    # ── Terrain production ────────────────────────────────────────────────────
    # ignore_terrain disables ALL terrain-tile production (see calculate_all_fields's
    # matching gate on territory_terrain_totals) — terrain production (base,
    # swap_resource, multiplier, extra_resource, and the Flaming Ravager
    # hazardous-terrain magic bonus) is skipped wholesale here too, so the
    # tooltip never shows a Terrain line for a bonus the real total excluded.
    if overall_totals.get("ignore_terrain", 0) < 1:
        terrain_json = json_data.get("terrains", {})
        terrain_rules = _collect_all_terrain_rules(target)
        _eff_tt = (target.get("_calc_cache") or {}).get("effective_territory_types") or target.get("territory_types", {})
        for terrain, tile_count in _eff_tt.items():
            td = terrain_json.get(terrain, {})
            rules = [r for r in terrain_rules if r.get("terrain") == terrain]

            res_key = td.get("resource", "none")
            for r in rules:
                if r["rule_type"] == "swap_resource" and r.get("resource"):
                    res_key = r["resource"]
            if res_key == "none":
                continue

            count_req = td.get("count_required", 4)
            for r in rules:
                if r["rule_type"] == "count_required_delta":
                    count_req += int(r.get("value", 0))
            count_req = max(count_req, 1)

            def _apply_mult(res, base):
                m = 1.0
                for r in rules:
                    if r["rule_type"] != "multiplier":
                        continue
                    sr = r.get("resource")
                    if sr is None or sr == res:
                        m *= float(r.get("value", 1.0))
                return int(base * m)

            prod = _apply_mult(res_key, tile_count // count_req)
            if prod:
                name = td.get("display_name", terrain.replace("_", " ").title())
                contribs.append(SourceContribution(
                    label=f"Terrain: {name} ({tile_count} tiles)",
                    source_type="terrain",
                    modifiers={res_key + "_production": prod},
                ))

            for r in rules:
                if r["rule_type"] != "extra_resource":
                    continue
                extra_res = r.get("resource")
                cr = int(r.get("value", 1))
                if not extra_res or cr < 1:
                    continue
                extra_prod = _apply_mult(extra_res, tile_count // cr)
                if extra_prod:
                    name = td.get("display_name", terrain.replace("_", " ").title())
                    contribs.append(SourceContribution(
                        label=f"Terrain: {name} (extra {extra_res})",
                        source_type="terrain",
                        modifiers={extra_res + "_production": extra_prod},
                    ))

        # Flaming Ravager (Frigid Caps one-off): Magic from hazardous terrain.
        # Uses _eff_tt (same corrected terrain counts as the Terrain rows above) so
        # the displayed value always matches what was actually added to the totals.
        _flaming_magic_mods = collect_flaming_ravager_terrain_modifiers(target, _eff_tt)
        if _flaming_magic_mods:
            contribs.append(SourceContribution(
                label="Flaming Ravager (Frigid Caps)",
                source_type="computed",
                modifiers=_flaming_magic_mods,
            ))

    # ── Node production ───────────────────────────────────────────────────────
    # Mirrors compute_resource_production's skip_nodes gate exactly (ignore_nodes,
    # ignore_non_research_nodes, or a resource-specific ignore_{key}_nodes law —
    # e.g. the magic_stance "Creation"/"Manifest" laws' ignore_magic_nodes) —
    # otherwise the tooltip still shows a "Nodes" line for a resource whose
    # actual total silently excluded it (see the 2026-10-11 Creation magic
    # stance report: totals correct, tooltip wrong).
    _ignore_nodes = overall_totals.get("ignore_nodes", 0)
    _ignore_non_research_nodes = overall_totals.get("ignore_non_research_nodes", 0)
    for resource in all_res:
        key = resource["key"]
        nodes = overall_totals.get(key + "_nodes", 0)
        skip_nodes = (
            _ignore_nodes >= 1
            or (_ignore_non_research_nodes >= 1 and key != "research")
            or overall_totals.get("ignore_" + key + "_nodes", 0) >= 1
        )
        if nodes and not skip_nodes:
            nv = 2 + overall_totals.get("resource_node_value", 0) + overall_totals.get(key + "_node_value", 0)
            contribs.append(SourceContribution(
                label="Nodes", source_type="node",
                modifiers={key + "_production": nodes * nv},
            ))

    # ── Job production / upkeep ───────────────────────────────────────────────
    job_details = calculated_values.get("job_details", {})
    jobs = target.get("jobs") or {}
    _resource_keys = {r["key"] for r in all_res}
    for job_key, count in (jobs.items() if isinstance(jobs, dict) else []):
        if not count or job_key not in job_details:
            continue
        mods = {}
        for field, v in job_details[job_key].get("production", {}).items():
            if not v:
                continue
            if field == "money":
                pass  # money_income handled separately below
            elif field in _resource_keys:
                mods[field + "_production"] = int(v * count)
            else:
                # Non-resource direct field (e.g. stability_gain_chance,
                # stability_loss_chance). Mirror sum_job_totals: pass through
                # as-is so the breakdown matches the actual computation.
                mods[field] = round(v * count, 4)
        for field, v in job_details[job_key].get("upkeep", {}).items():
            if v and field in _resource_keys:
                mods[field + "_consumption"] = int(v * count)
        if mods:
            label = job_details[job_key].get("display_name", job_key.replace("_", " ").title())
            contribs.append(SourceContribution(label=label, source_type="job", modifiers=mods))

    # ── Job money income (not in resource production/upkeep) ──────────────────
    job_money = component_sources.get("jobs", {}).get("money_income", 0)
    if job_money:
        contribs.append(SourceContribution(
            label="Jobs", source_type="job", modifiers={"money_income": job_money},
        ))

    # ── Unit upkeep ───────────────────────────────────────────────────────────
    # One line per unit type, from the same unit_upkeep_totals sum_unit_totals
    # uses for the real totals: resource consumption, and also money and
    # prestige upkeep (negative money_income / prestige_gain), which used to
    # be counted in the totals with no line item in their breakdowns.
    _unit_slots = (
        ("land_units", "land_unit_details"),
        ("naval_units", "naval_unit_details"),
        ("support_units", "support_unit_details"),
    )
    _db_units_cache = None
    for _assigned_key, _details_key in _unit_slots:
        units_assigned = target.get(_assigned_key) or {}
        unit_details = calculated_values.get(_details_key, {})
        if not isinstance(units_assigned, dict):
            continue
        for unit_key, count in units_assigned.items():
            if not count or unit_key not in unit_details:
                continue
            if _db_units_cache is None:
                _db_units_cache = load_db_units()
            mods = {
                field: v
                for field, v in unit_upkeep_totals(
                    unit_key, count, unit_details, _db_units_cache, _resource_keys
                ).items()
                if v
            }
            if mods:
                label = _db_units_cache.get(unit_key, {}).get("display_name", unit_key.replace("_", " ").title())
                contribs.append(SourceContribution(label=label, source_type="unit", modifiers=mods))

    # ── Naval unit resource bonuses ───────────────────────────────────────────
    naval_count = target.get("naval_unit_count", calculated_values.get("naval_unit_count", 0))
    if naval_count:
        for resource in all_res:
            key = resource["key"]
            pn = overall_totals.get(key + "_production_per_naval_unit", 0)
            if pn:
                contribs.append(SourceContribution(
                    label="Naval Units", source_type="unit",
                    modifiers={key + "_production": int(_math.floor(naval_count * pn))},
                ))

    # ── Stability gain extras ─────────────────────────────────────────────────
    karma       = target.get("karma", 0)
    road_usage  = int(target.get("road_usage", 0))
    unique_min  = target.get("unique_minority_count", 0)
    min_impact  = 1 + overall_totals.get("minority_impact", 0)
    total_prod  = sum(calculated_values.get("resource_production", {}).values())
    territory   = target.get("territory_types", {})

    kg = max(min(karma * overall_totals.get("stability_gain_chance_per_positive_karma", 0),
                 overall_totals.get("max_stability_gain_chance_per_positive_karma", 0)), 0)
    if kg:
        contribs.append(SourceContribution(label="Karma", source_type="computed",
                                           modifiers={"stability_gain_chance": kg}))
    mg = max(min(unique_min * min_impact * overall_totals.get("stability_gain_chance_per_unique_minority", 0),
                 overall_totals.get("max_stability_gain_chance_per_unique_minority", 0)), 0)
    if mg:
        contribs.append(SourceContribution(label="Minorities", source_type="computed",
                                           modifiers={"stability_gain_chance": mg}))
    if tagged_sources:
        for _src in tagged_sources:
            _pgp = _src["modifiers"].get("stability_gain_chance_per_pop", 0)
            if _pgp and pop_count:
                contribs.append(SourceContribution(
                    label=_src["label"], source_type="computed",
                    modifiers={"stability_gain_chance": round(_pgp * pop_count, 4)},
                ))
    else:
        pg = pop_count * overall_totals.get("stability_gain_chance_per_pop", 0)
        if pg:
            contribs.append(SourceContribution(label="Population", source_type="computed",
                                               modifiers={"stability_gain_chance": pg}))
    rg = road_usage * overall_totals.get("stability_gain_chance_per_road_usage", 0)
    if rg:
        contribs.append(SourceContribution(label="Road Usage", source_type="computed",
                                           modifiers={"stability_gain_chance": rg}))
    prodg = overall_totals.get("stability_gain_chance_per_resource_production", 0) * total_prod
    if prodg:
        contribs.append(SourceContribution(label="Production", source_type="computed",
                                           modifiers={"stability_gain_chance": prodg}))
    tg = overall_totals.get("stability_gain_chance_per_tile", 0) * sum(territory.values())
    for t, c in territory.items():
        tg += overall_totals.get("stability_gain_chance_per_" + t, 0) * c
    if tg:
        contribs.append(SourceContribution(label="Territory", source_type="computed",
                                           modifiers={"stability_gain_chance": tg}))
    wg = overall_totals.get("stability_gain_chance_while_at_peace", 0)
    if wg:
        contribs.append(SourceContribution(label="At Peace", source_type="computed",
                                           modifiers={"stability_gain_chance": wg}))
    if unique_min == 0:
        hg = overall_totals.get("homogeneous_stability_gain_chance", 0)
        if hg:
            contribs.append(SourceContribution(label="Homogeneous", source_type="computed",
                                               modifiers={"stability_gain_chance": hg}))
    _cache = target.get("_calc_cache") or {}
    _frpc = _cache.get("foreign_religion_pop_count", 0)
    _frpg = overall_totals.get("stability_gain_chance_per_foreign_religious_pop", 0)
    if _frpg and _frpc:
        _frpv = max(_frpc * _frpg, overall_totals.get("max_stability_gain_chance_per_foreign_religious_pop", 0))
        if _frpv:
            contribs.append(SourceContribution(label="Foreign Religious Pops", source_type="computed",
                                               modifiers={"stability_gain_chance": _frpv}))

    # ── Stability loss extras ─────────────────────────────────────────────────
    stability = target.get("stability", "")
    kl = max(min(-karma * overall_totals.get("stability_loss_chance_per_negative_karma", 0),
                 overall_totals.get("max_stability_loss_chance_per_negative_karma", 0)), 0)
    if kl:
        contribs.append(SourceContribution(label="Karma", source_type="computed",
                                           modifiers={"stability_loss_chance": kl}))
    ml = max(min(unique_min * min_impact * overall_totals.get("stability_loss_chance_per_unique_minority", 0),
                 overall_totals.get("max_stability_loss_chance_per_unique_minority", 0)), 0)
    if ml:
        contribs.append(SourceContribution(label="Minorities", source_type="computed",
                                           modifiers={"stability_loss_chance": ml}))
    if tagged_sources:
        for _src in tagged_sources:
            _plp = _src["modifiers"].get("stability_loss_chance_per_pop", 0)
            if _plp and pop_count:
                contribs.append(SourceContribution(
                    label=_src["label"], source_type="computed",
                    modifiers={"stability_loss_chance": round(_plp * pop_count, 4)},
                ))
    else:
        pl = pop_count * overall_totals.get("stability_loss_chance_per_pop", 0)
        if pl:
            contribs.append(SourceContribution(label="Population", source_type="computed",
                                               modifiers={"stability_loss_chance": pl}))
    rl = road_usage * overall_totals.get("stability_loss_chance_per_road_usage", 0)
    if rl:
        contribs.append(SourceContribution(label="Road Usage", source_type="computed",
                                           modifiers={"stability_loss_chance": rl}))
    sl = (overall_totals.get("stability_loss_chance_at_united", 0) if stability == "United"
          else overall_totals.get("stability_loss_chance_at_stable", 0) if stability == "Stable"
          else 0)
    if sl:
        contribs.append(SourceContribution(label="Stability Level", source_type="computed",
                                           modifiers={"stability_loss_chance": sl}))
    tl = sum(overall_totals.get("stability_loss_chance_per_" + t, 0) * c
             for t, c in territory.items())
    if tl:
        contribs.append(SourceContribution(label="Territory", source_type="computed",
                                           modifiers={"stability_loss_chance": tl}))
    wl = overall_totals.get("stability_loss_chance_while_at_peace", 0)
    if wl:
        contribs.append(SourceContribution(label="At Peace", source_type="computed",
                                           modifiers={"stability_loss_chance": wl}))
    if unique_min == 0:
        hl = overall_totals.get("homogeneous_stability_loss_chance", 0)
        if hl:
            contribs.append(SourceContribution(label="Homogeneous", source_type="computed",
                                               modifiers={"stability_loss_chance": hl}))
    _bpc = (_cache or {}).get("bloodthirsty_pop_count", 0)
    _bpl = overall_totals.get("stability_loss_chance_per_bloodthirsty_pop", 0)
    if _bpc and _bpl:
        contribs.append(SourceContribution(label="Bloodthirsty Pops", source_type="computed",
                                           modifiers={"stability_loss_chance": _bpc * _bpl}))
    infamy = target.get("infamy", 0)
    if infamy >= 10:
        if infamy < 20:
            _inf_loss = 0.20
        elif infamy < 30:
            _inf_loss = 0.30
        elif infamy < 50:
            _inf_loss = 0.40
        else:
            _inf_loss = infamy * 0.01
        _inf_loss *= 1 + overall_totals.get("stability_loss_chance_from_infamy_mult", 0)
        if _inf_loss:
            contribs.append(SourceContribution(label="Infamy", source_type="computed",
                                               modifiers={"stability_loss_chance": _inf_loss}))

    # ── Food / research special consumption ───────────────────────────────────
    fpc = 1 + overall_totals.get("food_consumption_per_pop", 0)
    food_from_pop = (_math.ceil(pop_count * fpc) if fpc < 1
                     else _math.floor(pop_count * fpc))
    if food_from_pop:
        contribs.append(SourceContribution(label="Population", source_type="computed",
                                           modifiers={"food_consumption": food_from_pop}))

    tech_invest = sum(d.get("investing", 0) for d in _normalize_technologies(target.get("technologies")).values()
                      if isinstance(d, dict))
    if tech_invest:
        contribs.append(SourceContribution(label="Tech Investment", source_type="computed",
                                           modifiers={"research_consumption": tech_invest}))

    # ── Special resource production ───────────────────────────────────────────
    hom = overall_totals.get("research_production_if_religously_homogeneous", 0)
    if hom:
        contribs.append(SourceContribution(label="Religious Homogeneity", source_type="computed",
                                           modifiers={"research_production": hom}))

    food_stock = target.get("resource_storage", {}).get("food", 0)
    per_st     = overall_totals.get("food_production_per_stockpiled_food", 0)
    max_st     = overall_totals.get("max_food_production_per_stockpiled_food", 0)
    if per_st > 0:
        mill = min(food_stock // per_st, max_st)
        if mill:
            contribs.append(SourceContribution(label="Mill (Stockpile)", source_type="computed",
                                               modifiers={"food_production": mill}))

    # ── Money income computed: per-pop and stockpile ──────────────────────────
    if tagged_sources:
        for source in tagged_sources:
            per_pop_money = source["modifiers"].get("money_income_per_pop", 0)
            if per_pop_money and pop_count:
                contribs.append(SourceContribution(
                    label=source["label"], source_type="computed",
                    modifiers={"money_income": round(per_pop_money * pop_count, 4)},
                ))
    else:
        total_per_pop_money = overall_totals.get("money_income_per_pop", 0)
        if total_per_pop_money and pop_count:
            contribs.append(SourceContribution(
                label="Per Pop", source_type="computed",
                modifiers={"money_income": total_per_pop_money * pop_count},
            ))

    stockpile    = target.get("money", 0)
    per_storage  = overall_totals.get("money_income_per_money_storage", 0)
    max_storage  = overall_totals.get("max_money_income_per_money_storage", 0)
    if per_storage > 0:
        storage_income = min((stockpile // per_storage) * 100, max_storage)
        if storage_income:
            contribs.append(SourceContribution(label="Stockpile", source_type="computed",
                                               modifiers={"money_income": storage_income}))

    # ── Starvation / underfed penalties ──────────────────────────────────────
    _food_cons_per_pop = 1 + overall_totals.get("food_consumption_per_pop", 0)
    _food_cons = int(calculated_values.get("pop_count", 0) * _food_cons_per_pop) + overall_totals.get("food_consumption", 0)
    _excess_food = calculated_values.get("resource_excess", {}).get("food", 0) + target.get("resource_storage", {}).get("food", 0)
    if _excess_food < -_food_cons / 2:
        contribs.append(SourceContribution(
            label="Starving",
            source_type="computed",
            modifiers={
                "stability_loss_chance": 0.50,
                "land_attack": -2, "land_defense": -2,
                "naval_attack": -2, "naval_defense": -2,
                "job_resource_production": -100,
            },
        ))
    elif _excess_food < 0:
        contribs.append(SourceContribution(
            label="Underfed",
            source_type="computed",
            modifiers={
                "stability_loss_chance": 0.25,
                "land_attack": -1, "land_defense": -1,
                "naval_attack": -1, "naval_defense": -1,
                "job_resource_production": -1,
            },
        ))

    # ── Metropolis adjacency bonus ─────────────────────────────────────────────
    _metro = (target.get("_calc_cache") or {}).get("metropolis_bonus", 0)
    if _metro > 0:
        contribs.append(SourceContribution(
            label="Metropolis Adjacency",
            source_type="computed",
            modifiers={"effective_pop_capacity": _metro},
        ))

    # ── Nomadic pop capacity per vassal ───────────────────────────────────────
    _npcpv = overall_totals.get("nomad_pop_capacity_per_vassal", 0)
    if _npcpv > 0 and overall_totals.get("nomadic", 0) > 0:
        _vassal_counts = (target.get("_calc_cache") or {}).get("vassal_counts", {})
        _vassal_total = sum(_vassal_counts.values())
        if _vassal_total > 0:
            contribs.append(SourceContribution(
                label="Vassals",
                source_type="computed",
                modifiers={"effective_pop_capacity": _vassal_total * _npcpv},
            ))

    # ── Ruler charisma → trade slots ─────────────────────────────────────────
    _ruler_cha = (target.get("_calc_cache") or {}).get("highest_ruler_charisma", 0)
    if _ruler_cha > 0:
        contribs.append(SourceContribution(
            label="Ruler Charisma",
            source_type="computed",
            modifiers={"import_slots": _ruler_cha, "export_slots": _ruler_cha},
        ))

    # ── Trade route slot usage ────────────────────────────────────────────────
    _nation_name = target.get("name", "")
    if _nation_name:
        import math as _math
        from helpers.trade_route_helpers import _markets_by_nation_name, _slot_cost_for_direction
        _trade_routes = list(mongo.db.trade_routes.find(
            {"$or": [{"nation_a": _nation_name}, {"nation_b": _nation_name}],
             "status": {"$in": ["active", "ending"]}},
            {"nation_a": 1, "nation_b": 1, "resources_a_to_b": 1, "resources_b_to_a": 1, "_id": 0},
        ))
        # Batch-resolve every nation involved to its markets in 2 queries
        # total instead of one nations.find_one + market_links.find pair per
        # distinct trade partner (_markets_by_nation_name's docstring).
        _all_trade_names = {_nation_name}
        for _tr in _trade_routes:
            _all_trade_names.add(_tr.get("nation_a", ""))
            _all_trade_names.add(_tr.get("nation_b", ""))
        _markets_by_name = _markets_by_nation_name(_all_trade_names)
        for _tr in _trade_routes:
            _na, _nb = _tr.get("nation_a", ""), _tr.get("nation_b", "")
            _partner = _nb if _nation_name == _na else _na
            _shares_market = bool(_markets_by_name.get(_na, set()) & _markets_by_name.get(_nb, set()))
            _cap = 4 if _shares_market else 2
            if _nation_name == _na:
                _exp = _slot_cost_for_direction(_tr.get("resources_a_to_b", []), _cap)
                _imp = _slot_cost_for_direction(_tr.get("resources_b_to_a", []), _cap)
            else:
                _exp = _slot_cost_for_direction(_tr.get("resources_b_to_a", []), _cap)
                _imp = _slot_cost_for_direction(_tr.get("resources_a_to_b", []), _cap)
            _mods = {}
            if _exp:
                _mods["remaining_export_slots"] = -_exp
            if _imp:
                _mods["remaining_import_slots"] = -_imp
            if _mods:
                contribs.append(SourceContribution(
                    label=f"Route: {_partner}",
                    source_type="computed",
                    modifiers=_mods,
                ))

    # ── Over-capacity penalties (population, territory, routes) ──────────────
    # Must appear BEFORE consumption conversions so that any excess-resource
    # consumption is included in the conversion's pre-conversion sum, matching
    # the actual compute_resource_consumption calculation order.
    pop_cap_mods = calculate_effective_pop_capacity_modifiers(target)
    if pop_cap_mods:
        eff_cap = int(calculated_values.get("effective_pop_capacity", target.get("effective_pop_capacity", 0)))
        over = max(0, int(calculated_values.get("pop_count", target.get("pop_count", 0))) - eff_cap)
        contribs.append(SourceContribution(
            label=f"Over Population Capacity ({over} over)",
            source_type="computed",
            modifiers=dict(pop_cap_mods),
        ))

    terr_mods = calculate_effective_territory_modifiers(target, schema_properties)
    if terr_mods:
        eff_terr = int(calculated_values.get("effective_territory", target.get("effective_territory", 0)))
        curr_terr = int(calculated_values.get("current_territory", target.get("current_territory", 0)))
        over = max(0, curr_terr - eff_terr)
        contribs.append(SourceContribution(
            label=f"Over Territory Capacity ({over} over)",
            source_type="computed",
            modifiers=dict(terr_mods),
        ))

    route_cap_mods = calculate_route_capacity_modifiers(target)
    if route_cap_mods:
        route_cap = int(calculated_values.get("route_capacity", target.get("route_capacity", 0)))
        road_usage = int(target.get("road_usage", 0))
        over = max(0, road_usage - route_cap)
        contribs.append(SourceContribution(
            label=f"Over Route Capacity ({over} over)",
            source_type="computed",
            modifiers=dict(route_cap_mods),
        ))

    # ── Consumption conversions ───────────────────────────────────────────────
    # e.g. food_to_magic_consumption_conversion: 0.5 means 50% of food consumption
    # becomes magic consumption instead.  Show this as explicit +/- entries so the
    # final tooltip totals match the computed values.
    all_res_keys = [r["key"] for r in all_res]
    res_display  = {r["key"]: r.get("name", r["key"]) for r in all_res}
    for r_from in all_res_keys:
        for r_to in all_res_keys:
            if r_from == r_to:
                continue
            ratio = overall_totals.get(f"{r_from}_to_{r_to}_consumption_conversion", 0)
            if not ratio:
                continue
            # Pre-conversion consumption of r_from: sum contributions so far
            pre = max(sum(
                c.modifiers.get(r_from + "_consumption", 0)
                + c.modifiers.get("resource_consumption", 0)
                for c in contribs
            ), 0)
            if not pre:
                continue
            converted = pre * ratio
            contribs.append(SourceContribution(
                label=f"Conversion to {res_display.get(r_to, r_to)}",
                source_type="computed",
                modifiers={r_from + "_consumption": -pre},
            ))
            contribs.append(SourceContribution(
                label=f"Conversion from {res_display.get(r_from, r_from)}",
                source_type="computed",
                modifiers={r_to + "_consumption": converted},
            ))

    # ── Negative stockpile karma ──────────────────────────────────────────────
    # Mirrors calculate_karma_from_negative_stockpiles exactly: the penalty is
    # based on PROJECTED storage after this session's net production
    # (resource_excess), not merely storage that's already negative right now.
    # The old version here checked current storage only, so it could show a
    # phantom penalty for a nation already climbing out of a hole (projected
    # >= 0) or show nothing at all for a nation about to go negative from bad
    # net production this session (current >= 0, projected < 0) even though
    # the real karma value already reflects that penalty.
    if target.get("has_player"):
        storage = target.get("resource_storage") or {}
        resource_excess = calculated_values.get("resource_excess", {}) or {}
        for resource in json_data.get("general_resources", []) + json_data.get("unique_resources", []):
            rkey = resource["key"]
            if rkey == "research":
                continue
            projected = storage.get(rkey, 0) + resource_excess.get(rkey, 0)
            if projected < 0:
                contribs.append(SourceContribution(
                    label=f"Negative {resource.get('display_name', rkey)} Stockpile After Production",
                    source_type="computed",
                    modifiers={"karma": projected},
                ))

    # ── Vassal tribute ────────────────────────────────────────────────────────
    # Mirrors _apply_vassal_tribute_modifiers's actual math (which already folded
    # these amounts into resource_consumption/resource_production before this
    # function runs) so increased/reduced tribute — from vassal_tribute_flat/
    # multiplier modifiers on either side, plus Provincial/Mercantile transfers —
    # shows up as its own tooltip line instead of vanishing into the totals.
    nation_id_str = str(target.get("_id", ""))
    if nation_id_str:
        try:
            vassals = list(mongo.db.nations.find(
                {"overlord": nation_id_str},
                {"name": 1, "pop_count": 1, "vassal_type": 1, "modifiers": 1, "mercantile_luxury_production": 1},
            ))
        except Exception:
            vassals = []
        for vassal in vassals:
            v_name    = vassal.get("name", "Unknown Vassal")
            v_pop     = vassal.get("pop_count", 0)
            v_type    = vassal.get("vassal_type", "None")
            # Combine this nation's own tribute modifiers (e.g. a "Harsh Overlord"
            # trait raising tribute from every vassal) with the vassal's own
            # vassal_tribute_flat/multiplier modifiers — otherwise a vassal-side
            # effect would never show up in what the overlord's tooltip says it
            # actually collects from them.
            v_own_totals = sum_modifier_totals(vassal.get("modifiers", []), vassal)
            v_combined_modifiers = {
                "vassal_tribute_flat": (
                    overall_totals.get("vassal_tribute_flat", 0) + v_own_totals.get("vassal_tribute_flat", 0)
                ),
                "vassal_tribute_multiplier": (
                    overall_totals.get("vassal_tribute_multiplier", 0) + v_own_totals.get("vassal_tribute_multiplier", 0)
                ),
            }
            for resource in _TRIBUTE_RESOURCES:
                for key in (f"vassal_tribute_flat_{resource}", f"vassal_tribute_multiplier_{resource}"):
                    v_combined_modifiers[key] = overall_totals.get(key, 0) + v_own_totals.get(key, 0)
            v_tribute_by_resource = _calc_tribute(v_pop, v_type, v_combined_modifiers)
            v_mods = {f"{res}_production": amt for res, amt in v_tribute_by_resource.items() if amt}
            if v_type == "Mercantile":
                v_production = vassal.get("mercantile_luxury_production", {}) or {}
                for _lux in json_data.get("luxury_resources", []):
                    _lux_key = _lux["key"]
                    v_amount = v_production.get(_lux_key, 0)
                    if v_amount > 0:
                        v_mods[f"{_lux_key}_production"] = v_mods.get(f"{_lux_key}_production", 0) + v_amount
            if v_mods:
                contribs.append(SourceContribution(
                    label=f"Vassal: {v_name}", source_type="computed", modifiers=v_mods,
                ))

    overlord_id = str(target.get("overlord") or "")
    if overlord_id:
        v_pop_count   = target.get("pop_count", 0)
        v_vassal_type = target.get("vassal_type", "None")
        tribute_by_resource = _calc_tribute(v_pop_count, v_vassal_type, overall_totals)
        try:
            overlord = mongo.db.nations.find_one({"_id": ObjectId(overlord_id)}, {"name": 1})
            overlord_name = overlord.get("name", "Overlord") if overlord else "Overlord"
        except Exception:
            overlord_name = "Overlord"
        mods = {f"{res}_consumption": amt for res, amt in tribute_by_resource.items() if amt}
        if mods:
            contribs.append(SourceContribution(
                label=f"Tribute to {overlord_name}", source_type="computed", modifiers=mods,
            ))
        if v_vassal_type == "Provincial":
            # target["provincial_research_production"] was freshly set by
            # _apply_vassal_tribute_modifiers earlier in this same
            # calculate_all_fields pass — not resource_production, which by
            # this point is already net of the transfer.
            own_research = target.get("provincial_research_production", 0)
            if own_research > 0:
                contribs.append(SourceContribution(
                    label=f"Tribute to {overlord_name} (Provincial Research Share)",
                    source_type="computed",
                    modifiers={"research_production": -own_research},
                ))
        elif v_vassal_type == "Mercantile":
            own_production = target.get("mercantile_luxury_production", {}) or {}
            lux_mods = {}
            for _lux in json_data.get("luxury_resources", []):
                _lux_key = _lux["key"]
                own_amount = own_production.get(_lux_key, 0)
                if own_amount > 0:
                    lux_mods[f"{_lux_key}_production"] = -own_amount
            if lux_mods:
                contribs.append(SourceContribution(
                    label=f"Tribute to {overlord_name} (Mercantile Luxury Share)",
                    source_type="computed", modifiers=lux_mods,
                ))

    return contribs


def compute_nation_breakdowns(
    target, schema_properties, component_sources, overall_total_modifiers,
    calculated_values, tagged_sources=None, target_data_type=None,
):
    """Build tooltip-friendly breakdowns for a nation's key fields.

    Uses SourceContribution objects and build_field_breakdown so that every
    breakdown is derived from the same per-source pipeline used by the rest of
    the calculation system.  Custom modifiers using the new modifier_type format
    are fully resolved before being added to contributions.
    """
    from calculations.source_contribution import SourceContribution
    from calculations.source_adapters import build_field_breakdown

    # Convert tagged_sources → SourceContribution list (tagged_sources always
    # present for nations; component_sources fallback kept for completeness).
    if tagged_sources is not None:
        contributions = [
            SourceContribution(
                label=s["label"],
                source_type=s.get("source_type", "source"),
                modifiers=dict(s["modifiers"]),
            )
            for s in tagged_sources
        ]
    else:
        contributions = [
            SourceContribution(label=lbl.title(), source_type="component", modifiers=dict(mods))
            for lbl, mods in (component_sources or {}).items()
            if mods
        ]

    # Add computed contributions (terrain, nodes, jobs, stability extras, etc.)
    contributions.extend(
        _build_computed_contributions(
            target, schema_properties, overall_total_modifiers,
            calculated_values, tagged_sources, component_sources or {},
        )
    )

    # ── Generic single-field breakdown ────────────────────────────────────────
    def _field_bd(field, *, pct=False):
        mult = 100 if pct else 1
        entries = []
        base = schema_properties.get(field, {}).get("base_value")
        if base:
            entries.append({"label": "Base", "value": base * mult})
        for entry in build_field_breakdown(field, contributions):
            v = round(entry["value"] * mult, 4)
            if v:
                entries.append({"label": entry["label"], "value": v})
        total = calculated_values.get(field)
        if total is not None:
            entries.append({"label": "Total", "value": round(total * mult, 2) if pct else total})
        return entries

    # ── Character attribute breakdown (field + stats, adjustments, cap) ──────
    def _stat_bd(field):
        entries = []
        strengths = target.get("strengths", [])
        weaknesses = target.get("weaknesses", [])
        age_status = target.get("age_status", "Adult")
        ignore_elderly = overall_total_modifiers.get("ignore_elderly", 0) > 0
        ignore_elderly_strengths = overall_total_modifiers.get("ignore_elderly_strengths", 0) > 0

        # Per-source contributions, replacing the combined Laws entry with individual law entries
        for c in contributions:
            if c.label == "Laws":
                continue
            v = c.modifiers.get(field, 0) + c.modifiers.get("stats", 0)
            if v:
                entries.append({"label": c.label, "value": v})

        # Character type and health status shown individually with their value names as sources
        for _law_field in ("character_type", "health_status"):
            _law_value = target.get(_law_field, "")
            if _law_value:
                _law_mods = schema_properties.get(_law_field, {}).get("laws", {}).get(_law_value, {})
                v = _law_mods.get(field, 0) + _law_mods.get("stats", 0)
                if v:
                    entries.append({"label": _law_value, "value": v})

        if field in strengths:
            bonus = overall_total_modifiers.get("stat_bonus_for_strength", 0)
            if bonus:
                entries.append({"label": "Strength Bonus", "value": bonus})
        elif field in weaknesses:
            bonus = overall_total_modifiers.get("stat_bonus_for_weakness", 0)
            if bonus:
                entries.append({"label": "Weakness Penalty", "value": bonus})

        if age_status == "Child":
            entries.append({"label": "Child Penalty", "value": -1})
        elif age_status == "Elderly":
            if not ignore_elderly and not (ignore_elderly_strengths and field in strengths):
                entries.append({"label": "Elderly Penalty", "value": -1})
            elderly_bonus = overall_total_modifiers.get(field + "_bonus_while_elderly", 0)
            if elderly_bonus:
                entries.append({"label": "Elderly Bonus", "value": elderly_bonus})

        before_cap = (
            overall_total_modifiers.get(field, 0)
            + overall_total_modifiers.get("stats", 0)
        )
        if field in strengths:
            before_cap += overall_total_modifiers.get("stat_bonus_for_strength", 0)
        elif field in weaknesses:
            before_cap += overall_total_modifiers.get("stat_bonus_for_weakness", 0)
        if age_status == "Child":
            before_cap -= 1
        elif age_status == "Elderly":
            if not ignore_elderly and not (ignore_elderly_strengths and field in strengths):
                before_cap -= 1
            before_cap += overall_total_modifiers.get(field + "_bonus_while_elderly", 0)

        entries.append({"label": "Before Cap", "value": int(before_cap)})
        cap = calculated_values.get(field + "_cap", 4)
        entries.append({"label": "Cap", "value": cap})
        total = calculated_values.get(field)
        if total is not None:
            entries.append({"label": "Total", "value": total})
        return entries

    # ── Character attribute cap breakdown (base, modifiers, strength/weakness) ─
    def _stat_cap_bd(field):
        stat_name = field[:-4]  # Remove "_cap" suffix
        base = schema_properties.get(field, {}).get("base_value", 4)
        entries = [{"label": "Base", "value": base}]

        for c in contributions:
            v = c.modifiers.get(field, 0) + c.modifiers.get("stat_cap", 0)
            if v:
                entries.append({"label": c.label, "value": v})

        strengths = target.get("strengths", [])
        weaknesses = target.get("weaknesses", [])
        if stat_name in strengths:
            v = 2 + overall_total_modifiers.get("stat_cap_bonus_for_strength", 0)
            entries.append({"label": "Strength Bonus", "value": v})
        elif stat_name in weaknesses:
            v = -(2 - overall_total_modifiers.get("stat_cap_bonus_for_weakness", 0))
            entries.append({"label": "Weakness Penalty", "value": v})

        uncapped = int(sum(e["value"] for e in entries))
        if uncapped > MAX_STAT_CAP:
            entries.append({"label": "Uncapped Total", "value": uncapped})

        total = calculated_values.get(field)
        if total is not None:
            entries.append({"label": "Total", "value": total})
        return entries

    # ── Per-resource breakdown (handles specific + generic keys) ──────────────
    def _resource_bd(resource_key, direction):
        specific = resource_key + "_" + direction
        generic  = "resource_" + direction
        entries  = []
        for c in contributions:
            v = c.modifiers.get(specific, 0) + c.modifiers.get(generic, 0)
            if v:
                entries.append({"label": c.label, "value": v})
        if direction == "production":
            if overall_total_modifiers.get("locks_" + resource_key + "_production", 0) > 0:
                sub = sum(e["value"] for e in entries)
                if sub:
                    entries.append({"label": "Production Locked", "value": -sub})
        total = calculated_values.get("resource_" + direction, {}).get(resource_key, 0)
        entries.append({"label": "Total", "value": total})
        return entries

    # ── Per-resource storage capacity breakdown (merchant resource_capacity) ──
    def _resource_capacity_bd(resource_key):
        entries = []
        _resource_def = next(
            (r for r in json_data["general_resources"] + json_data["unique_resources"] + json_data["luxury_resources"]
             if r["key"] == resource_key),
            None,
        )
        base = _resource_def.get("base_storage", 0) if _resource_def else 0
        if base:
            entries.append({"label": "Base", "value": base})
        specific_key = resource_key + "_storage_capacity"
        for c in contributions:
            v = c.modifiers.get(specific_key, 0)
            if v:
                entries.append({"label": c.label, "value": v})
        if sum(e["value"] for e in entries) > 0:
            for c in contributions:
                v = c.modifiers.get("resource_storage_capacity", 0)
                if v:
                    entries.append({"label": c.label, "value": v})
        total = calculated_values.get("resource_capacity", {}).get(resource_key, 0)
        entries.append({"label": "Total", "value": total})
        return entries

    # ── Build all breakdowns ──────────────────────────────────────────────────
    # Schema-driven: any calculated field with "show_breakdown": true gets a
    # generic _field_bd entry automatically. Special-case blocks below overwrite
    # fields that need custom logic (admin injection, karma, money, resources).
    breakdowns = {
        "money_income": [],
        "karma": [],
        "resource_production": {},
        "resource_consumption": {},
        "resource_capacity": {},
    }
    for _f, _fschema in schema_properties.items():
        if isinstance(_fschema, dict) and _fschema.get("calculated") and _fschema.get("show_breakdown"):
            if target_data_type == "character" and isinstance(_fschema.get("max"), str) and _fschema["max"].endswith("_cap"):
                breakdowns[_f] = _stat_bd(_f)
            elif target_data_type == "character" and _f.endswith("_cap") and isinstance(_fschema.get("base_value"), (int, float)):
                breakdowns[_f] = _stat_cap_bd(_f)
            else:
                breakdowns[_f] = _field_bd(_f, pct=_fschema.get("format") == "percentage")

    # Stability chance: compute caps, store as calculated fields, and revamp breakdowns.
    # Breakdown shows an "Uncapped Total" line when the raw sum exceeds the cap, so
    # readers can see both the true sum and the effective capped value.  The "Capped"
    # penalty entry is removed — the X/Y display in the template conveys the same info.
    _sgc_cap = round(1 + overall_total_modifiers.get("max_stability_gain_chance", 0), 4)
    _slc_cap = round(3 + overall_total_modifiers.get("max_stability_loss_chance", 0), 4)
    calculated_values["stability_gain_chance_cap"] = _sgc_cap
    calculated_values["stability_loss_chance_cap"] = _slc_cap

    def _stab_cap_bd(base_pct, modifier_key, cap_value):
        entries = [{"label": "Base", "value": base_pct}]
        for entry in build_field_breakdown(modifier_key, contributions):
            v = round(entry["value"] * 100, 4)
            if v:
                entries.append({"label": entry["label"], "value": v})
        entries.append({"label": "Total", "value": round(cap_value * 100, 2)})
        return entries

    breakdowns["stability_gain_chance_cap"] = _stab_cap_bd(100, "max_stability_gain_chance", _sgc_cap)
    breakdowns["stability_loss_chance_cap"] = _stab_cap_bd(300, "max_stability_loss_chance", _slc_cap)

    _stab_caps = {
        "stability_gain_chance": round(_sgc_cap * 100, 2),
        "stability_loss_chance": round(_slc_cap * 100, 2),
    }
    for _sf, _cap_pct in _stab_caps.items():
        _sbd = breakdowns.get(_sf, [])
        _entries = [e for e in _sbd if e["label"] not in ("Total", "Capped")]
        _raw_sum = round(sum(e["value"] for e in _entries), 2)
        if _raw_sum > _cap_pct:
            _total_entry = next((e for e in _sbd if e["label"] == "Total"), None)
            if _total_entry:
                _sbd.insert(_sbd.index(_total_entry), {"label": "Uncapped Total", "value": _raw_sum})

    # bandit_camp_spawn_chance: inject the market-head-dependent per-unit
    # contributions (Maritime/Militant/Luxury per-owner-unit rates, and any
    # nation_market-scoped government-type modifier like Imperial Council's
    # per-unit reduction) before the Total — these depend on the market
    # head nation's own live unit/resource data, which the generic
    # per-field contribution sum above can't see (it only sums modifiers
    # actually keyed "bandit_camp_spawn_chance"; these live under
    # differently-named per-unit rate keys). Shared with the real value via
    # get_bandit_camp_spawn_chance_unit_contributions so the ledger can't
    # silently omit a bonus that's actually baked into the total.
    _bcsc_bd = breakdowns.get("bandit_camp_spawn_chance")
    if _bcsc_bd:
        _, _bcsc_unit_entries = get_bandit_camp_spawn_chance_unit_contributions(target, overall_total_modifiers)
        if _bcsc_unit_entries:
            _bcsc_total_idx = next((i for i, e in enumerate(_bcsc_bd) if e["label"] == "Total"), len(_bcsc_bd))
            for _e in _bcsc_unit_entries:
                _bcsc_bd.insert(_bcsc_total_idx, {"label": _e["label"], "value": round(_e["value"] * 100, 4)})
                _bcsc_total_idx += 1

    # bandit_camp_spawn_chance: never below BANDIT_CAMP_SPAWN_CHANCE_FLOOR
    # (5%) — mirrors the stability cap pattern above, just floored instead
    # of capped: show the true (negative-modifier-reduced) raw sum as
    # "Unfloored Total" whenever it would otherwise have dropped below the
    # guaranteed minimum, so the floor's effect is visible, not silent.
    if _bcsc_bd:
        _floor_pct = round(BANDIT_CAMP_SPAWN_CHANCE_FLOOR * 100, 2)
        _bcsc_entries = [e for e in _bcsc_bd if e["label"] != "Total"]
        _bcsc_raw_sum = round(sum(e["value"] for e in _bcsc_entries), 2)
        if _bcsc_raw_sum < _floor_pct:
            _bcsc_total_entry = next((e for e in _bcsc_bd if e["label"] == "Total"), None)
            if _bcsc_total_entry:
                _bcsc_bd.insert(_bcsc_bd.index(_bcsc_total_entry), {"label": "Unfloored Total", "value": _bcsc_raw_sum})
                _bcsc_bd.insert(_bcsc_bd.index(_bcsc_total_entry), {"label": "Minimum Guarantee", "value": _floor_pct})

    # effective_territory — inject Administration contribution before Total
    eff_terr_bd = _field_bd("effective_territory")
    admin_val = target.get("administration", 0)
    et_per_admin = schema_properties.get("effective_territory", {}).get("effective_territory_per_admin", 0)
    if et_per_admin and admin_val:
        eff_terr_bd.insert(-1, {"label": "Administration", "value": et_per_admin * admin_val})
    breakdowns["effective_territory"] = eff_terr_bd

    # route_capacity — inject Administration contribution before Total
    route_cap_bd = _field_bd("route_capacity")
    rc_per_admin = schema_properties.get("route_capacity", {}).get("route_capacity_per_admin", 0)
    if rc_per_admin and admin_val:
        route_cap_bd.insert(-1, {"label": "Administration", "value": rc_per_admin * admin_val})
    breakdowns["route_capacity"] = route_cap_bd

    # prestige_gain — custom breakdown matching compute_prestige_gain logic
    if target.get("empire"):
        pg_bd = _field_bd("prestige_gain")
        if pg_bd and pg_bd[-1].get("label") == "Total":
            pg_bd.pop()
        _pg_decay = target.get("empire_prestige_decay", 0)
        if _pg_decay:
            pg_bd.append({"label": "Empire Decay", "value": -_pg_decay})
        if target.get("overlord") and target["overlord"] != "" and target["overlord"] != "None":
            pg_bd.append({"label": "Has Overlord", "value": -15})
        _pg_target_id = str(target.get("_id", ""))
        _pg_pacts = list(category_data["diplo_relations"]["database"].find({
            "$or": [{"nation_1": _pg_target_id}, {"nation_2": _pg_target_id}],
            "pact_type": {"$in": ["Defensive Pact", "Military Alliance"]},
        }, {"pact_type": 1}))
        _pg_pact_loss = sum(5 for p in _pg_pacts)
        if _pg_pact_loss:
            pg_bd.append({"label": f"Diplomatic Pacts ({len(_pg_pacts)})", "value": -min(_pg_pact_loss, 10)})
        _pg_vassals = list(category_data["nations"]["database"].find(
            {"overlord": _pg_target_id}, {"compliance": 1, "_id": 0}
        ))
        _pg_loyal = sum(1 for v in _pg_vassals if v.get("compliance") == "Loyal")
        _pg_disloyal = sum(3 for v in _pg_vassals if v.get("compliance") in ("Rebellious", "Defiant"))
        if _pg_disloyal:
            pg_bd.append({"label": "Disloyal Vassals", "value": -min(_pg_disloyal, 15)})
        if _pg_loyal:
            pg_bd.append({"label": "Loyal Vassals", "value": min(_pg_loyal, 3)})
        _pg_rulers = list(category_data["characters"]["database"].find(
            {"ruling_nation_org": _pg_target_id}, {"_id": 1}
        ))
        _pg_mythical = 0
        for _r in _pg_rulers:
            _pg_mythical += category_data["artifacts"]["database"].count_documents(
                {"owner": str(_r["_id"]), "equipped": True, "rarity": "Mythical"}
            )
        if _pg_mythical:
            pg_bd.append({"label": "Mythical Artifacts", "value": min(_pg_mythical, 1)})
        pg_bd.append({"label": "Total", "value": calculated_values.get("prestige_gain", 0)})
        breakdowns["prestige_gain"] = pg_bd

    # import_slots / export_slots — custom breakdown merging trade_slots + field-specific + charisma + per-admin
    for _cap_field in ("import_slots", "export_slots"):
        _cap_bd = []
        _cap_base = schema_properties.get(_cap_field, {}).get("base_value")
        if _cap_base:
            _cap_bd.append({"label": "Base", "value": _cap_base})
        for _c in contributions:
            _v = _c.modifiers.get(_cap_field, 0) + _c.modifiers.get("trade_slots", 0)
            if _v:
                _cap_bd.append({"label": _c.label, "value": int(_v)})
        _ts_pa = overall_total_modifiers.get("trade_slots_per_admin", 0)
        if _ts_pa and admin_val:
            _cap_bd.append({"label": "Administration", "value": int(_ts_pa * admin_val)})
        _cap_bd.append({"label": "Total", "value": calculated_values.get(_cap_field, 0)})
        breakdowns[_cap_field] = _cap_bd

    # remaining_export/import_slots — show base capacity then per-route usage
    for _slot_field, _cap_field in [("remaining_export_slots", "export_slots"), ("remaining_import_slots", "import_slots")]:
        _slot_bd = [{"label": f"Total {_cap_field.replace('_', ' ').title()}", "value": calculated_values.get(_cap_field, target.get(_cap_field, 0))}]
        for _c in contributions:
            _sv = _c.modifiers.get(_slot_field, 0)
            if _sv:
                _slot_bd.append({"label": _c.label, "value": _sv})
        _slot_bd.append({"label": "Total", "value": calculated_values.get(_slot_field, 0)})
        breakdowns[_slot_field] = _slot_bd

    # Karma — strip _field_bd's premature Total, inject rolling/temporary before the real one
    karma_bd = _field_bd("karma")
    if karma_bd and karma_bd[-1].get("label") == "Total":
        karma_bd.pop()
    rolling   = target.get("rolling_karma", 0)
    temporary = target.get("temporary_karma", 0)
    if rolling:
        karma_bd.append({"label": "Rolling Karma",   "value": rolling})
    if temporary:
        karma_bd.append({"label": "Temporary Karma", "value": temporary})
    karma_bd.append({"label": "Total", "value": calculated_values.get("karma", target.get("karma", 0))})
    breakdowns["karma"] = karma_bd

    # Trade route contributions — fetched early so money_income breakdown can include them
    nation_name_bd = target.get("name", "")
    tr_contribs = []
    if nation_name_bd:
        from helpers.trade_route_helpers import _get_cached_routes, get_trade_route_source_contributions
        tr_routes = _get_cached_routes(target)
        if tr_routes:
            tr_contribs = get_trade_route_source_contributions(nation_name_bd, tr_routes, target=target)
            contributions.extend(tr_contribs)

    # Money income — base + modifier contributions + trade route money lines + total
    base_money = schema_properties.get("money_income", {}).get("base_value", 0)
    money_bd   = []
    if base_money:
        money_bd.append({"label": "Base", "value": base_money})
    for entry in build_field_breakdown("money_income", contributions):
        if entry["value"]:
            money_bd.append({"label": entry["label"], "value": entry["value"]})
    for tc in tr_contribs:
        money_in  = tc.modifiers.get("money_production", 0)
        money_out = tc.modifiers.get("money_consumption", 0)
        if money_in:
            money_bd.append({"label": tc.label, "value": money_in})
        if money_out:
            money_bd.append({"label": tc.label, "value": -money_out})
    # Shared with compute_money_income so the ledger can't silently omit a
    # bonus that's actually baked into the total (see the helper's docstring).
    _, bandit_contribs = get_bandit_camp_income_contributions(str(target.get("_id", "")))
    money_bd.extend(bandit_contribs)
    money_bd.append({"label": "Total",
                     "value": calculated_values.get("money_income", target.get("money_income", 0))})
    breakdowns["money_income"] = money_bd

    # Resources
    for resource in json_data["general_resources"] + json_data["unique_resources"] + json_data["luxury_resources"]:
        key = resource["key"]
        breakdowns["resource_production"][key]  = _resource_bd(key, "production")
        breakdowns["resource_consumption"][key] = _resource_bd(key, "consumption")
        breakdowns["resource_capacity"][key]    = _resource_capacity_bd(key)

    # Per-job production/upkeep breakdowns
    base_job_defs    = json_data.get("jobs", {})
    job_details_calc = calculated_values.get("job_details", {})
    breakdowns["job_production"]  = {}
    breakdowns["job_consumption"] = {}

    for job_key, job_calc in job_details_calc.items():
        base_job = base_job_defs.get(job_key, {})

        prod_bd = {}
        for resource, per_worker in job_calc.get("production", {}).items():
            entries = []
            base_val = base_job.get("production", {}).get(resource, 0)
            if base_val:
                entries.append({"label": "Base", "value": base_val})
            for c in contributions:
                v = (c.modifiers.get(f"{job_key}_{resource}_production", 0)
                     + c.modifiers.get(f"{job_key}_resource_production", 0)
                     + c.modifiers.get(f"job_{resource}_production", 0)
                     + c.modifiers.get("job_resource_production", 0))
                if v:
                    entries.append({"label": c.label, "value": v})
            entries.append({"label": "Total", "value": round(per_worker, 4)})
            prod_bd[resource] = entries
        breakdowns["job_production"][job_key] = prod_bd

        cons_bd = {}
        for resource, per_worker in job_calc.get("upkeep", {}).items():
            entries = []
            base_val = base_job.get("upkeep", {}).get(resource, 0)
            if base_val:
                entries.append({"label": "Base", "value": base_val})
            for c in contributions:
                v = (c.modifiers.get(f"{job_key}_{resource}_upkeep", 0)
                     + c.modifiers.get(f"{job_key}_resource_upkeep", 0)
                     + c.modifiers.get(f"job_{resource}_upkeep", 0)
                     + c.modifiers.get("job_resource_upkeep", 0))
                if v:
                    entries.append({"label": c.label, "value": v})
            entries.append({"label": "Total", "value": per_worker})
            cons_bd[resource] = entries
        breakdowns["job_consumption"][job_key] = cons_bd

    return breakdowns

