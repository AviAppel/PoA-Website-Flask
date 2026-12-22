"""Random candidates for a nation's election. Read-only: a roll is only
returned, never saved — no character is created."""
import random

from bson import ObjectId

from app_core import category_data, json_data
from helpers.tick_helpers import _pick_succession_titles, roll_ruler_type_and_attributes

_POP_FIELDS = {"race": "races", "culture": "cultures", "religion": "religions"}


def _random_pops(nation_id, count):
    """`count` random pops of a nation as {"race", "culture", "religion"}
    names (None where the pop has none). They're different pops unless the
    nation has fewer than `count`; [] if it has no pops at all."""
    pops = list(category_data["pops"]["database"].find(
        {"nation": str(nation_id)}, {field: 1 for field in _POP_FIELDS}
    ))
    if not pops:
        return []
    picked = random.sample(pops, count) if len(pops) >= count else random.choices(pops, k=count)

    names = {}
    for field, data_type in _POP_FIELDS.items():
        ids = {str(pop[field]) for pop in picked if pop.get(field)}
        docs = category_data[data_type]["database"].find(
            {"_id": {"$in": [ObjectId(i) for i in ids if ObjectId.is_valid(i)]}}, {"name": 1}
        )
        names[field] = {str(doc["_id"]): doc.get("name") for doc in docs}
    return [{field: names[field].get(str(pop.get(field))) for field in _POP_FIELDS} for pop in picked]


def roll_election_candidates(nation_id, count=2):
    """`count` random candidates, by the same rules as an elected AI ruler
    (generate_ai_character): a ruler type with its attributes, a tier 2 and a
    tier 1 positive title, and the demographics of one of the nation's pops.
    [] if the nation has no pops."""
    title_data = json_data.get("positive_titles", {})
    candidates = []
    for pop in _random_pops(nation_id, count):
        ruler_type, strengths, weaknesses = roll_ruler_type_and_attributes()
        titles = _pick_succession_titles("Elected", None)
        candidates.append({
            "ruler_type": ruler_type,
            "strengths": [s.title() for s in strengths],
            "weaknesses": [w.title() for w in weaknesses],
            "titles": [{"name": title_data[t]["display_name"], "tier": title_data[t]["tier"]} for t in titles],
            **pop,
        })
    return candidates
