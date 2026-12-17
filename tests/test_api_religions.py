"""
Tests for GET /api/religions in the external-integration API
(routes/api_routes.py), used by the Discord bot's /religion-finder: every
religion's name and its stance on each of the seven tenets.
"""
import importlib
from unittest.mock import patch, MagicMock

import pytest

api = importlib.import_module("routes.api_routes")

API_KEY = "test-bot-key"
HEADERS = {"X-API-Key": API_KEY}


@pytest.fixture(autouse=True)
def _ensure_routes_registered(flask_app):
    if "api_routes" not in flask_app.blueprints:
        from app_core import mongo, discord
        from routes import register_routes
        register_routes(flask_app, mongo, discord)


@pytest.fixture
def client(flask_app, test_db, monkeypatch):
    from app_core import mongo as real_mongo
    monkeypatch.setattr(real_mongo, "db", test_db)
    monkeypatch.setenv("BOT_API_KEY", API_KEY)
    test_db["religions"].insert_one({
        "name": "Sun Path", "religion_type": "Monotheistic", "description": "x",
        "faith": "Devotion", "integrity": "Humility", "empathy": "Compassion",
        "death": "Reverence", "pleasure": "Temperance", "aspiration": "Patience",
        "funeral": "Mourning",
    })
    # Missing and empty tenets come back as "None", like the site shows them.
    test_db["religions"].insert_one({"name": "ash cult", "faith": "Indifference", "integrity": ""})
    test_db["religions"].insert_one({"description": "no name"})
    fake_mongo = MagicMock()
    fake_mongo.db = test_db
    categories = {"religions": {"database": test_db["religions"]}}
    with patch.object(api, "mongo", fake_mongo), patch.dict(api.category_data, categories):
        yield flask_app.test_client()


def test_needs_api_key(client):
    assert client.get("/api/religions").status_code in (401, 403)


def test_lists_religions_with_tenets(client):
    resp = client.get("/api/religions", headers=HEADERS)
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["tenets"] == ["faith", "integrity", "empathy", "death", "pleasure", "aspiration", "funeral"]
    assert [r["name"] for r in data["religions"]] == ["ash cult", "Sun Path"]
    sun = data["religions"][1]
    assert sun == {"name": "Sun Path", "tenets": {
        "faith": "Devotion", "integrity": "Humility", "empathy": "Compassion",
        "death": "Reverence", "pleasure": "Temperance", "aspiration": "Patience",
        "funeral": "Mourning",
    }}


def test_missing_tenets_are_none(client):
    ash = client.get("/api/religions", headers=HEADERS).get_json()["religions"][0]
    assert ash["tenets"]["faith"] == "Indifference"
    assert ash["tenets"]["integrity"] == "None"
    assert ash["tenets"]["funeral"] == "None"
