import json
import math
from flask import Blueprint, render_template, redirect, request, flash, url_for, g
from app_core import mongo, category_data
from helpers.auth_helpers import admin_required
from helpers.trade_route_helpers import (
    get_road_path_distance,
    compute_delay,
    count_route_slots,
    _current_session,
)

trade_route_routes = Blueprint("trade_route_routes", __name__)


# ---------------------------------------------------------------------------
# Party helpers — a trade route party is either a nation or a merchant
# company, disambiguated by nation_a_type/nation_b_type (both default to
# "nation" for backward compatibility with routes created before merchants
# could participate).
# ---------------------------------------------------------------------------

def _party_collection(party_type):
    return mongo.db.merchants if party_type == "merchant" else mongo.db.nations


def _party_item_url(party_type, party_name):
    prefix = "merchants" if party_type == "merchant" else "nations"
    return f"/{prefix}/item/{party_name}"


def _resolve_party_doc(party_type, party_name, projection=None):
    return _party_collection(party_type).find_one({"name": party_name}, projection)


def _player_owns_nation(nation_name):
    """True if the current user owns the named nation, either via a ruling
    character (ruling_nation_org) or direct attribution (nation.players) —
    same two ownership paths get_viewer_nations checks elsewhere in the app."""
    if not g.user:
        return False
    user = mongo.db.players.find_one({"id": g.user.get("id")})
    if not user:
        return False
    nation = mongo.db.nations.find_one({"name": nation_name}, {"_id": 1, "players": 1})
    if not nation:
        return False
    player_id = str(user["_id"])
    if player_id in (nation.get("players") or []):
        return True
    return bool(mongo.db.characters.find_one({
        "player": player_id,
        "ruling_nation_org": str(nation["_id"]),
    }))


def _player_owns_merchant(merchant_name):
    """True if the current user controls the named merchant company via a
    character ruling it (character.ruling_nation_org == merchant._id — the
    same polymorphic field nations use, per helpers.visibility_helpers.
    is_item_owner's merchants branch). Delegates to is_item_owner so both
    call sites stay in lockstep with that ownership rule."""
    if not g.user:
        return False
    merchant = mongo.db.merchants.find_one({"name": merchant_name}, {"_id": 1})
    if not merchant:
        return False
    from helpers.visibility_helpers import is_item_owner
    return is_item_owner("merchants", merchant, g.user)


def _can_act_on_party(party_type, party_name):
    if bool(g.user and g.user.get("is_admin")):
        return True
    if party_type == "merchant":
        return _player_owns_merchant(party_name)
    return _player_owns_nation(party_name)


def _is_ai_party(party_type, doc):
    """True if no real player controls this party — same admin-approval
    gate nations already get, generalized to merchants (a merchant with no
    player-controlled ruling character counts as AI). Both branches check
    for a character with ruling_nation_org == this party's _id and a real
    player attached — nations and merchants share that same polymorphic
    rulership field."""
    if not doc:
        return True
    if party_type == "merchant":
        merchant_id = str(doc.get("_id", ""))
        if not merchant_id:
            return True
        char = mongo.db.characters.find_one({
            "ruling_nation_org": merchant_id,
            "player": {"$exists": True, "$nin": [None, ""]},
        }, {"_id": 1})
        return char is None
    if doc.get("players"):
        return False
    nid = str(doc.get("_id", ""))
    if nid:
        char = mongo.db.characters.find_one({
            "ruling_nation_org": nid,
            "player": {"$exists": True, "$nin": [None, ""]},
        }, {"_id": 1})
        if char:
            return False
    return True


# ---------------------------------------------------------------------------
# Propose
# ---------------------------------------------------------------------------

def _result(ok, message, category=None, status=200, **extra):
    """Outcome of a trade route action, shared by the web routes (which
    flash `message` with `category`) and the bot API (which returns it as
    JSON with HTTP `status`)."""
    result = {
        "ok": ok,
        "message": message,
        "category": category or ("success" if ok else "danger"),
        "status": status,
    }
    result.update(extra)
    return result


def _flash_and_redirect(result, success_url):
    flash(result["message"], result["category"])
    if result["ok"]:
        return redirect(request.referrer or success_url)
    return redirect(request.referrer or url_for("base_routes.index"))


