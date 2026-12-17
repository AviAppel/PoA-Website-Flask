"""Luxury markets list each luxury with a quantity, at 600 each.

Each tick a Luxury market rolls 1 random luxury per market tier (duplicates
allowed); the rolled luxuries are stored as quantities, so they total the
market tier. Moderators edit the quantities on the market's edit page.
"""
import importlib
import json
import os
import random

from werkzeug.datastructures import MultiDict

from app_core import json_data
from forms import DynamicSchemaForm
from helpers.tick_helpers import market_income_tick

data_item_routes_module = importlib.import_module("routes.data_item_routes")

_SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "..", "json-data", "schemas", "markets.json")
with open(_SCHEMA_PATH, encoding="utf-8") as _f:
    MARKET_SCHEMA = json.load(_f)["$jsonSchema"]

LUXURY_KEYS = [r["key"] for r in json_data["luxury_resources"]]


def _tick(market_type, tier):
    old = {"name": "Silk Market", "market_type": market_type, "tier": tier}
    new = dict(old)
    log = market_income_tick(old, new, MARKET_SCHEMA)
    return new, log


class TestLuxuryRoll:
    def test_quantities_total_the_market_tier(self):
        random.seed(3)
        for tier, count in (("I", 1), ("III", 3), ("V", 5)):
            new, log = _tick("Luxury", tier)
            quantities = new["market_luxury_quantities"]
            assert sum(quantities.values()) == count
            assert set(quantities) <= set(LUXURY_KEYS)
            assert new["market_luxury_resources"] == list(quantities)
            assert "luxuries for sale" in log

    def test_duplicates_are_merged_into_one_quantity(self, monkeypatch):
        monkeypatch.setattr(random, "choice", lambda options: options[0])
        new, log = _tick("Luxury", "III")
        first = LUXURY_KEYS[0]
        assert new["market_luxury_quantities"] == {first: 3}
        assert new["market_luxury_resources"] == [first]
        assert f"3 {first}" in log

    def test_other_market_types_offer_no_luxuries(self):
        new, _ = _tick("Commodity", "III")
        assert new["market_luxury_quantities"] == {}
        assert new["market_luxury_resources"] == []


def _luxury_section_template():
    """The market page's luxury section, rendered on its own: the full page
    needs a live database for its other sections."""
    path = os.path.join(os.path.dirname(__file__), "..", "templates", "marketItem.html")
    with open(path, encoding="utf-8") as f:
        page = f.read()
    start = page.index("<!-- Luxury Resources Section")
    end = page.index("<!-- Resource Desires Section")
    return page[start:end]


def _render_market(monkeypatch, flask_app, **fields):
    item = {"name": "Silk Market", "market_type": "Luxury", **fields}
    with flask_app.test_request_context("/markets/item/Silk Market"):
        html = flask_app.jinja_env.from_string(_luxury_section_template()).render(
            item=item, json_data=json_data,
            luxury_market_price=data_item_routes_module.LUXURY_MARKET_PRICE,
        )
    start = html.find("Luxury Resources")
    return " ".join(html[start:html.find("</table>", start)].split())


class TestMarketPage:
    def test_lists_quantity_and_600_price(self, monkeypatch, flask_app):
        section = _render_market(
            monkeypatch, flask_app,
            market_luxury_resources=["spices", "dyes"],
            market_luxury_quantities={"spices": 2, "dyes": 1},
        )
        assert "<th>Quantity</th>" in section
        assert "<td>Spices</td> <td>2</td> <td>600</td>" in section
        assert "<td>Dyes</td> <td>1</td> <td>600</td>" in section
        assert "400" not in section

    def test_sold_out_or_unrolled_luxuries_still_show_with_zero_quantity(self, monkeypatch, flask_app):
        """Every luxury always appears, even ones this market never rolled
        this session or that sold out — showing what it WOULD cost if
        available, not just what's currently in stock."""
        section = _render_market(
            monkeypatch, flask_app,
            market_luxury_resources=["spices", "dyes"],
            market_luxury_quantities={"spices": 0, "dyes": 1},
        )
        assert "Spices (not available this session)" in section
        assert "<td>Dyes</td> <td>1</td> <td>600</td>" in section
        # A luxury never rolled at all this session (not in the quantities
        # dict) still gets a row at 0, same as one rolled down to 0.
        assert "Furs (not available this session)" in section
        assert "<td>600</td>" in section

    def test_markets_rolled_before_quantities_count_the_list(self, monkeypatch, flask_app):
        section = _render_market(monkeypatch, flask_app, market_luxury_resources=["furs", "furs", "gold"])
        assert "<td>Furs</td> <td>2</td> <td>600</td>" in section
        assert "<td>Gold</td> <td>1</td> <td>600</td>" in section

    def test_no_luxuries_still_lists_every_resource_at_zero(self, monkeypatch, flask_app):
        section = _render_market(monkeypatch, flask_app)
        assert section
        for luxury in json_data["luxury_resources"]:
            assert f"{luxury['name']} (not available this session)" in section


class TestEditForm:
    def test_quantities_load_and_save_as_whole_numbers(self, flask_app):
        with flask_app.test_request_context("/markets/edit/Silk Market"):
            form = DynamicSchemaForm.create_form(
                MARKET_SCHEMA, {"name": "Silk Market", "market_luxury_quantities": {"spices": 2}}
            )
            field = form.market_luxury_quantities
            assert field.form.spices.data == 2
            assert field.form.dyes.data == 0
            assert {f.label.text for f in field.form} == {r["name"] for r in json_data["luxury_resources"]}

            submitted = DynamicSchemaForm.create_form(
                MARKET_SCHEMA, None,
                MultiDict({"name": "Silk Market", "market_luxury_quantities-spices": "1",
                           "market_luxury_quantities-dyes": "4"}),
            )
            saved = submitted.data["market_luxury_quantities"]
            assert saved["spices"] == 1 and saved["dyes"] == 4 and saved["furs"] == 0
            assert set(saved) == set(LUXURY_KEYS)

    def test_negative_quantity_is_rejected(self, flask_app):
        with flask_app.test_request_context("/markets/edit/Silk Market"):
            form = DynamicSchemaForm.create_form(
                MARKET_SCHEMA, None,
                MultiDict({"name": "Silk Market", "market_luxury_quantities-spices": "-1"}),
            )
            assert not form.market_luxury_quantities.validate(form)
