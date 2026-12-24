"""Builds the data behind a mercenary company page's Military tab, in the same
shape nation pages use for theirs (land/support/naval unit details + counts),
so both render through templates/_military_macros.html.

Nations get their unit details from calculate_all_fields; companies store only
a list of unit names (support units listed among the land units) and have no
such pipeline, so it's done here when the page is viewed. Nothing is saved.
"""
from collections import Counter
from copy import deepcopy

from app_core import json_data, mongo
from bson import ObjectId
from calculations.field_calculations import (
    _apply_unit_stat_modifiers,
    _collect_external_labeled,
    calculate_unit_strength,
    collect_external_requirements,
    load_db_units,
    sum_external_modifier_totals,
)
from calculations.source_adapters import ModifierAdapter

# Company renown and district data spell these unit bonuses differently from
# the keys unit stats are matched on.
_COMPANY_UNIT_KEYS = {
    "attack": "unit_attack",
    "defense": "unit_defense",
    "unit_retaliation": "unit_retaliation_damage",
}

_LAW_FIELDS = ("size", "renown", "land_doctrine", "naval_doctrine")


def _company_modifier_sources(mercenary, schema, link_cache=None):
    """[{"label", "modifiers"}] of everything that modifies the company.
    Pass one `link_cache` dict for several companies to share lookups."""
    properties = schema.get("properties", {})
    sources = []

    for field in _LAW_FIELDS:
        selected = mercenary.get(field)
        law = properties.get(field, {}).get("laws", {}).get(selected)
        if law:
            label = properties[field].get("label", field)
            sources.append({"label": f"{label}: {selected}",
                            "modifiers": {k: v for k, v in law.items() if not k.startswith("_")}})

    for key in mercenary.get("districts") or []:
        district = json_data["mercenary_districts"].get(key)
        if district and district.get("modifiers"):
            sources.append({"label": f"District: {district.get('display_name', key)}",
                            "modifiers": dict(district["modifiers"])})

    for contribution in ModifierAdapter.collect(mercenary, "mercenary"):
        sources.append({"label": contribution.label, "modifiers": dict(contribution.modifiers)})

    # Leaders and global modifiers, by name. Their artifacts are nested one
    # level too deep for the labeled version, so whatever the plain totals
    # have beyond it is listed as one entry.
    link_cache = {} if link_cache is None else link_cache
    labeled = _collect_external_labeled(mercenary, schema, "mercenary", _link_cache=link_cache)
    sources.extend(labeled)
    rest = dict(sum_external_modifier_totals(
        collect_external_requirements(mercenary, schema, "mercenary", _link_cache=link_cache)))
    for source in labeled:
        for key, value in source["modifiers"].items():
            rest[key] = rest.get(key, 0) - value
    rest = {k: v for k, v in rest.items() if v}
    if rest:
        sources.append({"label": "Leader Artifacts", "modifiers": rest})

    for source in sources:
        source["modifiers"] = {_COMPANY_UNIT_KEYS.get(k, k): v for k, v in source["modifiers"].items()}
    return sources


def _unit_details(unit_type, sources, only=None):
    """Every unit of a type, or just those named in `only`, with the company's
    bonuses applied."""
    result = {}
    for key, details in load_db_units(unit_type).items():
        if only is not None and key not in only:
            continue
        details = deepcopy(details)
        details["effective_stats"], details["stat_breakdown"] = _apply_unit_stat_modifiers(
            details["base_stats"], details["unit_type"], details["is_support"], details["is_magical"],
            {role: details[role] for role in ("melee", "ranged", "cavalry")},
            details["base_name"], sources,
        )
        result[key] = details
    return result


def mercenary_unit_strength(mercenary, schema, link_cache=None):
    """{"land", "naval"} total strength of a company's units, from the same
    stats as its Military tab. Support units count as land: they are hired as
    land units, from the land budget."""
    hired = {kind: Counter(unit for unit in mercenary.get(f"{kind}_units") or [] if unit)
             for kind in ("land", "naval")}
    if not any(hired.values()):
        return {"land": 0, "naval": 0}

    sources = _company_modifier_sources(mercenary, schema, link_cache)
    totals = {}
    for kind, unit_types in (("land", ("support", "land")), ("naval", ("naval",))):
        details = {}
        for unit_type in unit_types:
            details.update(_unit_details(unit_type, sources, only=hired[kind]))
        totals[kind] = sum(
            count * calculate_unit_strength(
                details[unit]["effective_stats"], details[unit]["melee"], details[unit]["cavalry"],
                details[unit]["ranged"], details[unit]["is_support"])
            for unit, count in hired[kind].items() if unit in details  # else renamed or deleted since
        )
    return totals


def build_mercenary_military(mercenary, schema):
    """{"land"|"support"|"naval": {"details", "counts", "total"}, "leaders"}."""
    sources = _company_modifier_sources(mercenary, schema)
    details = {kind: _unit_details(kind, sources) for kind in ("land", "support", "naval")}
    counts = {kind: Counter() for kind in details}

    for field, kinds in (("land_units", ("land", "support")), ("naval_units", ("naval",))):
        for unit in mercenary.get(field) or []:
            if not unit:
                continue
            kind = next((k for k in kinds if unit in details[k]), None)
            if kind is None:
                # Renamed or deleted since it was hired: still list it.
                kind = kinds[0]
                details[kind][unit] = {"display_name": unit}
            counts[kind][unit] += 1

    company_id = str(mercenary["_id"])
    leaders = list(mongo.db.characters.find(
        {"ruling_nation_org": {"$in": [company_id, ObjectId(company_id)]}},
        {"name": 1, "strategy": 1},
    ))
    return {
        **{kind: {"details": details[kind], "counts": dict(counts[kind]), "total": sum(counts[kind].values())}
           for kind in details},
        "leaders": leaders,
    }