def propose_route(proposer, acceptor, proposer_type, acceptor_type,
                  resources_a_to_b, resources_b_to_a, duration_ticks, proposal_note):
    """Propose a trade route on behalf of the current user (g.user), with
    every check the propose form makes. A `duration_ticks` of None or <= 0
    means indefinite. Returns a _result dict; on success it holds route_id
    (awaiting the partner) or change_id (an AI party: awaiting a
    moderator)."""
    if not duration_ticks or duration_ticks <= 0:
        duration_ticks = None
    proposal_note = (proposal_note or "").strip() or None

    if not _can_act_on_party(proposer_type, proposer):
        return _result(False, "You do not have permission to propose a trade route for that party.", "danger", status=403)

    if proposer == acceptor and proposer_type == acceptor_type:
        return _result(False, "A party cannot trade with itself.", "danger", status=400)

    try:
        resources_a_to_b = [
            {"resource": e["resource"], "quantity": int(e.get("quantity", 0))}
            for e in resources_a_to_b
            if e.get("resource") and int(e.get("quantity", 0)) > 0
        ]
        resources_b_to_a = [
            {"resource": e["resource"], "quantity": int(e.get("quantity", 0))}
            for e in resources_b_to_a
            if e.get("resource") and int(e.get("quantity", 0)) > 0
        ]
    except (ValueError, TypeError, AttributeError, KeyError):
        return _result(False, "Invalid resource list.", status=400)

    if not resources_a_to_b and not resources_b_to_a:
        return _result(False, "A trade route must include at least one resource.", "danger", status=400)

    # Check road connectivity
    dist, connected = get_road_path_distance(
        proposer, acceptor, party_a_type=proposer_type, party_b_type=acceptor_type,
    )
    if not connected:
        return _result(False, f"No road connection found between {proposer} and {acceptor}.", "danger", status=400)

    # Compute delay
    nation_a_doc = _resolve_party_doc(proposer_type, proposer, {"trade_speed": 1, "temperament": 1, "export_slots": 1, "import_slots": 1, "players": 1})
    nation_b_doc = _resolve_party_doc(acceptor_type, acceptor, {"trade_speed": 1, "temperament": 1, "players": 1})
    speed_a = (nation_a_doc or {}).get("trade_speed") or 7
    speed_b = (nation_b_doc or {}).get("trade_speed") or 7
    delay = compute_delay(dist, speed_a, speed_b)

    # Check export slots for proposer (a_to_b direction)
    from helpers.trade_route_helpers import _nations_share_market, _slot_cost_for_direction
    capacity = 4 if _nations_share_market(proposer, acceptor) else 2

    if resources_a_to_b:
        export_used, _ = count_route_slots(proposer)
        export_cap = (nation_a_doc or {}).get("export_slots", 3)
        new_export_cost = _slot_cost_for_direction(resources_a_to_b, capacity)
        if export_used + new_export_cost > export_cap:
            return _result(False, f"{proposer} does not have enough export slots for this route.", "danger", status=400)

    if resources_b_to_a:
        _, import_used = count_route_slots(proposer)
        import_cap = (nation_a_doc or {}).get("import_slots", 3)
        new_import_cost = _slot_cost_for_direction(resources_b_to_a, capacity)
        if import_used + new_import_cost > import_cap:
            return _result(False, f"{proposer} does not have enough import slots for this route.", "danger", status=400)

    current_session = _current_session()

    route_doc = {
        "nation_a": proposer,
        "nation_b": acceptor,
        "nation_a_type": proposer_type,
        "nation_b_type": acceptor_type,
        "proposer": proposer,
        "status": "pending",
        "resources_a_to_b": resources_a_to_b,
        "resources_b_to_a": resources_b_to_a,
        "road_distance": dist,
        "delay": delay,
        "duration_ticks": duration_ticks,
        "created_session": current_session,
        "accepted_session": None,
        "cancel_session": None,
        "cancelled_by": None,
        "ended_session": None,
        "proposal_note": proposal_note,
    }

    # Check if either party is AI (not controlled by a real player) —
    # such routes go to moderator approval instead of taking effect directly.
    involves_ai = _is_ai_party(proposer_type, nation_a_doc) or _is_ai_party(acceptor_type, nation_b_doc)
    if involves_ai:
        from helpers.change_helpers import request_change
        change_reason = f"Trade route proposed by {proposer} to {acceptor}"
        if proposal_note:
            change_reason += f": {proposal_note}"
        change_id = request_change(
            data_type="trade_routes",
            item_id=None,
            change_type="Add",
            before_data={},
            after_data=route_doc,
            reason=change_reason,
        )
        if not change_id:
            return _result(False, "Failed to submit the trade route for moderator approval.", status=500)
        return _result(
            True,
            f"Trade route involving an AI party submitted for moderator approval (change #{change_id}).",
            "info",
            status=201,
            change_id=str(change_id),
        )

    inserted = mongo.db.trade_routes.insert_one(route_doc)
    return _result(
        True,
        f"Trade route proposed to {acceptor}. Awaiting their acceptance.",
        status=201,
        route_id=str(inserted.inserted_id),
    )


