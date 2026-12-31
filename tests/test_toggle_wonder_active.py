"""
Tests for the player-facing "toggle wonder active" action
(routes/nation_routes.py: toggle_wonder_active).

This is the wonder-side equivalent of unequipping an artifact: a free,
fully reversible flip that the wonder's OWNING nation's player (not just an
admin) can do themselves, so unlike toggle_tech_researched it applies
instantly without going through the request_change/approve_change audit
flow.
"""
import importlib
from unittest.mock import patch, MagicMock
from bson import ObjectId

# routes/__init__.py does `from .nation_routes import nation_routes`, which
# rebinds the `nation_routes` attribute on the `routes` package to the
# Blueprint object -- pulling from sys.modules avoids that shadowing (same
# issue documented in tests/test_toggle_tech_researched.py).
nr = importlib.import_module("routes.nation_routes")


def _call(flask_app, test_db, nation_name, wonder_id, user, propagate_mock=None):
    fake_mongo = MagicMock()
    fake_mongo.db = test_db
    with flask_app.test_request_context(
        f"/nations/item/{nation_name}/wonders/{wonder_id}/toggle_active", method="POST"
    ):
        with patch.object(nr, "mongo", fake_mongo), \
             patch.object(nr, "g") as mock_g, \
             patch("helpers.change_helpers._dispatch_propagate_updates", propagate_mock or MagicMock()) as dispatch_mock:
            mock_g.user = user
            response = nr.toggle_wonder_active(nation_name, wonder_id)
            return response, dispatch_mock


class TestTogglePermissions:
    def test_unrelated_player_is_rejected(self, flask_app, test_db):
        nation_id = ObjectId()
        wonder_id = ObjectId()
        test_db["nations"].insert_one({"_id": nation_id, "name": "Testland"})
        test_db["wonders"].insert_one({"_id": wonder_id, "name": "Great Library", "owner_nation": str(nation_id), "active": True})
        test_db["players"].insert_one({"_id": ObjectId(), "id": "p1", "is_admin": False})

        response, dispatch_mock = _call(flask_app, test_db, "Testland", str(wonder_id), {"id": "p1"})

        assert response[1] == 403
        dispatch_mock.assert_not_called()
        wonder = test_db["wonders"].find_one({"_id": wonder_id})
        assert wonder["active"] is True

    def test_full_admin_can_toggle(self, flask_app, test_db):
        nation_id = ObjectId()
        wonder_id = ObjectId()
        test_db["nations"].insert_one({"_id": nation_id, "name": "Testland"})
        test_db["wonders"].insert_one({"_id": wonder_id, "name": "Great Library", "owner_nation": str(nation_id), "active": True})
        test_db["players"].insert_one({"_id": ObjectId(), "id": "admin1", "is_admin": True})

        response, dispatch_mock = _call(flask_app, test_db, "Testland", str(wonder_id), {"id": "admin1"})

        data = response.get_json()
        assert data["ok"] is True
        assert data["active"] is False
        wonder = test_db["wonders"].find_one({"_id": wonder_id})
        assert wonder["active"] is False
        dispatch_mock.assert_called_once()

    def test_ruling_character_owner_can_toggle(self, flask_app, test_db):
        nation_id = ObjectId()
        wonder_id = ObjectId()
        player_id = ObjectId()
        test_db["nations"].insert_one({"_id": nation_id, "name": "Testland"})
        test_db["wonders"].insert_one({"_id": wonder_id, "name": "Great Library", "owner_nation": str(nation_id), "active": True})
        test_db["players"].insert_one({"_id": player_id, "id": "ruler1", "is_admin": False})
        test_db["characters"].insert_one({"player": str(player_id), "ruling_nation_org": str(nation_id)})

        response, dispatch_mock = _call(flask_app, test_db, "Testland", str(wonder_id), {"id": "ruler1"})

        data = response.get_json()
        assert data["ok"] is True
        assert data["active"] is False
        dispatch_mock.assert_called_once()

    def test_player_ruling_a_different_nation_is_rejected(self, flask_app, test_db):
        nation_id = ObjectId()
        other_nation_id = ObjectId()
        wonder_id = ObjectId()
        player_id = ObjectId()
        test_db["nations"].insert_one({"_id": nation_id, "name": "Testland"})
        test_db["wonders"].insert_one({"_id": wonder_id, "name": "Great Library", "owner_nation": str(nation_id), "active": True})
        test_db["players"].insert_one({"_id": player_id, "id": "ruler1", "is_admin": False})
        test_db["characters"].insert_one({"player": str(player_id), "ruling_nation_org": str(other_nation_id)})

        response, dispatch_mock = _call(flask_app, test_db, "Testland", str(wonder_id), {"id": "ruler1"})

        assert response[1] == 403
        dispatch_mock.assert_not_called()


