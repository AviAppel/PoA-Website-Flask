import math
from app_core import category_data, json_data
from bson.objectid import ObjectId
import copy
from bisect import bisect_right
from calculations.scaling_methods import get_scaling_multiplier

def compute_field(field, target, base_value, field_schema, overall_total_modifiers):
    compute_func = CUSTOM_COMPUTE_FUNCTIONS.get(field, compute_field_default)
    return compute_func(field, target, base_value, field_schema, overall_total_modifiers)

def compute_field_default(field, target, base_value, field_schema, overall_total_modifiers):
    value = base_value + overall_total_modifiers.get(field, 0)
    if field_schema.get("format", None) != "percentage":
        value = int(value)
    return value

def compute_prestige_gain(field, target, base_value, field_schema, overall_total_modifiers):
    value = base_value

    value -= target.get("empire_prestige_decay", 0)

    overlord = target.get("overlord", {})
    if overlord and overlord != "" and overlord != "None":
        value -= 15
        #print(f"Overlord Prestige Loss: {value}")
    
    diplomatic_pacts = []
    
    diplomatic_pacts += list(category_data["diplo_relations"]["database"].find({"nation_1": str(target.get("_id", ""))}))
    diplomatic_pacts += list(category_data["diplo_relations"]["database"].find({"nation_2": str(target.get("_id", ""))}))

    pact_prestige_loss = 0
    for pact in diplomatic_pacts:
        if pact.get("pact_type", "") == "Defensive Pact":
            pact_prestige_loss += 5
        elif pact.get("pact_type", "") == "Military Alliance":
            pact_prestige_loss += 5
    
    #print(f"Pact Prestige Loss: {pact_prestige_loss}")
    value -= min(pact_prestige_loss, 10)

    vassals = list(category_data["nations"]["database"].find({"overlord": str(target.get("_id", ""))}, {"_id": 1, "vassal_type": 1, "compliance": 1}))
    disloyal_vassal_prestige_loss = 0
    loyal_vassal_prestige_gain = 0

    for vassal in vassals:
        if vassal.get("compliance", "") == "Loyal":
            loyal_vassal_prestige_gain += 1
        elif vassal.get("compliance", "") == "Rebellious":
            disloyal_vassal_prestige_loss += 3
        elif vassal.get("compliance", "") == "Defiant":
            disloyal_vassal_prestige_loss += 3

    #print(f"Disloyal Vassal Prestige Loss: {disloyal_vassal_prestige_loss}")
    #print(f"Loyal Vassal Prestige Gain: {loyal_vassal_prestige_gain}")
    value -= min(disloyal_vassal_prestige_loss, 15)
    value += min(loyal_vassal_prestige_gain, 3)

    artifacts = []
    rulers = list(category_data["characters"]["database"].find({"ruling_nation_org": str(target.get("_id", ""))}, {"_id": 1}))
    for ruler in rulers:
        artifacts += list(category_data["artifacts"]["database"].find({"owner": str(ruler["_id"]), "equipped": True}, {"_id": 1, "rarity": 1}))
    mythical_artifact_prestige_gain = 0

    for artifact in artifacts:
        if artifact.get("rarity", "") == "Mythical":
            mythical_artifact_prestige_gain += 1

    #print(f"Mythical Artifact Prestige Gain: {mythical_artifact_prestige_gain}")
    value += min(mythical_artifact_prestige_gain, 1)

    value += overall_total_modifiers.get(field, 0)

    return int(value)