@trade_route_routes.route("/trade_routes/propose", methods=["POST"])
def propose_trade_route():
    proposer = request.form.get("proposer_nation", "").strip()
    acceptor = request.form.get("acceptor_nation", "").strip()
    proposer_type = request.form.get("proposer_type", "nation").strip() or "nation"
    acceptor_type = request.form.get("acceptor_type", "nation").strip() or "nation"

    # Parse resources
    try:
        resources_a_to_b = json.loads(request.form.get("resources_a_to_b", "[]"))
        resources_b_to_a = json.loads(request.form.get("resources_b_to_a", "[]"))
    except (ValueError, TypeError):
        flash("Invalid resource list.", "danger")
        return redirect(request.referrer or url_for("base_routes.index"))

    duration_raw = request.form.get("duration_ticks", "0").strip()
    try:
        duration_ticks = int(duration_raw)
    except ValueError:
        duration_ticks = None

    result = propose_route(
        proposer, acceptor, proposer_type, acceptor_type,
        resources_a_to_b, resources_b_to_a, duration_ticks,
        request.form.get("proposal_note", ""),
    )
    return _flash_and_redirect(result, _party_item_url(proposer_type, proposer))


# ---------------------------------------------------------------------------
# Accept
# ---------------------------------------------------------------------------

def accept_route(route_id):
    """Accept a pending trade route on behalf of the current user (g.user),
    with the acceptor's slot checks. Returns a _result dict; on success it
    holds the route document as it was before acceptance."""
    from bson import ObjectId
    try:
        oid = ObjectId(route_id)
    except Exception:
        return _result(False, "Invalid route ID.", "danger", status=400)

    route = mongo.db.trade_routes.find_one({"_id": oid})
    if not route:
        return _result(False, "Trade route not found.", "danger", status=404)

    if route.get("status") != "pending":
        return _result(False, "This route is not pending acceptance.", "warning", status=409)

    acceptor = route["nation_b"]
    acceptor_type = route.get("nation_b_type", "nation")
    if not _can_act_on_party(acceptor_type, acceptor):
        return _result(False, "You do not have permission to accept this trade route.", "danger", status=403)

    # Slot check for acceptor — each direction's check only runs when THIS
    # route actually asks for that direction's slots (mirrors
    # propose_trade_route's checks above, which already gate import/export
    # independently). Without this, a route that only uses import slots
    # (e.g. new_export cost of 0) still got checked against the acceptor's
    # TOTAL export usage, which can already be over cap from other,
    # unrelated routes — incorrectly blocking acceptance of a route that
    # doesn't touch export capacity at all (see the "Khanya doesn't have
    # enough export slots" report for an import-only route).
    resources_a_to_b = route.get("resources_a_to_b", [])
    resources_b_to_a = route.get("resources_b_to_a", [])
    if resources_a_to_b or resources_b_to_a:
        from helpers.trade_route_helpers import _nations_share_market, _slot_cost_for_direction
        na, nb = route["nation_a"], route["nation_b"]
        capacity = 4 if _nations_share_market(na, nb) else 2
        export_used, import_used = count_route_slots(acceptor)
        acceptor_doc = _resolve_party_doc(acceptor_type, acceptor, {"import_slots": 1, "export_slots": 1})
        import_cap = (acceptor_doc or {}).get("import_slots", 3)
        export_cap = (acceptor_doc or {}).get("export_slots", 3)

        if resources_a_to_b:
            new_import = _slot_cost_for_direction(resources_a_to_b, capacity)
            if import_used + new_import > import_cap:
                return _result(False, f"{acceptor} does not have enough import slots.", "danger", status=400)
        if resources_b_to_a:
            new_export = _slot_cost_for_direction(resources_b_to_a, capacity)
            if export_used + new_export > export_cap:
                return _result(False, f"{acceptor} does not have enough export slots.", "danger", status=400)

    current_session = _current_session()
    mongo.db.trade_routes.update_one(
        {"_id": oid},
        {"$set": {"status": "active", "accepted_session": current_session}},
    )

    return _result(True, f"Trade route with {route['nation_a']} accepted.", route=route)


@trade_route_routes.route("/trade_routes/<route_id>/accept", methods=["POST"])
def accept_trade_route(route_id):
    result = accept_route(route_id)
    route = result.get("route") or {}
    return _flash_and_redirect(
        result, _party_item_url(route.get("nation_b_type", "nation"), route.get("nation_b", ""))
    )


