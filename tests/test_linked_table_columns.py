"""
The generic item page's tables of linked items (e.g. a religion's, race's
or culture's Pops) pick their columns from the listed items' schema and
from every listed item, not just the first: a pop with no nation used to
drop the Nation column from the whole table, and linked fields were also
repeated as raw database ids.
"""
import json

from helpers.data_item_view_helpers import build_item_view


def _schema(name):
    with open(f"json-data/schemas/{name}.json", encoding="utf-8") as f:
        return json.load(f)["$jsonSchema"]


def _pop(name, nation=None):
    links = {"race": {"name": "Human", "link": "/races/item/Human"},
             "culture": {"name": "Avalonian", "link": "/cultures/item/Avalonian"}}
    if nation:
        links = {"nation": {"name": nation, "link": f"/nations/item/{nation}"}, **links}
    return {"name": name, "link": f"/pops/item/{name}", "nation": "64ab" if nation else None,
            "race": "65cd", "culture": "66ef", "linked_objects": links}


def _pops_table(pops):
    view = build_item_view(_schema("religions"), {"name": "Sun Path", "pops": ["x"] * len(pops)},
                           {}, {"pops": pops}, {}, None, None, False, 5,
                           lambda *a, **k: None, {})
    table = next(t for t in view["tables"] if t["title"] == "Pops")
    return table["headers"], [[c["text"] for c in r["cells"]] for r in table["rows"]]


def test_first_pop_without_nation_keeps_nation_column(flask_app):
    headers, rows = _pops_table([_pop("p1"), _pop("p2", "Avalon")])
    assert headers == ["Name", "Nation", "Race", "Culture"]
    assert rows == [["p1", "None", "Human", "Avalonian"], ["p2", "Avalon", "Human", "Avalonian"]]


def test_first_pop_with_nation_same_columns(flask_app):
    headers, rows = _pops_table([_pop("p1", "Avalon"), _pop("p2")])
    assert headers == ["Name", "Nation", "Race", "Culture"]
    assert rows == [["p1", "Avalon", "Human", "Avalonian"], ["p2", "None", "Human", "Avalonian"]]


def test_no_pop_has_a_nation_still_shows_the_column(flask_app):
    headers, rows = _pops_table([_pop("p1"), _pop("p2")])
    assert headers == ["Name", "Nation", "Race", "Culture"]
    assert rows[0] == ["p1", "None", "Human", "Avalonian"]


def test_linked_fields_are_not_repeated_as_raw_ids(flask_app):
    _, rows = _pops_table([_pop("p1", "Avalon")])
    assert not any(v in rows[0] for v in ("64ab", "65cd", "66ef"))
