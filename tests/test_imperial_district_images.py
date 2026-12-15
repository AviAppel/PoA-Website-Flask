"""
Tests for imperial district map icons (routes/hex_map_routes.py).

Imperial districts (json-data/nation_imperial_districts.json, e.g. Arsenal)
aren't district_defs, so they can't get an icon on a District Definitions
page; the map used to always draw them as the plain ⬡ glyph. They now have
their own upload page, stored like city type images, and the map looks
them up by the tile district's type key (static/js/hex-map.js
_districtImageFor).
"""
import importlib
import io
from unittest.mock import MagicMock, patch

import pytest
from flask import g

hex_routes = importlib.import_module("routes.hex_map_routes")


@pytest.fixture(autouse=True)
def _ensure_routes_registered(flask_app):
    if "hex_map_routes" not in flask_app.blueprints:
        from app_core import mongo, discord
        from routes import register_routes
        register_routes(flask_app, mongo, discord)


@pytest.fixture
def env(test_db):
    fake_mongo = MagicMock()
    fake_mongo.db = test_db
    upload = MagicMock(return_value=(True, "/api/s3-image/imperial_district_images/arsenal.png"))
    with patch.object(hex_routes, "mongo", fake_mongo), \
         patch.object(hex_routes, "upload_bytes_to_s3", upload):
        yield {"db": test_db, "upload": upload}


def _upload(flask_app, district, filename="icon.png", is_admin=True):
    with flask_app.test_request_context(
        "/admin/imperial-district-images/upload", method="POST",
        data={"district": district, "image": (io.BytesIO(b"\x89PNG fake"), filename, "image/png")},
        content_type="multipart/form-data",
    ):
        g.user = {"id": "admin-1", "is_admin": is_admin}
        result = hex_routes.imperial_district_image_upload()
    response, status = result if isinstance(result, tuple) else (result, result.status_code)
    return response, status


def _image_map(flask_app):
    with flask_app.test_request_context("/api/imperial-districts/image-map"):
        return hex_routes.imperial_district_image_map().get_json()


def test_image_map_is_empty_until_something_is_uploaded(flask_app, env):
    assert _image_map(flask_app) == {}


def test_upload_stores_the_icon_under_the_district_key(flask_app, env):
    response, status = _upload(flask_app, "arsenal")
    assert status == 200 and response.get_json()["success"] is True
    s3_key = env["upload"].call_args.args[1]
    assert s3_key == "imperial_district_images/arsenal.png"
    assert _image_map(flask_app) == {"arsenal": "/api/s3-image/imperial_district_images/arsenal.png"}


def test_unknown_district_is_refused(flask_app, env):
    response, status = _upload(flask_app, "../city_type_images/generic")
    assert status == 400
    env["upload"].assert_not_called()
    assert _image_map(flask_app) == {}


def test_only_image_files_are_accepted(flask_app, env):
    response, status = _upload(flask_app, "arsenal", filename="icon.exe")
    assert status == 400
    env["upload"].assert_not_called()


def test_upload_needs_an_admin(flask_app, env):
    response, status = _upload(flask_app, "arsenal", is_admin=False)
    assert status == 302
    env["upload"].assert_not_called()


def test_page_lists_every_imperial_district_with_its_icon(flask_app, env):
    env["db"]["global_modifiers"].insert_one(
        {"name": "imperial_district_images", "images": {"bazaar": "/bazaar.png"}}
    )
    with flask_app.test_request_context("/admin/imperial-district-images"):
        g.user = {"id": "admin-1", "is_admin": True}
        with patch.object(hex_routes, "render_template", return_value="page") as render:
            assert hex_routes.imperial_district_images_page() == "page"
    template, kwargs = render.call_args.args[0], render.call_args.kwargs
    assert template == "imperial_district_images.html"
    by_key = {d["key"]: d for d in kwargs["districts"]}
    from app_core import json_data
    assert set(by_key) == set(json_data["nation_imperial_districts"])
    assert by_key["arsenal"] == {"key": "arsenal", "display_name": "Arsenal", "image": ""}
    assert by_key["bazaar"]["image"] == "/bazaar.png"


def test_page_template_renders(flask_app):
    # The page body, rendered by Jinja directly: layout.html and the site's
    # context processors need a database.
    source = open("templates/imperial_district_images.html", encoding="utf-8").read()
    body_only = source.split("{% block content %}", 1)[1].rsplit("{% endblock %}", 1)[0]
    body = flask_app.jinja_env.from_string(body_only).render(
        districts=[{"key": "arsenal", "display_name": "Arsenal", "image": ""}],
    )
    assert "Arsenal" in body and 'data-district="arsenal"' in body
    assert "/admin/imperial-district-images/upload" in body