# ---------------------------------------------------------------------------
# Reject
# ---------------------------------------------------------------------------

def reject_route(route_id):
    """Reject a pending trade route on behalf of the current user (g.user).
    Returns a _result dict; on success it holds the route document."""
    from bson import ObjectId
    try:
        oid = ObjectId(route_id)
    except Exception:
        return _result(False, "Invalid route ID.", "danger", status=400)

    route = mongo.db.trade_routes.find_one({"_id": oid})
    if not route:
        return _result(False, "Trade route not found.", "danger", status=404)

    if route.get("status") != "pending":
        return _result(False, "This route is not pending.", "warning", status=409)

    rejector = route["nation_b"]
    rejector_type = route.get("nation_b_type", "nation")
    if not _can_act_on_party(rejector_type, rejector):
        return _result(False, "You do not have permission to reject this trade route.", "danger", status=403)

    mongo.db.trade_routes.update_one({"_id": oid}, {"$set": {"status": "rejected"}})
    return _result(True, f"Trade route from {route['nation_a']} rejected.", route=route)


@trade_route_routes.route("/trade_routes/<route_id>/reject", methods=["POST"])
def reject_trade_route(route_id):
    result = reject_route(route_id)
    route = result.get("route") or {}
    return _flash_and_redirect(
        result, _party_item_url(route.get("nation_b_type", "nation"), route.get("nation_b", ""))
    )


# ---------------------------------------------------------------------------
# Cancel
# ---------------------------------------------------------------------------

@trade_route_routes.route("/trade_routes/<route_id>/cancel", methods=["POST"])
def cancel_trade_route(route_id):
    from bson import ObjectId
    try:
        oid = ObjectId(route_id)
    except Exception:
        flash("Invalid route ID.", "danger")
        return redirect(request.referrer or url_for("base_routes.index"))

    route = mongo.db.trade_routes.find_one({"_id": oid})
    if not route:
        flash("Trade route not found.", "danger")
        return redirect(request.referrer or url_for("base_routes.index"))

    if route.get("status") not in ("pending", "active", "ending"):
        flash("This route cannot be cancelled.", "warning")
        return redirect(request.referrer or url_for("base_routes.index"))

    canceller = request.form.get("cancelling_nation", "").strip()
    if canceller == route["nation_a"]:
        canceller_type = route.get("nation_a_type", "nation")
    elif canceller == route["nation_b"]:
        canceller_type = route.get("nation_b_type", "nation")
    else:
        flash("Invalid cancellation request.", "danger")
        return redirect(request.referrer or url_for("base_routes.index"))

    if not _can_act_on_party(canceller_type, canceller):
        flash("You do not have permission to cancel this trade route.", "danger")
        return redirect(request.referrer or url_for("base_routes.index"))

    # Withdrawing a pending proposal is always instant — it was never accepted
    if route.get("status") == "pending":
        mongo.db.trade_routes.update_one({"_id": oid}, {"$set": {"status": "rejected", "cancelled_by": canceller}})
        flash("Trade route proposal withdrawn.", "success")
        return redirect(request.referrer or _party_item_url(canceller_type, canceller))

    current_session = _current_session()
    delay = route.get("delay", 0)

    if delay == 0:
        # Instant cancellation — mark ended immediately
        new_status = "ended"
        update = {
            "status": "ended",
            "cancel_session": current_session,
            "cancelled_by": canceller,
            "ended_session": current_session,
        }
    else:
        new_status = "ending"
        update = {
            "status": "ending",
            "cancel_session": current_session,
            "cancelled_by": canceller,
        }

    mongo.db.trade_routes.update_one({"_id": oid}, {"$set": update})

    if new_status == "ended":
        flash("Trade route cancelled immediately.", "success")
    else:
        from helpers.trade_route_helpers import last_delivery_session
        lds = last_delivery_session({**route, **update})
        flash(
            f"Trade route cancellation requested. Final delivery will be session {lds}.",
            "success",
        )

    return redirect(request.referrer or _party_item_url(canceller_type, canceller))


# ---------------------------------------------------------------------------
# Admin list view
# ---------------------------------------------------------------------------

@trade_route_routes.route("/trade_routes")
@admin_required
def list_trade_routes():
    routes = list(mongo.db.trade_routes.find().sort("created_session", -1))
    current_session = _current_session()
    return render_template(
        "trade_routes_admin.html",
        routes=routes,
        current_session=current_session,
    )