def compute_administration(field, target, base_value, field_schema, overall_total_modifiers):
    production = compute_resource_production("resource_production", target, 0, {}, overall_total_modifiers)
    research_production = production.get("research", 0)

    value = base_value + overall_total_modifiers.get(field, 0)

    admin_per_research = overall_total_modifiers.get("administration_per_research_production", 0)
    if admin_per_research > 0:
        value += research_production // admin_per_research
    
    max_admin_per_research = overall_total_modifiers.get("max_administration_per_research_production", 0)
    if max_admin_per_research > 0:
        max_admin = base_value + (research_production // max_admin_per_research)
        value = min(value, max_admin)
    
    return int(value)

def compute_field_effective_territory(field, target, base_value, field_schema, overall_total_modifiers):
    administration = target.get("administration", 0)
    
    value = base_value + overall_total_modifiers.get(field, 0) + (field_schema.get("effective_territory_per_admin", 0) * administration)
    
    return int(value)

def compute_field_current_territory(field, target, base_value, field_schema, overall_total_modifiers):
    territory_types = copy.deepcopy(target.get("territory_types", {}))

    for terrain, value in territory_types.items():
        effective_territory_multiplier = overall_total_modifiers.get(terrain + "_effective_territory_multiplier", 1) * overall_total_modifiers.get("tile_effective_territory_multiplier", 1)
        territory_types[terrain] = int(math.ceil(value * effective_territory_multiplier))

    value = sum(territory_types.values())
    
    return int(value)

def compute_field_route_capacity(field, target, base_value, field_schema, overall_total_modifiers):
    administration = target.get("administration", 0)

    value = base_value + overall_total_modifiers.get(field, 0) + (field_schema.get("route_capacity_per_admin", 0) * administration)

    return int(value)
    
def compute_field_karma(field, target, base_value, field_schema, overall_total_modifiers):
    rolling_karma = int(target.get("rolling_karma", 0))
    temporary_karma = int(target.get("temporary_karma", 0))

    value = base_value + overall_total_modifiers.get(field, 0) + rolling_karma + temporary_karma
    
    return int(value)

def compute_diplomatic_check_modifier(field, target, base_value, field_schema, overall_total_modifiers):
    """Reference value for human-adjudicated diplomatic checks (RP rolls) —
    the game has no automated diplomacy-check mechanic to hook into, so this
    is purely informational, following the infamy tier table."""
    infamy = target.get("infamy", 0)
    if infamy <= 0:
        infamy_penalty = 0
    elif infamy < 10:
        infamy_penalty = -2
    elif infamy < 20:
        infamy_penalty = -4
    elif infamy < 30:
        infamy_penalty = -6
    elif infamy < 50:
        infamy_penalty = -8
    else:
        infamy_penalty = -10

    value = base_value + infamy_penalty + overall_total_modifiers.get(field, 0)
    return int(value)

def compute_disobey_chance(field, target, base_value, field_schema, overall_total_modifiers):
    compliance = target.get("compliance", "None")
    
    value = 0

    match compliance:
        case "Rebellious":
            value = 0.5
        case "Defiant":
            value = 0.25
        case "Neutral":
            value = 0.15
        case "Compliant":
            value = 0.1

    value += overall_total_modifiers.get(field, 0)
    value = round(max(value, 0), 2)

    return value

def compute_rebellion_chance(field, target, base_value, field_schema, overall_total_modifiers):
    # Base per-compliance-level value now comes from the "compliance" law
    # (json-data/schemas/nations.json), folded into overall_total_modifiers
    # alongside any tech/trait modifiers targeting this field.
    compliance = target.get("compliance", "None")

    value = base_value + overall_total_modifiers.get(field, 0)

    if compliance in ("Defiant", "Neutral"):
        value += overall_total_modifiers.get("rebellion_chance_above_rebellious", 0)

    value = round(max(value, 0), 2)

    return value

def compute_concessions_chance(field, target, base_value, field_schema, overall_total_modifiers):
    # Base per-compliance-level value now comes from the "compliance" law
    # (json-data/schemas/nations.json), folded into overall_total_modifiers
    # alongside any tech/trait modifiers targeting this field.
    value = base_value + overall_total_modifiers.get(field, 0)
    value = round(max(value, 0), 2)

    return value

def compute_concessions_qty(field, target, base_value, field_schema, overall_total_modifiers):
    value = base_value + overall_total_modifiers.get(field, 0)
    value *= overall_total_modifiers.get("concessions_qty_mult", 1)

    return int(value)

def compute_compliance_gain_chance(field, target, base_value, field_schema, overall_total_modifiers):
    # No base value — this chance is purely modifier-driven (tech/traits/laws).
    value = base_value + overall_total_modifiers.get(field, 0)
    value = round(max(value, 0), 2)

    return value

def compute_compliance_loss_chance(field, target, base_value, field_schema, overall_total_modifiers):
    # Base per-compliance-level value now comes from the "compliance" law
    # (json-data/schemas/nations.json), folded into overall_total_modifiers
    # alongside any tech/trait modifiers targeting this field — including
    # the race "Mindless" negative_trait's own +100% (nation_compliance_
    # loss_chance: 1.0 in json-data/schemas/races.json), which is where a
    # vassal with that trait's guaranteed-loss-every-session behavior
    # actually comes from. Do not also special-case it here: that field
    # already flows through the generic primary_race external_calculation_
    # requirements pull (collect_external_requirements), so adding a second
    # adjustment here would double-apply it for any nation whose race
    # happens to also match some other special case.
    value = base_value + overall_total_modifiers.get(field, 0)
    value = round(max(value, 0), 2)

    return value

def compute_working_pop_count(field, target, base_value, field_schema, overall_total_modifiers):
    workers_assigned = target.get("jobs", {})

    if not workers_assigned:
        return 0

    # job_details only contains jobs that currently meet their requirements
    # (e.g. still have the district they need) — exclude the rest so pops
    # stuck on a now-inaccessible job stop counting as "working".
    job_details = target.get("job_details")
    if job_details is not None:
        workers_assigned = {job: count for job, count in workers_assigned.items() if job in job_details}

    value = sum(workers_assigned.values())
    if value is None:
        value = 0

    return int(value)

def compute_pop_count(field, target, base_value, field_schema, overall_total_modifiers):
    pop_database = category_data["pops"]["database"]
    target_id = str(target.get("_id", ""))
    calc_cache = target.get("_calc_cache", {})

    if "pop_count" in calc_cache:
        pop_count = int(calc_cache.get("pop_count", 0) + overall_total_modifiers.get(field, 0))
    else:
        pop_count = int(pop_database.count_documents({"nation": target_id, "slave": {"$ne": True}}) + overall_total_modifiers.get(field, 0))
    
    return int(pop_count)

def compute_effective_pop_capacity(field, target, base_value, field_schema, overall_total_modifiers):
    effective_pop_cap_from_vassals = 0
    if overall_total_modifiers.get("nomad_pop_capacity_per_vassal", 0) > 0 and overall_total_modifiers.get("nomadic", 0) > 0:
        nation_database = category_data["nations"]["database"]
        target_id = str(target.get("_id", ""))
        calc_cache = target.get("_calc_cache", {})
        if "vassal_count" in calc_cache:
            vassal_count = int(calc_cache.get("vassal_count", 0))
        else:
            vassal_count = int(nation_database.count_documents({"overlord": target_id}))

        effective_pop_cap_from_vassals = vassal_count * overall_total_modifiers.get("nomad_pop_capacity_per_vassal", 0)
    
    effective_pop_cap = int(base_value + overall_total_modifiers.get(field, 0) + effective_pop_cap_from_vassals)
    
    return effective_pop_cap

def compute_minority_count(field, target, base_value, field_schema, overall_total_modifiers):
    pop_database = category_data["pops"]["database"]
    target_id = str(target.get("_id", ""))
    
    minority_count = 0
    
    known_cultures = [target.get("primary_culture", "")]
    known_religions = [target.get("primary_religion", "")]
    calc_cache = target.get("_calc_cache", {})

    if "pops" in calc_cache:
        relevant_pops = calc_cache.get("pops", [])
    else:
        relevant_pops = list(pop_database.find({"nation": target_id}, {"culture": 1, "religion": 1}))
    
    for pop in relevant_pops:
        if not pop.get("culture", "") in known_cultures:
            known_cultures.append(pop.get("culture", ""))
            minority_count += 1
        if not pop.get("religion", "") in known_religions:
            known_religions.append(pop.get("religion", ""))
            minority_count += 1
    
    minority_count += overall_total_modifiers.get(field, 0)
    
    return int(minority_count)

def compute_stability_gain_chance(field, target, base_value, field_schema, overall_total_modifiers):
    karma = target.get("karma", 0)
    unique_minority_count = target.get("unique_minority_count", 0)
    minority_impact = 1 + overall_total_modifiers.get("minority_impact", 0)
    pop_count = target.get("pop_count", 0)
    road_usage = target.get("road_usage", 0)
    war = False
    territory_types = target.get("territory_types", {})

    production = compute_resource_production("resource_production", target, 0, {}, overall_total_modifiers)

    total_production = sum(production.values())

    stability_gain_chance_from_resource_production = overall_total_modifiers.get("stability_gain_chance_per_resource_production", 0) * total_production

    karma_stability_gain = max(min(karma * overall_total_modifiers.get("stability_gain_chance_per_positive_karma", 0), overall_total_modifiers.get("max_stability_gain_chance_per_positive_karma", 0)), 0)
    minority_stability_gain = max(min(unique_minority_count * minority_impact * overall_total_modifiers.get("stability_gain_chance_per_unique_minority", 0), overall_total_modifiers.get("max_stability_gain_chance_per_unique_minority", 0)), 0)
    pop_stability_gain = pop_count * overall_total_modifiers.get("stability_gain_chance_per_pop", 0)
    road_stability_gain = int(road_usage) * overall_total_modifiers.get("stability_gain_chance_per_road_usage", 0)
    war_stability_gain = 0
    if war:
        war_stability_gain = overall_total_modifiers.get("stability_gain_chance_while_at_war", 0)
    else:
        war_stability_gain = overall_total_modifiers.get("stability_gain_chance_while_at_peace", 0)

    if unique_minority_count == 0:
        minority_stability_gain += overall_total_modifiers.get("homogeneous_stability_gain_chance", 0)

    foreign_religious_pop_stability_gain = 0

    if overall_total_modifiers.get("stability_gain_chance_per_foreign_religious_pop", 0) != 0:
        pop_database = category_data["pops"]["database"]
        religion_id = str(target.get("primary_religion", ""))
        nation_id = str(target.get("_id", ""))
        
        foreign_religious_pop_count = pop_database.count_documents({"nation": {"$ne": nation_id}, "religion": religion_id})
        
        foreign_religious_pop_stability_gain = foreign_religious_pop_count * overall_total_modifiers.get("stability_gain_chance_per_foreign_religious_pop", 0)
        foreign_religious_pop_stability_gain = max(foreign_religious_pop_stability_gain, overall_total_modifiers.get("max_stability_gain_chance_per_foreign_religious_pop", 0))
    
    terrain_stability_gain = 0

    for terrain, terrain_count in territory_types.items():
        if overall_total_modifiers.get("stability_gain_chance_per_tile", 0) != 0 or overall_total_modifiers.get("stability_gain_chance_per_" + terrain, 0) != 0:
            terrain_stability_gain += (overall_total_modifiers.get("stability_gain_chance_per_tile", 0) + overall_total_modifiers.get("stability_gain_chance_per_" + terrain, 0)) * terrain_count
    
    max_stability_gain_chance = 1 + overall_total_modifiers.get("max_stability_gain_chance", 0)

    value = round(min(max(base_value + overall_total_modifiers.get(field, 0) + karma_stability_gain + minority_stability_gain + pop_stability_gain + stability_gain_chance_from_resource_production + road_stability_gain + war_stability_gain + foreign_religious_pop_stability_gain + terrain_stability_gain, 0), max_stability_gain_chance), 2)

    return value

def compute_stability_loss_chance(field, target, base_value, field_schema, overall_total_modifiers):
    karma = target.get("karma", 0)
    unique_minority_count = target.get("unique_minority_count", 0)
    minority_impact = 1 + overall_total_modifiers.get("minority_impact", 0)
    pop_count = target.get("pop_count", 0)
    stability = target.get("stability", "Unknown")
    road_usage = target.get("road_usage", 0)
    war = False

    karma_stability_loss = max(min(-karma * overall_total_modifiers.get("stability_loss_chance_per_negative_karma", 0), overall_total_modifiers.get("max_stability_loss_chance_per_negative_karma", 0)), 0)
    minority_stability_loss = max(min(unique_minority_count * minority_impact * overall_total_modifiers.get("stability_loss_chance_per_unique_minority", 0), overall_total_modifiers.get("max_stability_loss_chance_per_unique_minority", 0)), 0)
    pop_stability_loss = pop_count * overall_total_modifiers.get("stability_loss_chance_per_pop", 0)
    road_stability_loss = int(road_usage) * overall_total_modifiers.get("stability_loss_chance_per_road_usage", 0)
    war_stability_loss = 0
    if war:
        war_stability_loss = overall_total_modifiers.get("stability_loss_chance_while_at_war", 0)
    else:
        war_stability_loss = overall_total_modifiers.get("stability_loss_chance_while_at_peace", 0)

    if unique_minority_count == 0:
        minority_stability_loss += overall_total_modifiers.get("homogeneous_stability_loss_chance", 0)

    stab_loss_chance_from_stability = 0
    if stability == "United":
        stab_loss_chance_from_stability = overall_total_modifiers.get("stability_loss_chance_at_united", 0)
    elif stability == "Stable":
        stab_loss_chance_from_stability = overall_total_modifiers.get("stability_loss_chance_at_stable", 0)
    
    stability_loss_chance_per_bloodthirsty_pop = overall_total_modifiers.get("stability_loss_chance_per_bloodthirsty_pop", 0)
    if stability_loss_chance_per_bloodthirsty_pop > 0:
        calc_cache = target.get("_calc_cache", {})
        if "bloodthirsty_pop_count" in calc_cache:
            bloodthirsty_pop_count = calc_cache.get("bloodthirsty_pop_count", 0)
        else:
            pop_database = category_data["pops"]["database"]
            target_id = str(target.get("_id", ""))

            pops = pop_database.find({"nation": target_id}, {"race": 1})
            pop_races = [pop.get("race", "") for pop in pops if pop.get("race")]
            bloodthirsty_pop_count = 0
            pop_races_set = list(set(copy.deepcopy(pop_races)))
            pop_race_ids = []
            for race in pop_races_set:
                try:
                    pop_race_ids.append(ObjectId(race))
                except Exception:
                    continue
            races = category_data["races"]["database"].find({"_id": {"$in": pop_race_ids}}, {"_id": 1, "negative_trait": 1})
            race_dict = {str(race["_id"]): race.get("negative_trait", "") for race in races}
            for race in pop_races:
                if race_dict.get(race, "") == "Bloodthirsty":
                    bloodthirsty_pop_count += 1
        
        pop_stability_loss += bloodthirsty_pop_count * stability_loss_chance_per_bloodthirsty_pop

    infamy = target.get("infamy", 0)
    if infamy < 10:
        infamy_stability_loss = 0.0
    elif infamy < 20:
        infamy_stability_loss = 0.20
    elif infamy < 30:
        infamy_stability_loss = 0.30
    elif infamy < 50:
        infamy_stability_loss = 0.40
    else:
        infamy_stability_loss = infamy * 0.01
    infamy_stability_loss *= 1 + overall_total_modifiers.get("stability_loss_chance_from_infamy_mult", 0)

    max_stability_loss_chance = 3 + overall_total_modifiers.get("max_stability_loss_chance", 0)

    value = round(min(max(base_value + overall_total_modifiers.get(field, 0) + karma_stability_loss + minority_stability_loss + pop_stability_loss + stab_loss_chance_from_stability + road_stability_loss + war_stability_loss + infamy_stability_loss, 0), max_stability_loss_chance), 2)

    return value

def compute_passive_expansion_chance(field, target, base_value, field_schema, overall_total_modifiers):
    current_territory = target.get("current_territory", 0)
    effective_territory = target.get("effective_territory", 0)
    value = base_value + overall_total_modifiers.get(field, 0)
    if current_territory > effective_territory:
        value += overall_total_modifiers.get("passive_expansion_chance_above_effective_territory", 0)
    value = min(value, overall_total_modifiers.get("max_passive_expansion_chance", 1))
    value = round(max(value, 0), 2)

    return value

def compute_district_slots(field, target, base_value, field_schema, overall_total_modifiers):
    pop_count = target.get("pop_count", 0)

    pop_count -= overall_total_modifiers.get("district_pop_requirement", 0)

    pops_per_district_slot = json_data["pops_per_district_slot"]
    
    pop_value = math.floor(pop_count / pops_per_district_slot)
    
    value = base_value + overall_total_modifiers.get(field, 0) + pop_value
    
    return int(value)

def compute_unit_count(field, target, base_value, field_schema, overall_total_modifiers):
    unit_field = field.replace("_count", "s")
    units_assigned = target.get(unit_field, {})

    if not units_assigned:
        return 0

    # unit_details only contains units that currently meet their requirements
    # (e.g. still have the district they need) — exclude the rest so units
    # stranded by a dismantled building stop counting towards the total.
    details_field = field.replace("_count", "_details")
    unit_details = target.get(details_field)
    if unit_details is not None:
        units_assigned = {unit: count for unit, count in units_assigned.items() if unit in unit_details}

    value = sum(units_assigned.values())
    if value is None:
        value = 0

    return int(value)

def compute_unit_capacity(field, target, base_value, field_schema, overall_total_modifiers):
    pop_count = target.get("pop_count", 0)

    unit_cap_from_pops = math.ceil(pop_count * (overall_total_modifiers.get("recruit_percentage", 0)))

    value = base_value + overall_total_modifiers.get(field, 0) + unit_cap_from_pops

    return int(value)

def compute_support_unit_capacity(field, target, base_value, field_schema, overall_total_modifiers):
    # Support capacity = half of land unit capacity (already precalculated into target)
    land_unit_capacity = target.get("land_unit_capacity", 0)
    extra = base_value + overall_total_modifiers.get(field, 0)
    return max(0, land_unit_capacity // 2 + extra)

def compute_money_income(field, target, base_value, field_schema, overall_total_modifiers):
    from helpers.undead_horde_helpers import nation_is_undead_horde
    if nation_is_undead_horde(target):
        return 0

    pop_count = target.get("pop_count", 0)

    value = base_value + overall_total_modifiers.get(field, 0) + (pop_count * overall_total_modifiers.get("money_income_per_pop", 0))

    money_stockpile = target.get("money", 0)
    money_income_per_money_storage = overall_total_modifiers.get("money_income_per_money_storage", 0)
    max_money_income_per_stockpile = overall_total_modifiers.get("max_money_income_per_money_storage", 0)
    if money_income_per_money_storage > 0:
        value += min((money_stockpile // money_income_per_money_storage) * 100, max_money_income_per_stockpile)  #money_income_per_stockpile gives $100 per x amount in stockpile

    nation_name = target.get("name", "")
    if nation_name:
        from helpers.trade_route_helpers import _get_cached_routes, get_trade_route_resource_net
        routes = _get_cached_routes(target)
        if routes:
            net = get_trade_route_resource_net(nation_name, routes, target=target)
            value += net.get("money", 0)

    # Gate only — overall_total_modifiers' value is summed across EVERY
    # market the nation belongs to (modifier_prefix "member" in
    # nations.json), so if the nation is in two Illicit markets this is
    # already 400, not 200. get_bandit_camp_income_contributions computes
    # the real, correctly-scoped amount itself rather than using this as a
    # rate — this is just a cheap check to skip the DB queries entirely for
    # nations in no Illicit market at all.
    if overall_total_modifiers.get("money_income_per_bandit_camp", 0):
        bandit_bonus, _ = get_bandit_camp_income_contributions(str(target.get("_id", "")))
        value += bandit_bonus

    return int(value)


def compute_merchant_income(field, target, base_value, field_schema, overall_total_modifiers):
    """Merchant equivalent of compute_money_income's trade-route wiring —
    merchants have no pop_count/undead-horde/bandit-camp mechanics, so this
    is just the base (reputation law) value, modifiers, and net money moved
    by any active trade routes involving this merchant."""
    value = base_value + overall_total_modifiers.get(field, 0)

    merchant_name = target.get("name", "")
    if merchant_name:
        from helpers.trade_route_helpers import _get_cached_routes, get_trade_route_resource_net
        routes = _get_cached_routes(target)
        if routes:
            net = get_trade_route_resource_net(merchant_name, routes, target=target)
            value += net.get("money", 0)

    return int(value)


def get_bandit_camp_income_contributions(nation_id_str):
    """Return (total_bonus, [{"label", "value"}, ...]) for the Illicit-market
    bandit-camp income bonus (markets.json: Illicit grants
    member_nation_money_income_per_bandit_camp per camp in that market).

    Shared by compute_money_income (the actual money_income value) and
    compute_nation_breakdowns (the displayed income ledger) so they can't
    drift apart the way they did before this existed — the value silently
    included this bonus while the ledger never showed a line for it,
    making a correctly-functioning bonus look broken/missing to players.

    One entry per Illicit market the nation belongs to that has bandit
    camps assigned to it (bandit camps store their market by NAME — the
    paint tool's dropdown uses market.name as its option value, not the
    market's _id — see hex-map.js's bandit_market select), each market's
    own camp count multiplied by the flat per-camp rate. Summing per-market
    contributions (rather than one combined rate times a combined count)
    is what keeps a nation in 2+ Illicit markets from having the rate
    double-applied against every market's camps at once."""
    if not nation_id_str:
        return 0, []
    from app_core import mongo as _mongo
    market_ids = [
        lnk["market"] for lnk in
        _mongo.db.market_links.find({"member": nation_id_str}, {"market": 1})
        if lnk.get("market")
    ]
    if not market_ids:
        return 0, []
    market_object_ids = []
    for mid in market_ids:
        try:
            market_object_ids.append(ObjectId(mid))
        except Exception:
            pass
    # Only markets actually typed "Illicit" grant this bonus — a nation can
    # belong to several markets at once (2-3 trade_slots), and non-Illicit
    # memberships must not contribute their bandit camps here.
    illicit_market_names = [
        m["name"] for m in _mongo.db.markets.find(
            {"_id": {"$in": market_object_ids}, "market_type": "Illicit"}, {"name": 1}
        ) if m.get("name")
    ]
    if not illicit_market_names:
        return 0, []
    illicit_rate = (
        category_data["markets"]["schema"]["properties"]["market_type"]["laws"]
        .get("Illicit", {})
        .get("member_nation_money_income_per_bandit_camp", 0)
    )
    if not illicit_rate:
        return 0, []
    counts_by_market = {
        doc["_id"]: doc["count"] for doc in _mongo.db.hex_map_tiles.aggregate([
            {"$match": {"bandit_camp.market": {"$in": illicit_market_names}}},
            {"$group": {"_id": "$bandit_camp.market", "count": {"$sum": 1}}},
        ])
    }
    total = 0
    contributions = []
    for market_name in illicit_market_names:
        count = counts_by_market.get(market_name, 0)
        if count:
            bonus = int(illicit_rate * count)
            total += bonus
            camp_word = "camp" if count == 1 else "camps"
            contributions.append({
                "label": f"Bandit Camp: {market_name} ({count} {camp_word})",
                "value": bonus,
            })
    return total, contributions
    
def compute_resource_production(field, target, base_value, field_schema, overall_total_modifiers):
    from helpers.undead_horde_helpers import nation_is_undead_horde
    if nation_is_undead_horde(target):
        all_resources = json_data["general_resources"] + json_data["unique_resources"] + json_data["luxury_resources"]
        return {r["key"]: 0 for r in all_resources}

    production_dict = {}

    production_of_available_nodes = overall_total_modifiers.get("production_of_available_nodes", 0)  #TODO:  Figure out how to calculate which nodes the nation has for this modifier
    ignore_nodes = overall_total_modifiers.get("ignore_nodes", 0)
    ignore_non_research_nodes = overall_total_modifiers.get("ignore_non_research_nodes", 0)
    resource_node_value = overall_total_modifiers.get("resource_node_value", 0)
    naval_unit_count = 0
    if "naval_unit_count" in target:
        naval_unit_count = compute_unit_count("naval_unit_count", target, 0, {}, overall_total_modifiers)

    all_resources = json_data["general_resources"] + json_data["unique_resources"]

    for resource in all_resources:
        specific_resource_production = 0
        specific_resource_node_value = resource_node_value + overall_total_modifiers.get(resource["key"] + "_node_value", 0)
        modifiers_to_check = [resource["key"] + "_production", "resource_production"]
        for modifier in modifiers_to_check:
            specific_resource_production += overall_total_modifiers.get(modifier, 0)

        skip_nodes = (
            ignore_nodes >= 1
            or (ignore_non_research_nodes >= 1 and resource["key"] != "research")
            or overall_total_modifiers.get("ignore_" + resource["key"] + "_nodes", 0) >= 1
        )
        if not skip_nodes:
            resource_nodes = overall_total_modifiers.get(resource["key"] + "_nodes", 0)
            specific_resource_production += resource_nodes * (2 + specific_resource_node_value)
        

        if overall_total_modifiers.get(resource["key"] + "_production_per_naval_unit", 0) > 0:
            specific_resource_production += int(math.floor(naval_unit_count * overall_total_modifiers.get(resource["key"] + "_production_per_naval_unit", 0)))
        
        if resource["key"] == "food":
            food_stockpile = target.get("resource_storage", {}).get("food", 0)
            food_production_per_stockpiled_food = overall_total_modifiers.get("food_production_per_stockpiled_food", 0)
            max_food_production_per_stockpiled_food = overall_total_modifiers.get("max_food_production_per_stockpiled_food", 0)
            if food_production_per_stockpiled_food > 0:
                specific_resource_production += min(food_stockpile // food_production_per_stockpiled_food, max_food_production_per_stockpiled_food)

        if resource["key"] == "research":
            pop_database = category_data["pops"]["database"]
            pops = pop_database.find({"nation": str(target.get("_id", ""))})
            religiously_homogeneous = True
            for pop in pops:
                if pop.get("religion", "") != target.get("primary_religion", ""):
                    religiously_homogeneous = False
                    break
            
            if religiously_homogeneous:
                specific_resource_production += overall_total_modifiers.get("research_production_if_religously_homogeneous", 0)

        specific_resource_production = max(specific_resource_production, 0)

        if overall_total_modifiers.get("locks_" + resource["key"] + "_production", 0) > 0:
            specific_resource_production = 0

        production_dict[resource["key"]] = int(specific_resource_production)

    # Luxury resources: 1 per active node (built, or any node for nomadic nations),
    # plus any direct "{key}_production" modifier (e.g. merchant districts, which
    # have no map nodes and so can only ever grant luxury resources this way),
    # plus "luxury_resource_production" — a category-wide bonus applying to
    # every luxury resource at once (the luxury equivalent of the plain
    # "resource_production" modifier general/unique resources already get
    # above; luxury resources are computed separately so they never saw it).
    luxury_production_bonus = overall_total_modifiers.get("luxury_resource_production", 0)
    for resource in json_data["luxury_resources"]:
        key = resource["key"]
        node_production = overall_total_modifiers.get(key + "_nodes", 0)
        direct_production = overall_total_modifiers.get(key + "_production", 0) + luxury_production_bonus
        production_dict[key] = max(node_production + direct_production, 0)

    # Trade route imports
    nation_name = target.get("name", "")
    if nation_name:
        from helpers.trade_route_helpers import _get_cached_routes, get_trade_route_resource_net
        routes = _get_cached_routes(target)
        if routes:
            net = get_trade_route_resource_net(nation_name, routes, target=target)
            for resource, delta in net.items():
                if delta > 0:
                    production_dict[resource] = production_dict.get(resource, 0) + int(delta)

    return production_dict

def compute_resource_consumption(field, target, base_value, field_schema, overall_total_modifiers):
    from helpers.undead_horde_helpers import nation_is_undead_horde
    if nation_is_undead_horde(target):
        all_resources = json_data["general_resources"] + json_data["unique_resources"]
        return {r["key"]: 0 for r in all_resources}

    all_resources = json_data["general_resources"] + json_data["unique_resources"]
    resource_keys = {r["key"] for r in all_resources}
    pop_count = target.get("pop_count", 0)

    # First pass: base consumption for each resource
    consumption_dict = {}
    for resource in all_resources:
        specific_resource_consumption = 0
        for modifier in [resource["key"] + "_consumption", "resource_consumption"]:
            specific_resource_consumption += overall_total_modifiers.get(modifier, 0)

        if resource["key"] == "food":
            food_consumption_per_pop = 1 + overall_total_modifiers.get("food_consumption_per_pop", 0)
            food_consumption = pop_count * food_consumption_per_pop
            food_consumption = math.ceil(food_consumption) if food_consumption_per_pop < 1 else math.floor(food_consumption)
            specific_resource_consumption += food_consumption
        elif resource["key"] == "research":
            techs = target.get("technologies") or {}
            for _, details in (techs.items() if isinstance(techs, dict) else []):
                specific_resource_consumption += details.get("investing", 0)

        consumption_dict[resource["key"]] = max(specific_resource_consumption, 0)

    # Second pass: apply consumption conversions
    # Modifier keys have the form "{resource_from}_to_{resource_to}_consumption_conversion"
    for r_from in resource_keys:
        for r_to in resource_keys:
            ratio = overall_total_modifiers.get(f"{r_from}_to_{r_to}_consumption_conversion", 0)
            if ratio and r_from != r_to:
                consumption_dict[r_to] = consumption_dict.get(r_to, 0) + consumption_dict.get(r_from, 0) * ratio
                consumption_dict[r_from] = 0

    # Luxury resources have no consumption by default — nothing eats them
    # each session — but "{key}_consumption" (a specific luxury resource)
    # and "luxury_resource_consumption" (a category-wide bonus applying to
    # every luxury resource at once, the luxury equivalent of the plain
    # "resource_consumption" modifier general/unique resources already get
    # above) can now make a nation actually consume them.
    luxury_consumption_bonus = overall_total_modifiers.get("luxury_resource_consumption", 0)
    for resource in json_data["luxury_resources"]:
        key = resource["key"]
        specific_luxury_consumption = overall_total_modifiers.get(key + "_consumption", 0) + luxury_consumption_bonus
        consumption_dict[key] = max(specific_luxury_consumption, 0)

    # Trade route exports
    nation_name = target.get("name", "")
    if nation_name:
        from helpers.trade_route_helpers import _get_cached_routes, get_trade_route_resource_net
        routes = _get_cached_routes(target)
        if routes:
            net = get_trade_route_resource_net(nation_name, routes, target=target)
            for resource, delta in net.items():
                if delta < 0:
                    consumption_dict[resource] = consumption_dict.get(resource, 0) + int(abs(delta))

    return {k: int(max(v, 0)) for k, v in consumption_dict.items()}

def compute_mrp_bonuses(field, target, base_value, field_schema, overall_total_modifiers):
    """Dynamic map of mrp_{key}_bonus / mrp_all_bonus -> summed value.
    Unlike resource_windfall_on_X, individual mech RP keys are admin-defined
    and open-ended (new ones can be created without a deploy), so they can't
    be pre-declared as their own schema fields the way a fixed small set of
    trigger types can. Instead this scans overall_total_modifiers (already
    populated from laws/districts/wonders/traits/nation modifiers by the time
    custom compute functions run) for any field matching the mrp_*_bonus
    naming convention and captures it directly."""
    return {
        k: v for k, v in overall_total_modifiers.items()
        if k.startswith("mrp_") and k.endswith("_bonus")
    }

def compute_resource_excess(field, target, base_value, field_schema, overall_total_modifiers):
    excess_dict = {}
    
    production_dict = target.get("resource_production", {})
    consumption_dict = target.get("resource_consumption", {})
    
    all_resources = json_data["general_resources"] + json_data["unique_resources"] + json_data["luxury_resources"]

    for resource in all_resources:
        excess_dict[resource["key"]] = int(production_dict.get(resource["key"], 0) - consumption_dict.get(resource["key"], 0))

    return excess_dict

def compute_money_capacity(field, target, base_value, field_schema, overall_total_modifiers):
    """Money capacity: base + the Money Capacity modifier + the Resource
    Storage Capacity modifier with Money picked as its resource. The
    modifier editor offers Money in that modifier's resource list, which
    stores it as "money_storage_capacity"; money isn't one of the resources
    in the resource storage tables, so without this it raised nothing."""
    value = (base_value
             + overall_total_modifiers.get("money_capacity", 0)
             + overall_total_modifiers.get("money_storage_capacity", 0))
    return int(value)

def compute_nation_resource_storage_capacity(field, target, base_value, field_schema, overall_total_modifiers):
    storage_dict = {}

    all_resources = json_data["general_resources"] + json_data["unique_resources"] + json_data["luxury_resources"]

    for resource in all_resources:
        specific_resource_storage = resource["base_storage"]
        specific_resource_storage += overall_total_modifiers.get(resource["key"] + "_storage_capacity", 0)
        if specific_resource_storage > 0:
            specific_resource_storage += overall_total_modifiers.get("resource_storage_capacity", 0)
        storage_dict[resource["key"]] = int(specific_resource_storage)

    return storage_dict

def compute_merchant_resource_storage_capacity(field, target, base_value, field_schema, overall_total_modifiers):
    storage_dict = {}

    all_resources = json_data["general_resources"] + json_data["unique_resources"] + json_data["luxury_resources"]

    for resource in all_resources:
        if resource.get("merchant_ineligible"):
            storage_dict[resource["key"]] = 0
            continue
        specific_resource_storage = resource["base_storage"]
        specific_resource_storage += overall_total_modifiers.get(resource["key"] + "_storage_capacity", 0)
        if specific_resource_storage > 0:
            specific_resource_storage += overall_total_modifiers.get("resource_storage_capacity", 0)
        storage_dict[resource["key"]] = int(specific_resource_storage)

    return storage_dict

def compute_market_resource_storage_capacity(field, target, base_value, field_schema, overall_total_modifiers):
    storage_dict = {}

    all_resources = json_data["general_resources"] + json_data["unique_resources"]

    for resource in all_resources:
        specific_resource_storage = 0
        specific_resource_storage += overall_total_modifiers.get(resource["key"] + "_storage_capacity", 0)
        specific_resource_storage += overall_total_modifiers.get("resource_storage_capacity", 0)
        storage_dict[resource["key"]] = int(specific_resource_storage)

    return storage_dict

def compute_trade_risk(field, target, base_value, field_schema, overall_total_modifiers):
    """Purely informational risk indicator shown to players: 0% normally,
    50% the moment this market has a bandit camp anywhere in it. No longer
    additive from protection stance / market type / owner units — those all
    now affect bandit_camp_spawn_chance instead (the actual lever that
    prevents/attracts a camp in the first place; see
    compute_bandit_camp_spawn_chance). This deliberately ignores
    overall_total_modifiers entirely so it stays a clean binary signal."""
    market_name = target.get("name", "")
    if not market_name:
        return 0.0
    from app_core import mongo as _mongo
    has_camp = _mongo.db.hex_map_tiles.find_one({"bandit_camp.market": market_name}, {"_id": 1}) is not None
    return 0.5 if has_camp else 0.0


BANDIT_CAMP_SPAWN_CHANCE_FLOOR = 0.05


def get_bandit_camp_spawn_chance_unit_contributions(target, overall_total_modifiers):
    """Return (total_bonus, [{"label", "value"}, ...]) for every contribution
    to a market's bandit_camp_spawn_chance that depends on the market HEAD
    nation's own live data rather than a flat rate: the Maritime/Militant/
    Luxury market-type per-owner-unit/luxury rates (markets.json), and any
    government-type law modifier scoped "nation_market" that the head's own
    government_type grants (e.g. Imperial Council's per-unit trade-security
    reduction — nations.json government_type.laws). overall_total_modifiers
    only carries flat per-unit RATES, not the actual unit/resource counts to
    multiply them by, so this has to go fetch the head nation itself.

    Shared by compute_bandit_camp_spawn_chance (the real value) and
    compute_nation_breakdowns (the displayed ledger) so they can't drift
    apart, the same reason get_bandit_camp_income_contributions exists for
    money_income."""
    entries = []
    total = 0.0

    per_naval  = overall_total_modifiers.get("bandit_camp_spawn_chance_per_owner_naval_unit", 0)
    per_land   = overall_total_modifiers.get("bandit_camp_spawn_chance_per_owner_land_unit",  0)
    per_luxury = overall_total_modifiers.get("bandit_camp_spawn_chance_per_owner_luxury",     0)

    head_id = target.get("market_head", "")
    if not head_id:
        return 0.0, []

    from app_core import mongo as _mongo
    try:
        head = _mongo.db.nations.find_one(
            {"_id": ObjectId(head_id)},
            {"naval_unit_count": 1, "land_unit_count": 1, "resource_storage": 1,
             "government_type": 1, "land_units": 1, "naval_units": 1},
        )
    except Exception:
        head = None
    if not head:
        return 0.0, []

    tier_mult = max(1, int(overall_total_modifiers.get("market_tier_multiplier", 1)))

    if per_naval:
        count = head.get("naval_unit_count", 0)
        v = per_naval * tier_mult * count
        if v:
            entries.append({"label": "Owner Naval Units", "value": v})
            total += v
    if per_land:
        count = head.get("land_unit_count", 0)
        v = per_land * tier_mult * count
        if v:
            entries.append({"label": "Owner Land Units", "value": v})
            total += v
    if per_luxury:
        luxury_keys = {r["key"] for r in json_data.get("luxury_resources", [])}
        storage = head.get("resource_storage", {}) or {}
        luxury_count = sum(
            v for k, v in storage.items()
            if k in luxury_keys and isinstance(v, (int, float)) and v > 0
        )
        v = per_luxury * luxury_count
        if v:
            entries.append({"label": "Owner Luxury Resources", "value": v})
            total += v

    gov_type = head.get("government_type", "")
    if gov_type:
        nations_schema = category_data.get("nations", {}).get("schema", {})
        gov_law = nations_schema.get("properties", {}).get("government_type", {}).get("laws", {}).get(gov_type, {})
        if gov_law.get("_modifiers"):
            from calculations.source_adapters import _resolve_modifier_type
            for mod in gov_law["_modifiers"]:
                if mod.get("scope") != "nation_market":
                    continue
                if _resolve_modifier_type(mod) != "bandit_camp_spawn_chance":
                    continue
                value = mod.get("value", 0)
                scaling = mod.get("scaling", "flat")
                if scaling and scaling != "flat":
                    scaling_x = float(mod.get("scaling_x") or 1)
                    scaling_extra = mod.get("scaling_extra") or ""
                    value *= get_scaling_multiplier(scaling, head, scaling_x=scaling_x, scaling_extra=scaling_extra)
                if value:
                    entries.append({"label": f"{gov_type} (Market Head)", "value": value})
                    total += value

    return total, entries


def compute_bandit_camp_spawn_chance(field, target, base_value, field_schema, overall_total_modifiers):
    """Chance a new bandit camp spawns in this market's trade network each
    session (rolled by tick_helpers.bandit_camp_spawn_tick). Base 5%, moved
    by market type (Illicit raises it; Luxury/Maritime/Militant lower it
    per owner luxury/naval/land unit) and by member protection stances
    (market_links.json's market_safety_stance laws), plus any nation_market-
    scoped government-type law modifier the market head's nation grants
    (e.g. Imperial Council — see get_bandit_camp_spawn_chance_unit_contributions)
    — but never below BANDIT_CAMP_SPAWN_CHANCE_FLOOR (5%), regardless of how
    much reduction stacks up. Every market carries at least a baseline risk."""
    value = base_value + overall_total_modifiers.get(field, 0)

    unit_bonus, _ = get_bandit_camp_spawn_chance_unit_contributions(target, overall_total_modifiers)
    value += unit_bonus

    return max(BANDIT_CAMP_SPAWN_CHANCE_FLOOR, min(1.0, value))


def compute_import_slots(field, target, base_value, field_schema, overall_total_modifiers):
    administration = target.get("administration", 0)
    cache = target.get("_calc_cache", {})

    value = base_value

    value += overall_total_modifiers.get(field, 0)
    value += overall_total_modifiers.get("trade_slots", 0)
    value += overall_total_modifiers.get("trade_slots_per_admin", 0) * administration
    value += cache.get("highest_ruler_charisma", 0)

    value *= 1 + overall_total_modifiers.get("trade_slots_mult", 0)

    value = math.ceil(value)

    return int(value)

def compute_export_slots(field, target, base_value, field_schema, overall_total_modifiers):
    administration = target.get("administration", 0)
    cache = target.get("_calc_cache", {})

    value = base_value

    value += overall_total_modifiers.get(field, 0)
    value += overall_total_modifiers.get("trade_slots", 0)
    value += overall_total_modifiers.get("trade_slots_per_admin", 0) * administration
    value += cache.get("highest_ruler_charisma", 0)

    value *= (1 + overall_total_modifiers.get("trade_slots_mult", 0))
    value = math.ceil(value)

    return int(value)

def compute_remaining_import_slots(field, target, base_value, field_schema, overall_total_modifiers):
    import_slots = target.get("import_slots", 0)
    nation_name = target.get("name", "")
    if nation_name:
        from helpers.trade_route_helpers import count_route_slots
        _, import_used = count_route_slots(nation_name)
        import_slots = max(0, import_slots - import_used)
    return int(import_slots)

def compute_remaining_export_slots(field, target, base_value, field_schema, overall_total_modifiers):
    export_slots = target.get("export_slots", 0)
    nation_name = target.get("name", "")
    if nation_name:
        from helpers.trade_route_helpers import count_route_slots
        export_used, _ = count_route_slots(nation_name)
        export_slots = max(0, export_slots - export_used)
    return int(export_slots)

def compute_slave_count(field, target, base_value, field_schema, overall_total_modifiers):
    cache = target.get("_calc_cache", {})
    if "slave_count" in cache:
        return int(cache["slave_count"])
    target_id = str(target.get("_id", ""))
    if not target_id:
        return 0
    return int(category_data["pops"]["database"].count_documents({"nation": target_id, "slave": True}))

def compute_slave_capacity(field, target, base_value, field_schema, overall_total_modifiers):
    return int(base_value + overall_total_modifiers.get(field, 0))

def compute_remaining_slave_capacity(field, target, base_value, field_schema, overall_total_modifiers):
    return int(target.get("slave_capacity", 0) - target.get("slave_count", 0))

def compute_land_attack(field, target, base_value, field_schema, overall_total_modifiers):
    stability = target.get("stability", "Uknown")
    high_stability = False
    low_stability = False

    if stability == "United" or stability == "Stable":
        high_stability = True
    elif stability == "Fragile" or stability == "Unsettled":
        low_stability = True

    value = base_value + overall_total_modifiers.get(field, 0) + overall_total_modifiers.get("land_strength", 0) + overall_total_modifiers.get("attack", 0) + overall_total_modifiers.get("strength", 0)

    if high_stability:
        value += overall_total_modifiers.get("high_stability_strength", 0)
    if low_stability:
        value += overall_total_modifiers.get("low_stability_strength", 0)
    
    return int(value)

def compute_land_defense(field, target, base_value, field_schema, overall_total_modifiers):
    stability = target.get("stability", "Uknown")
    high_stability = False
    low_stability = False

    if stability == "United" or stability == "Stable":
        high_stability = True
    elif stability == "Fragile" or stability == "Unsettled":
        low_stability = True

    value = base_value + overall_total_modifiers.get(field, 0) + overall_total_modifiers.get("land_strength", 0) + overall_total_modifiers.get("defense", 0) + overall_total_modifiers.get("strength", 0)

    if high_stability:
        value += overall_total_modifiers.get("high_stability_strength", 0)
    if low_stability:
        value += overall_total_modifiers.get("low_stability_strength", 0)
    
    return int(value)

def compute_naval_attack(field, target, base_value, field_schema, overall_total_modifiers):
    stability = target.get("stability", "Uknown")
    high_stability = False
    low_stability = False

    if stability == "United" or stability == "Stable":
        high_stability = True
    elif stability == "Fragile" or stability == "Unsettled":
        low_stability = True

    value = base_value + overall_total_modifiers.get(field, 0) + overall_total_modifiers.get("naval_strength", 0) + overall_total_modifiers.get("attack", 0) + overall_total_modifiers.get("strength", 0)

    if high_stability:
        value += overall_total_modifiers.get("high_stability_strength", 0)
    if low_stability:
        value += overall_total_modifiers.get("low_stability_strength", 0)
    
    return int(value)

def compute_naval_defense(field, target, base_value, field_schema, overall_total_modifiers):
    stability = target.get("stability", "Uknown")
    high_stability = False
    low_stability = False

    if stability == "United" or stability == "Stable":
        high_stability = True
    elif stability == "Fragile" or stability == "Unsettled":
        low_stability = True

    value = base_value + overall_total_modifiers.get(field, 0) + overall_total_modifiers.get("naval_strength", 0) + overall_total_modifiers.get("defense", 0) + overall_total_modifiers.get("strength", 0)

    if high_stability:
        value += overall_total_modifiers.get("high_stability_strength", 0)
    if low_stability:
        value += overall_total_modifiers.get("low_stability_strength", 0)
    
    return int(value)


def compute_mercenary_land_attack(field, target, base_value, field_schema, overall_total_modifiers):
    value = base_value + overall_total_modifiers.get(field, 0) + overall_total_modifiers.get("mercenary_land_strength", 0) + overall_total_modifiers.get("mercenary_attack", 0) + overall_total_modifiers.get("mercenary_strength", 0)
    
    return int(value)

def compute_mercenary_land_defense(field, target, base_value, field_schema, overall_total_modifiers):
    value = base_value + overall_total_modifiers.get(field, 0) + overall_total_modifiers.get("mercenary_land_strength", 0) + overall_total_modifiers.get("mercenary_defense", 0) + overall_total_modifiers.get("mercenary_strength", 0)
    
    return int(value)
def compute_mercenary_naval_attack(field, target, base_value, field_schema, overall_total_modifiers):
    value = base_value + overall_total_modifiers.get(field, 0) + overall_total_modifiers.get("mercenary_naval_strength", 0) + overall_total_modifiers.get("mercenary_attack", 0) + overall_total_modifiers.get("mercenary_strength", 0)
    
    return int(value)

def compute_mercenary_naval_defense(field, target, base_value, field_schema, overall_total_modifiers):
    value = base_value + overall_total_modifiers.get(field, 0) + overall_total_modifiers.get("mercenary_naval_strength", 0) + overall_total_modifiers.get("mercenary_defense", 0) + overall_total_modifiers.get("mercenary_strength", 0)
    
    return int(value)

##############################################################

def compute_age_status(field, target, base_value, field_schema, overall_total_modifiers):
    age = target.get("age", 1)
    
    value = "Adult"
    if age < 1:
        value = "Child"
    elif age >= target.get("elderly_age", 3):
        if overall_total_modifiers.get("ignore_elderly", 0) > 0:
            value = "Adult"
        else:
            value = "Elderly"

    return value

# No character attribute cap can go above this, whatever raises it
MAX_STAT_CAP = 10

def compute_stat_cap(field, target, base_value, field_schema, overall_total_modifiers):
    stat_name = field[:-4]  # Remove "_cap" suffix
    value = base_value + overall_total_modifiers.get(field, 0) + overall_total_modifiers.get("stat_cap", 0)
    if stat_name in target.get("strengths", []):
        value += 2 + overall_total_modifiers.get("stat_cap_bonus_for_strength", 0)
    elif stat_name in target.get("weaknesses", []):
        value -= 2 - overall_total_modifiers.get("stat_cap_bonus_for_weakness", 0)
    return min(int(value), MAX_STAT_CAP)

def compute_stat(field, target, base_value, field_schema, overall_total_modifiers):
    value = base_value + overall_total_modifiers.get(field, 0) + overall_total_modifiers.get("stats", 0)
    ignore_elderly = overall_total_modifiers.get("ignore_elderly", 0) > 0
    ignore_elderly_strengths = overall_total_modifiers.get("ignore_elderly_strengths", 0) > 0
    cap = target.get(field + "_cap", 4)
    strengths = target.get("strengths", [])
    weaknesses = target.get("weaknesses", [])

    if field in strengths:
        value += overall_total_modifiers.get("stat_bonus_for_strength", 0)
    elif field in weaknesses:
        value += overall_total_modifiers.get("stat_bonus_for_weakness", 0)

    age_status = target.get("age_status", "Adult")
    if age_status == "Child":
        value -= 1
    elif age_status == "Elderly":
        if not ignore_elderly and not (ignore_elderly_strengths and field in strengths):
            value -= 1
        value += overall_total_modifiers.get(field + "_bonus_while_elderly", 0)

    value = min(value, cap)

    return int(value)

def compute_death_chance(field, target, base_value, field_schema, overall_total_modifiers):
    age = target.get("age", 1)
    elderly_age = target.get("elderly_age", 3)

    # An immortal character never accrues the AGE-based component of death
    # chance -- found live (2026-10-25) on "Meepsi 'the Skinned God'", age 9
    # vs. elderly_age 3: (9-3)*0.2 = 1.2, a guaranteed death roll every tick,
    # despite carrying an immortal modifier. Before this fix, is_mortal only
    # ever gated health_state_death_chance below, so immortality did nothing
    # to stop death from old age specifically -- by far the dominant term
    # for any character who lives past a handful of sessions past elderly.
    # Scoped narrowly to the age terms: cunning-based, flat `field`
    # modifier-driven, and minimum_death_chance contributions are untouched,
    # since those represent other, non-aging death sources (curses, combat,
    # etc.) immortality isn't meant to block.
    is_mortal = not overall_total_modifiers.get("immortal", 0)

    if is_mortal:
        value = round(max((age - elderly_age) * (0.2 + overall_total_modifiers.get("death_chance_per_elderly_age", 0)), 0), 2)
        if overall_total_modifiers.get("elderly_death_start_early", 0) > 0 and age >= elderly_age:
            value += 0.2 + overall_total_modifiers.get("death_chance_per_elderly_age", 0)
    else:
        value = 0.0

    cunning = compute_stat("cunning", target, 0, {}, overall_total_modifiers)
    value += cunning * overall_total_modifiers.get("death_chance_per_cunning", 0)

    value += overall_total_modifiers.get(field, 0)

    if not (overall_total_modifiers.get("mortal_ignore_health_state_death_chance", 0) and is_mortal):
        value += overall_total_modifiers.get("health_state_death_chance", 0)

    value *= 1 + overall_total_modifiers.get("death_chance_multiplier", 0)

    minimum_death_chance = overall_total_modifiers.get("minimum_death_chance", 0)

    minimum_death_chance += overall_total_modifiers.get("minimum_death_chance_per_cunning", 0) * cunning

    value = max(value, minimum_death_chance)

    return value

def compute_heal_chance(field, target, base_value, field_schema, overall_total_modifiers):
    prowess = target.get("prowess", 0)

    minimum_heal_chance = 0
    minimum_heal_chance += overall_total_modifiers.get("minimum_heal_chance_per_prowess", 0) * prowess + overall_total_modifiers.get("minimum_heal_chance", 0)

    value = round(max(base_value + overall_total_modifiers.get(field, 0) + max(prowess * field_schema.get("heal_chance_per_prowess", 0), 0.1), minimum_heal_chance), 2)

    return value

def compute_stat_gain_chance(field, target, base_value, field_schema, overall_total_modifiers):
    BASE_STAT_GAIN_CHANCE_PER_CUNNING = 0.1
    value = base_value + overall_total_modifiers.get(field, 0)

    cunning = compute_stat("cunning", target, 0, {}, overall_total_modifiers)
    value += cunning * (BASE_STAT_GAIN_CHANCE_PER_CUNNING + overall_total_modifiers.get("stat_gain_chance_per_cunning", 0))

    if compute_field_default("elderly_age", target, 3, {}, overall_total_modifiers) > 500:
        value += overall_total_modifiers.get("immortal_stat_gain_chance", 0)

    value = round(max(min(value, 1), 0), 2)

    return value

def compute_magic_point_income(field, target, base_value, field_schema, overall_total_modifiers):
    magic = target.get("magic", 0)

    value = max(base_value + magic + overall_total_modifiers.get(field, 0), 0)

    return int(value)

def compute_magic_point_capacity(field, target, base_value, field_schema, overall_total_modifiers):
    magic = target.get("magic", 0)

    value = max(base_value + overall_total_modifiers.get(field, 0) + (magic * field_schema.get("magic_point_capacity_per_magic", 0)), 0)

    return int(value)

def compute_used_artifact_slots(field, target, base_value, field_schema, overall_total_modifiers):
    artifacts = category_data["artifacts"]["database"].find({"owner": str(target.get("_id", ""))})
    value = 0
    for artifact in artifacts:
        value += artifact.get("artifact_slot_usage", 1)
    
    return int(value)

def compute_artifact_loss_chance(field, target, base_value, field_schema, overall_total_modifiers):
    value = base_value + overall_total_modifiers.get(field, 0)

    artifact_slots = target.get("artifact_slots", 12)
    used_artifact_slots = target.get("used_artifact_slots", compute_used_artifact_slots("used_artifact_slots", target, None, None, overall_total_modifiers))
    artifact_loss_chance_per_slot = target.get("artifact_loss_chance_per_slot", 0.02)

    value += max(0, (used_artifact_slots - artifact_slots) * artifact_loss_chance_per_slot)

    value = round(min(max(value, 0), 1), 2)
    
    return value

def compute_budget(field, target, base_value, field_schema, overall_total_modifiers):
    value = base_value + overall_total_modifiers.get(field, 0) + overall_total_modifiers.get("budget", 0)

    return int(value)

def compute_budget_spent(field, target, base_value, field_schema, overall_total_modifiers):
    value = overall_total_modifiers.get(field, 0)

    if field == "land_budget_spent":
        units = target.get("land_units", {})
    elif field == "naval_budget_spent":
        units = target.get("naval_units", {})
    else:
        return value

    if not units:
        return int(value)

    # Build recruitment cost lookup from DB units (era-prefixed names for multi-era units)
    units_list = list(category_data["units"]["database"].find(
        {"unit_class": {"$ne": "Ruler Unit"}}, {"name": 1, "era": 1, "has_recruitment_cost": 1, "recruitment_cost": 1}
    ))
    name_eras = {}
    for u in units_list:
        n = u.get("name", "")
        if n:
            name_eras.setdefault(n, set()).add(u.get("era", ""))
    multi_era_names = {n for n, eras in name_eras.items() if len(eras) > 1}

    recruitment_costs = {}
    for u in units_list:
        n = u.get("name", "")
        if not n:
            continue
        era = u.get("era", "")
        key = f"{era} {n}" if n in multi_era_names and era else n
        if u.get("has_recruitment_cost") and u.get("recruitment_cost") is not None:
            recruitment_costs[key] = u["recruitment_cost"]

    for unit_key in units:
        value += recruitment_costs.get(unit_key, 0)

    return int(value)

def compute_hiring_cost(field, target, base_value, field_schema, overall_total_modifiers):
    value = overall_total_modifiers.get(field, 0)
    
    value += target.get("upkeep", 0)
    
    value += target.get("land_budget_spent", 0) + target.get("naval_budget_spent", 0)

    value *= 1 + overall_total_modifiers.get("hiring_cost_mult", 0)

    value = value / 5

    value = int(round(value, 0))

    value *= 5

    return int(value)

def compute_progress_per_session(field, target, base_value, field_schema, overall_total_modifiers):
    """Calculate progress per session for each progress quest"""
    from app_core import json_data
    
    progress_quests = target.get("progress_quests", [])
    
    # Update each quest with its calculated progress per session
    for quest in progress_quests:
        slot = quest.get("slot", "no_slot")
        bonus_progress = quest.get("bonus_progress_per_tick", 0)
        
        # Get progress from slot type using json_data
        slot_progress = json_data.get("slot_types", {}).get(slot, {}).get("progress_per_tick", 0)
        
        if slot != "no_slot":
            # Calculate total progress per session
            total_progress = slot_progress + bonus_progress
        else:
            total_progress = 0
        
        # Store the calculated value in the quest
        quest["total_progress_per_tick"] = min(max(int(total_progress), 0), 5)

    return progress_quests

def compute_shared_quest_progress(field, target, base_value, field_schema, overall_total_modifiers):
    """Calculate progress per session for each shared (disease cure) quest.

    Mirrors compute_progress_per_session: slot progress + bonus, clamped 0-5,
    stored as total_progress_per_tick on each entry for the cure tick to read.
    """
    from app_core import json_data

    shared_quests = target.get("shared_quests", [])

    for quest in shared_quests:
        if not isinstance(quest, dict):
            continue
        slot = quest.get("slot", "no_slot")
        bonus_progress = quest.get("bonus_progress_per_tick", 0)

        slot_progress = json_data.get("slot_types", {}).get(slot, {}).get("progress_per_tick", 0)

        if slot != "no_slot":
            total_progress = slot_progress + bonus_progress
        else:
            total_progress = 0

        quest["total_progress_per_tick"] = min(max(int(total_progress), 0), 5)

    return shared_quests

def compute_era_resource_stockpile_kept(field, target, base_value, field_schema, overall_total_modifiers):
    result = {}
    suffix = "_stockpile_kept_modifier"
    for key, val in overall_total_modifiers.items():
        if not val or not key.endswith(suffix):
            continue
        if key == "era_resource_stockpile_kept_modifier":
            result["resource"] = result.get("resource", 0) + val
        elif key.startswith("era_"):
            resource_name = key[len("era_"):-len(suffix)]
            if resource_name:
                result[resource_name] = result.get(resource_name, 0) + val
    return result

##############################################################

CUSTOM_COMPUTE_FUNCTIONS = {
    "income": compute_merchant_income,
    "prestige_gain": compute_prestige_gain,
    "administration": compute_administration,
    "effective_territory": compute_field_effective_territory,
    "current_territory": compute_field_current_territory,
    "route_capacity": compute_field_route_capacity,
    "karma": compute_field_karma,
    "disobey_chance": compute_disobey_chance,
    "diplomatic_check_modifier": compute_diplomatic_check_modifier,
    "rebellion_chance": compute_rebellion_chance,
    "concessions_chance": compute_concessions_chance,
    "concessions_qty": compute_concessions_qty,
    "compliance_gain_chance": compute_compliance_gain_chance,
    "compliance_loss_chance": compute_compliance_loss_chance,
    "working_pop_count": compute_working_pop_count,
    "pop_count": compute_pop_count,
    "effective_pop_capacity": compute_effective_pop_capacity,
    "unique_minority_count": compute_minority_count,
    "stability_gain_chance": compute_stability_gain_chance,
    "stability_loss_chance": compute_stability_loss_chance,
    "passive_expansion_chance": compute_passive_expansion_chance,
    "district_slots": compute_district_slots,
    "land_unit_count": compute_unit_count,
    "naval_unit_count": compute_unit_count,
    "support_unit_count": compute_unit_count,
    "land_unit_capacity": compute_unit_capacity,
    "naval_unit_capacity": compute_unit_capacity,
    "support_unit_capacity": compute_support_unit_capacity,
    "money_income": compute_money_income,
    "money_capacity": compute_money_capacity,
    "resource_production": compute_resource_production,
    "resource_consumption": compute_resource_consumption,
    "resource_excess": compute_resource_excess,
    "mrp_bonuses": compute_mrp_bonuses,
    "nation_resource_capacity": compute_nation_resource_storage_capacity,
    "market_resource_capacity": compute_market_resource_storage_capacity,
    "resource_capacity": compute_merchant_resource_storage_capacity,
    "export_slots": compute_export_slots,
    "import_slots": compute_import_slots,
    "remaining_export_slots": compute_remaining_export_slots,
    "remaining_import_slots": compute_remaining_import_slots,
    "slave_count": compute_slave_count,
    "slave_capacity": compute_slave_capacity,
    "remaining_slave_capacity": compute_remaining_slave_capacity,
    "land_attack": compute_land_attack,
    "land_defense": compute_land_defense,
    "naval_attack": compute_naval_attack,
    "naval_defense": compute_naval_defense,
    "mercenary_land_attack": compute_mercenary_land_attack,
    "mercenary_land_defense": compute_mercenary_land_defense,
    "mercenary_naval_attack": compute_mercenary_naval_attack,
    "mercenary_naval_defense": compute_mercenary_naval_defense,
    "age_status": compute_age_status,
    "rulership_cap": compute_stat_cap,
    "cunning_cap": compute_stat_cap,
    "charisma_cap": compute_stat_cap,
    "prowess_cap": compute_stat_cap,
    "magic_cap": compute_stat_cap,
    "strategy_cap": compute_stat_cap,
    "rulership": compute_stat,
    "cunning": compute_stat,
    "charisma": compute_stat,
    "prowess": compute_stat,
    "magic": compute_stat,
    "strategy": compute_stat,
    "death_chance": compute_death_chance,
    "heal_chance": compute_heal_chance,
    "stat_gain_chance": compute_stat_gain_chance,
    "magic_point_income": compute_magic_point_income,
    "magic_point_capacity": compute_magic_point_capacity,
    "used_artifact_slots": compute_used_artifact_slots,
    "artifact_loss_chance": compute_artifact_loss_chance,
    "land_budget": compute_budget,
    "naval_budget": compute_budget,
    "land_budget_spent": compute_budget_spent,
    "naval_budget_spent": compute_budget_spent,
    "hiring_cost": compute_hiring_cost,
    "progress_quests": compute_progress_per_session,
    "shared_quests": compute_shared_quest_progress,
    "progress_per_session": compute_progress_per_session,
    "era_resource_stockpile_kept": compute_era_resource_stockpile_kept,
    "diplomatic_range": lambda field, target, base_value, field_schema, otm:
        int(2 * target.get("administration", 0) + 2 * target.get("trade_speed", 0) + otm.get(field, 0)),
    "trade_risk": compute_trade_risk,
    "bandit_camp_spawn_chance": compute_bandit_camp_spawn_chance,
}
