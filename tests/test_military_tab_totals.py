"""
Each unit table on the Military tab (_military_macros.html's unit_table, used
by nation and mercenary pages) ends with a Total row: number of units,
strength, cost and upkeep, summed over every recruited unit.
"""
import re

import pytest


def _unit(name, hp=None, cost=None, **upkeep):
    stats = {"hp": hp} if hp else {}
    return {"display_name": name, "base_stats": stats, "effective_stats": stats, "stat_breakdown": {},
            "recruitment_cost": {"money": cost} if cost is not None else {}, "upkeep": upkeep}


UNITS = {
    "spears": _unit("Spears", hp=4, cost=150, food=1),             # strength 3
    "knights": _unit("Knights", hp=6, cost=400, food=1, mounts=2),  # strength 5
    "guard": _unit("Guard", hp=2),                                  # no cost or upkeep
    "mages": _unit("Mages", hp=9, cost=900, magic=3),               # none recruited
}


@pytest.fixture
def totals(flask_app):
    import routes.nation_routes  # noqa: F401 -- registers calculate_unit_strength
    template = flask_app.jinja_env.from_string(
        '{% from "_military_macros.html" import unit_table %}{{ unit_table(units, counts) }}')

    def render(units, counts):
        html = template.render(units=units, counts=counts)
        columns = len(re.findall(r"<th>", html))
        row = re.search(r'<tr class="unit-total-row">(.*?)</tr>', html, re.S).group(1)
        spans = [int(n or 1) for n in re.findall(r'<td[^>]*?(?:colspan="(\d+)")?>', row)]
        assert sum(spans) == columns  # lines up with the columns above
        return [" ".join(re.sub(r"<[^>]+>", " ", c).split()) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
    return render


def test_totals_multiply_by_unit_count(totals):
    assert totals(UNITS, {"spears": 3, "knights": 2, "guard": 1}) == [
        "Total", "6", "", str(3 * 3 + 5 * 2 + 1), "$1250", "food: 5 mounts: 4"]


def test_nothing_recruited(totals):
    assert totals(UNITS, {}) == ["Total", "0", "", "0", "$0", ""]
    assert totals({}, {}) == ["Total", "0", "", "0", "$0", ""]


def test_fractions_have_no_rounding_noise(totals):
    units = {"spears": _unit("Spears", cost=112.5, prestige=0.1)}
    assert totals(units, {"spears": 3})[4:] == ["$337.5", "prestige: 0.3"]
    assert totals(units, {"spears": 10})[4:] == ["$1125", "prestige: 1"]