class TestToggleBehavior:
    def test_toggle_flips_true_to_false_and_back(self, flask_app, test_db):
        nation_id = ObjectId()
        wonder_id = ObjectId()
        test_db["nations"].insert_one({"_id": nation_id, "name": "Testland"})
        test_db["wonders"].insert_one({"_id": wonder_id, "name": "Great Library", "owner_nation": str(nation_id), "active": True})
        test_db["players"].insert_one({"_id": ObjectId(), "id": "admin1", "is_admin": True})

        response1, _ = _call(flask_app, test_db, "Testland", str(wonder_id), {"id": "admin1"})
        assert response1.get_json()["active"] is False

        response2, _ = _call(flask_app, test_db, "Testland", str(wonder_id), {"id": "admin1"})
        assert response2.get_json()["active"] is True

    def test_wonder_with_no_active_field_is_treated_as_active_then_toggled_off(self, flask_app, test_db):
        """Pre-existing wonders with no "active" key yet must start from the
        implicit default (active) rather than crashing or starting off."""
        nation_id = ObjectId()
        wonder_id = ObjectId()
        test_db["nations"].insert_one({"_id": nation_id, "name": "Testland"})
        test_db["wonders"].insert_one({"_id": wonder_id, "name": "Great Library", "owner_nation": str(nation_id)})
        test_db["players"].insert_one({"_id": ObjectId(), "id": "admin1", "is_admin": True})

        response, _ = _call(flask_app, test_db, "Testland", str(wonder_id), {"id": "admin1"})

        assert response.get_json()["active"] is False

    def test_wonder_belonging_to_another_nation_is_not_found(self, flask_app, test_db):
        nation_id = ObjectId()
        other_nation_id = ObjectId()
        wonder_id = ObjectId()
        test_db["nations"].insert_one({"_id": nation_id, "name": "Testland"})
        test_db["wonders"].insert_one({"_id": wonder_id, "name": "Great Library", "owner_nation": str(other_nation_id), "active": True})
        test_db["players"].insert_one({"_id": ObjectId(), "id": "admin1", "is_admin": True})

        response, dispatch_mock = _call(flask_app, test_db, "Testland", str(wonder_id), {"id": "admin1"})

        assert response[1] == 404
        dispatch_mock.assert_not_called()

    def test_unknown_nation_is_not_found(self, flask_app, test_db):
        test_db["players"].insert_one({"_id": ObjectId(), "id": "admin1", "is_admin": True})
        response, dispatch_mock = _call(flask_app, test_db, "NoSuchNation", str(ObjectId()), {"id": "admin1"})
        assert response[1] == 404
        dispatch_mock.assert_not_called()

    def test_invalid_wonder_id_is_rejected_cleanly(self, flask_app, test_db):
        nation_id = ObjectId()
        test_db["nations"].insert_one({"_id": nation_id, "name": "Testland"})
        test_db["players"].insert_one({"_id": ObjectId(), "id": "admin1", "is_admin": True})

        response, dispatch_mock = _call(flask_app, test_db, "Testland", "not-an-object-id", {"id": "admin1"})

        assert response[1] == 400
        dispatch_mock.assert_not_called()
