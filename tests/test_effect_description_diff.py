"""
A change to an Effect Description shows one text with the removed words in red
and the added words in green, in shades that suit light and dark mode.
"""
import importlib
import re

import pytest

from helpers.text_diff_helpers import text_diff


@pytest.mark.parametrize("before, after, expected", [
    ("Gain 1 food", "Gain 2 food", [("same", "Gain "), ("removed", "1"), ("added", "2"), ("same", " food")]),
    ("Gain food", "Gain food and wood", [("same", "Gain food"), ("added", " and wood")]),
    ("Gain food and wood", "Gain food", [("same", "Gain food"), ("removed", " and wood")]),
    # neighbouring words are one change
    ("All your units gain bonus attack today", "All your units lose some attack today",
     [("same", "All your units "), ("removed", "gain bonus"), ("added", "lose some"), ("same", " attack today")]),
    # a rewrite shows the old text, then the new
    ("The sword burns foes", "A gentle rain of blessings", [
        ("removed", "The sword burns foes"), ("added", "A gentle rain of blessings")]),
    (None, "Shines", [("added", "Shines")]),
    ("Shines", "", [("removed", "Shines")]),
    ("Same", "Same", [("same", "Same")]),
    ("", None, []),
])
def test_text_diff(before, after, expected):
    assert text_diff(before, after) == expected


def test_diff_rebuilds_both_texts():
    before = "+1 Attack.\n\nOnce per session, heal 2 units; costs 10% of money."
    after = "+2 Attack.\nTwice per session, heal 2 naval units; costs 5% of money!"
    parts = text_diff(before, after)
    assert "".join(t for kind, t in parts if kind != "added") == before
    assert "".join(t for kind, t in parts if kind != "removed") == after


def _preview(flask_app, before, after):
    from app_core import category_data
    importlib.import_module("routes.change_routes")  # registers the macro's helper functions
    template = flask_app.jinja_env.from_string(
        '{% from "macros/pagination.html" import render_changes_preview %}'
        '{{ render_changes_preview(before, after, schema, {}, 10) }}')
    return template.render(before=before, after=after, schema=category_data["artifacts"]["schema"])


def test_effect_description_is_highlighted_and_escaped(flask_app):
    html = _preview(flask_app, {"effect_description": "Gain 1 <b>food</b>"},
                    {"effect_description": "Gain 2 <b>food</b>"})
    assert ('<div class="text-diff">Gain <del class="text-diff-removed" title="Removed">1</del>'
            '<ins class="text-diff-added" title="Added">2</ins> &lt;b&gt;food&lt;/b&gt;</div>') in html


def test_other_fields_are_unchanged(flask_app):
    html = _preview(flask_app, {"name": "Sunblade"}, {"name": "Moonblade"})
    assert "Sunblade → Moonblade" in html and "text-diff" not in html


def _luminance(color):
    channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = [c / 12.92 if c <= .03928 else ((c + .055) / 1.055) ** 2.4 for c in channels]
    return .2126 * r + .7152 * g + .0722 * b


@pytest.mark.parametrize("theme", ["dark", "light"])
@pytest.mark.parametrize("kind", ["removed", "added"])
def test_each_theme_has_readable_colors(theme, kind):
    css = open("static/styles.css", encoding="utf-8").read()
    block = re.search(r':root\[data-theme="%s"\] \{(.*?)\n\}' % theme, css, re.S).group(1)
    light, dark = sorted((_luminance(re.search(rf"--diff-{kind}-{part}:\s*(#\w{{6}})", block).group(1))
                          for part in ("bg", "text")), reverse=True)
    assert (light + .05) / (dark + .05) >= 7  # WCAG AAA
