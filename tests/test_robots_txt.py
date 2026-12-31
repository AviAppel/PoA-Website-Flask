import importlib

importlib.import_module("routes.misc_routes")


class TestRobotsTxt:
    def test_disallows_top_level_and_nested_changes_paths(self, flask_app):
        if "misc_routes" not in flask_app.blueprints:
            from app_core import discord, mongo
            from routes import register_routes
            register_routes(flask_app, mongo, discord)
        response = flask_app.test_client().get("/robots.txt")
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert "Disallow: /changes" in body
        assert "Disallow: /*/changes" in body
        assert "Disallow: /*/item/*/changes" in body
        assert "Disallow: /my_changes" in body
        assert "Disallow: /recalculate" in body
        assert "Disallow: /*/item/*/recalculate" in body
