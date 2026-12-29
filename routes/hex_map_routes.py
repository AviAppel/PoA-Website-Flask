import os
import math
import requests as http_req
from flask import Blueprint, request, jsonify, render_template, g, Response
from bson import ObjectId
from app_core import mongo, json_data, upload_bytes_to_s3, compress_and_upload_image_to_s3
from helpers.auth_helpers import admin_required
from helpers.hex_map_helpers import (
    get_all_tiles,
    bump_tile_version,
    notify_tile_changed,
    get_neighbor_tiles,
    is_tile_legally_controllable,
    get_nation_tile_stats,
    snapshot_current_map,
    name_to_color,
    get_nation_node_proximity_restrictions,
    get_node_resource_positions,
    is_within_distance_of_node_resource,
)

hex_map_routes = Blueprint("hex_map_routes", __name__)


def _name_to_color(name):
    return name_to_color(name)


def _get_nation_colors():
    nations = list(mongo.db.nations.find({}, {"name": 1, "accent_color": 1, "_id": 0}))
    return {
        n["name"]: n.get("accent_color") or _name_to_color(n["name"])
        for n in nations
        if n.get("name")
    }


def _get_nation_overlords():
    """Returns {nation_name: overlord_name} for EVERY nation (overlord_name
    is "" when it has none) — the LIVE vassal/overlord relationships.

    Every nation gets an entry, not just current vassals, so that merging
    this with an older snapshot's saved nation_overlords (helpers/
    hex_map_helpers.py's _get_nation_overlords_snapshot) can tell "this
    nation had no overlord back then" (present with "") apart from "this
    nation didn't exist in that snapshot at all" (absent) — the former must
    NOT fall back to live data, or every nation that's since become (or
    stopped being) a vassal would show today's relationship instead of the
    historical one."""
    nations = list(mongo.db.nations.find({}, {"name": 1, "overlord": 1, "_id": 1}))

    overlord_ids = set()
    for n in nations:
        ov = n.get("overlord")
        if ov:
            try:
                overlord_ids.add(ObjectId(str(ov)))
            except Exception:
                pass

    overlord_names = {}
    if overlord_ids:
        for on in mongo.db.nations.find({"_id": {"$in": list(overlord_ids)}}, {"name": 1}):
            overlord_names[str(on["_id"])] = on.get("name", "")

    return {
        n["name"]: overlord_names.get(str(n.get("overlord") or ""), "")
        for n in nations
        if n.get("name")
    }


def _get_nation_list():
    """Returns [{name, color, overlord, admin, nomadic}] for all nations — used for autocomplete, color lookup, map labels, and admin range display."""
    nations = list(mongo.db.nations.find({}, {"name": 1, "accent_color": 1, "overlord": 1, "administration": 1, "is_nomadic": 1, "_id": 1}))
    overlords = _get_nation_overlords()

    return [
        {
            "name": n["name"],
            "color": n.get("accent_color") or _name_to_color(n["name"]),
            "overlord": overlords.get(n["name"], ""),
            "admin": n.get("administration", 1),
            "nomadic": bool(n.get("is_nomadic", False)),
        }
        for n in nations
        if n.get("name")
    ]


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _resource_color_map():
    """Build {key: color} for all resources, reading the optional color field."""
    result = {}
    for category in ("general_resources", "unique_resources", "luxury_resources"):
        for r in json_data.get(category, []):
            if r.get("color"):
                result[r["key"]] = r["color"]
    return result


@hex_map_routes.route("/api/hex-map/config")
def hex_map_config():
    cfg = mongo.db.global_modifiers.find_one({"name": "hex_map_config"}) or {}
    def _res_list(category):
        return [
            {"key": r["key"], "name": r["name"]}
            for r in json_data.get(category, [])
        ]

    city_types = [
        {"key": k, "name": v.get("display_name", k)}
        for k, v in json_data.get("cities", {}).items()
    ]

    # Resolve the current user's ruling nation for overlay default
    viewer_nation_name = ""
    if g.user:
        from calculations.visibility import get_viewer_nations
        vns = get_viewer_nations(g.user)
        if vns:
            viewer_nation_name = vns[0].get("name", "")

    return jsonify(
        {
            "cols":         cfg.get("cols",         20),
            "rows":         cfg.get("rows",         15),
            "hex_size":     cfg.get("hex_size",     40),
            "bg_offset_x":  cfg.get("bg_offset_x",  0),
            "bg_offset_y":  cfg.get("bg_offset_y",  0),
            "bg_scale":     cfg.get("bg_scale",     1.0),
            "resource_colors":    _resource_color_map(),
            "general_resources":  _res_list("general_resources"),
            "unique_resources":   _res_list("unique_resources"),
            "luxury_resources":   _res_list("luxury_resources"),
            "city_types":         city_types,
            "viewer_nation":      viewer_nation_name,
            "terrains":           json_data.get("terrains", {}),
        }
    )


@hex_map_routes.route("/api/hex-map/config", methods=["POST"])
def update_hex_map_config():
    if getattr(g, "edit_access_level", 0) < 10:
        return jsonify({"error": "Unauthorized"}), 403
    data = request.get_json() or {}
    allowed = {"cols", "rows", "hex_size", "bg_offset_x", "bg_offset_y", "bg_scale"}
    update = {k: v for k, v in data.items() if k in allowed}
    if update:
        mongo.db.global_modifiers.update_one(
            {"name": "hex_map_config"}, {"$set": update}, upsert=True
        )
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Tiles
# ---------------------------------------------------------------------------

def _cfg_fields(doc):
    """Extract cols/rows/hex_size from a config or snapshot document."""
    out = {}
    for key, default in (("cols", 20), ("rows", 15), ("hex_size", 40)):
        val = doc.get(key)
        if val:
            out[key] = val
    return out


@hex_map_routes.route("/api/hex-map/nation-list")
def hex_map_nation_list():
    return jsonify({"nations": _get_nation_list()})


@hex_map_routes.route("/api/hex-map/nation/<path:nation_name>/buildings")
def nation_buildings(nation_name):
    """Returns the cities and districts belonging to a nation, for tile placement."""
    nation = mongo.db.nations.find_one(
        {"name": nation_name},
        {"cities": 1, "districts": 1, "imperial_district": 1, "_id": 0},
    )
    if not nation:
        return jsonify({"cities": [], "districts": []})

    cities = [
        {"id": c["_id"], "name": c.get("name", ""), "type": c.get("type", "")}
        for c in nation.get("cities", [])
    ]

    # Collect all def_keys that need display name lookups
    def_keys = [d["def_key"] for d in nation.get("districts", []) if d.get("def_key")]
    imp_data = nation.get("imperial_district")
    if imp_data and imp_data.get("def_key"):
        def_keys.append(imp_data["def_key"])

    def_display_names = {}
    if def_keys:
        for doc in mongo.db.district_defs.find({"key": {"$in": def_keys}}, {"key": 1, "display_name": 1, "_id": 0}):
            def_display_names[doc["key"]] = doc.get("display_name", doc["key"])

    def _district_label(d):
        if d.get("def_key"):
            return def_display_names.get(d["def_key"], d["def_key"])
        return d.get("type", "")

    districts = []
    if imp_data:
        label = _district_label(imp_data) or imp_data.get("type", "")
        # Default matches _sync_district_node's own default ("") rather than
        # a sentinel like "imperial" -- the two need to agree so a nation
        # whose imperial_district predates _ensure_item_ids stamping a real
        # id can still round-trip (both sides compare equal on "").
        entry = {"id": imp_data.get("_id", ""), "type": imp_data.get("type", ""),
                 "display_name": label, "imperial": True}
        if imp_data.get("def_key"):
            entry["def_key"] = imp_data["def_key"]
        districts.append(entry)

    for d in nation.get("districts", []):
        entry = {"id": d["_id"], "type": d.get("type", ""), "display_name": _district_label(d)}
        if d.get("def_key"):
            entry["def_key"] = d["def_key"]
        districts.append(entry)

    return jsonify({"cities": cities, "districts": districts})


@hex_map_routes.route("/api/hex-map/nation/<path:nation_name>/quick-add-city", methods=["POST"])
def quick_add_city(nation_name):
    """Admin-only: create a new city on a nation and return its id.

    Fills the first blank placeholder slot in the nation's cities array if
    one exists, rather than always appending. Nations often carry unused
    blank entries (city_slots padding) ahead of real cities in the array;
    appending past them pushes the new city beyond the visible/effective
    slot range, where it can get cut off on later edits.
    """
    if getattr(g, "edit_access_level", 0) < 10:
        return jsonify({"error": "Unauthorized"}), 403

    data = request.get_json() or {}
    city_name = (data.get("name") or "").strip()
    city_type = (data.get("type") or "").strip()
    if not city_name or not city_type:
        return jsonify({"error": "Name and type are required"}), 400

    nation = mongo.db.nations.find_one({"name": nation_name}, {"cities": 1})
    if not nation:
        return jsonify({"error": "Nation not found"}), 404

    import uuid
    cities = nation.get("cities", [])
    empty_idx = next((i for i, c in enumerate(cities) if isinstance(c, dict) and not c.get("type")), None)

    if empty_idx is not None:
        city_id = cities[empty_idx].get("_id") or uuid.uuid4().hex[:8]
        mongo.db.nations.update_one(
            {"_id": nation["_id"]},
            {"$set": {
                f"cities.{empty_idx}._id": city_id,
                f"cities.{empty_idx}.name": city_name,
                f"cities.{empty_idx}.type": city_type,
            }},
        )
    else:
        city_id = uuid.uuid4().hex[:8]
        city = {"_id": city_id, "name": city_name, "type": city_type, "node": "", "wall": ""}
        mongo.db.nations.update_one(
            {"_id": nation["_id"]},
            {"$push": {"cities": city}},
        )

    return jsonify({"ok": True, "city": {"id": city_id, "name": city_name, "type": city_type}})


@hex_map_routes.route("/api/hex-map/wonder-list")
def wonder_list_for_map():
    """Returns all wonders for tile placement."""
    wonders = list(mongo.db.wonders.find({}, {"name": 1, "owner_nation": 1, "_id": 1}))

    # Bulk-resolve owner nation names from string _id values
    owner_ids = set()
    for w in wonders:
        val = w.get("owner_nation")
        if val and isinstance(val, str):
            try:
                owner_ids.add(ObjectId(val))
            except Exception:
                pass
    nation_names = {}
    if owner_ids:
        for n in mongo.db.nations.find({"_id": {"$in": list(owner_ids)}}, {"name": 1}):
            nation_names[str(n["_id"])] = n.get("name", "")

    result = []
    for w in wonders:
        owner_raw = w.get("owner_nation") or ""
        if isinstance(owner_raw, dict):
            owner_name = owner_raw.get("name", "")   # legacy dict format
        else:
            owner_name = nation_names.get(str(owner_raw), "")
        result.append({
            "id":           str(w["_id"]),
            "name":         w.get("name", ""),
            "owner_nation": owner_name,
        })
    return jsonify(result)


@hex_map_routes.route("/api/hex-map/market-list")
def market_list_for_map():
    """Returns all markets for bandit camp placement."""
    markets = list(mongo.db.markets.find({}, {"name": 1, "_id": 1}))
    return jsonify([{"id": str(m["_id"]), "name": m.get("name", "")} for m in markets])


@hex_map_routes.route("/api/hex-map/portal-list")
def portal_list_for_map():
    """Returns every existing portal tile, for the "Link to" picker in the
    tile edit form — including which pair_id (if any) each one currently
    carries, so the frontend can show "already linked to (q, r)" and warn
    before stealing a tile away from its current partner."""
    tiles = list(mongo.db.hex_map_tiles.find(
        {"portal": {"$exists": True, "$ne": None}},
        {"q": 1, "r": 1, "owner": 1, "portal": 1, "_id": 0},
    ))
    by_pair_id = {}
    for t in tiles:
        pair_id = (t.get("portal") or {}).get("pair_id")
        if pair_id:
            by_pair_id.setdefault(pair_id, []).append((t["q"], t["r"]))

    result = []
    for t in tiles:
        pair_id = (t.get("portal") or {}).get("pair_id")
        partner = next(
            (pos for pos in by_pair_id.get(pair_id, []) if pos != (t["q"], t["r"])),
            None,
        ) if pair_id else None
        result.append({
            "q": t["q"], "r": t["r"], "owner": t.get("owner", ""),
            "pair_id": pair_id,
            "partner": {"q": partner[0], "r": partner[1]} if partner else None,
        })
    return jsonify(result)


@hex_map_routes.route("/api/hex-map/debug-colors")
def hex_map_debug_colors():
    """Debug endpoint: shows the raw accent_color field and computed map color for every nation."""
    nations = list(mongo.db.nations.find({}, {"name": 1, "accent_color": 1, "_id": 0}))
    rows = []
    for n in nations:
        if not n.get("name"):
            continue
        stored = n.get("accent_color")
        rows.append({
            "name":        n["name"],
            "accent_color_raw": stored,
            "map_color":   stored or _name_to_color(n["name"]),
            "source":      "accent_color" if stored else "generated",
        })
    # Also include any tile owners not in the nation list
    tile_owners = mongo.db.hex_map_tiles.distinct("owner")
    nation_names = {r["name"] for r in rows}
    for owner in tile_owners:
        if owner and owner not in nation_names:
            rows.append({
                "name":           owner,
                "accent_color_raw": None,
                "map_color":      _name_to_color(owner),
                "source":         "generated (nation not found)",
            })
    return jsonify({"nations": rows})


@hex_map_routes.route("/api/hex-map/tiles")
def hex_map_tiles():
    cfg = mongo.db.global_modifiers.find_one({"name": "hex_map_config"}) or {}
    etag = f'"{cfg.get("tile_version", 0)}"'
    if request.headers.get("If-None-Match") == etag:
        return Response(status=304)
    resp = {"tiles": get_all_tiles(), "nation_colors": _get_nation_colors()}
    resp.update(_cfg_fields(cfg))
    response = jsonify(resp)
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    return response


@hex_map_routes.route("/api/hex-map/tiles/<int:session_num>")
def hex_map_tiles_session(session_num):
    snapshot = mongo.db.hex_map_history.find_one({"session": session_num})
    if snapshot:
        tiles  = snapshot.get("tiles", [])
        src    = snapshot
        # Use colors/overlords saved at snapshot time; fall back to live
        # values for any nation missing from the snapshot (e.g. one created
        # after this session, or an older snapshot taken before overlords
        # were saved at all).
        saved_colors    = snapshot.get("nation_colors", {})
        live_colors     = _get_nation_colors()
        colors          = {**live_colors, **saved_colors}   # saved takes precedence
        saved_overlords = snapshot.get("nation_overlords", {})
        live_overlords  = _get_nation_overlords()
        overlords       = {**live_overlords, **saved_overlords}
    else:
        tiles     = get_all_tiles()
        src       = mongo.db.global_modifiers.find_one({"name": "hex_map_config"}) or {}
        colors    = _get_nation_colors()
        overlords = _get_nation_overlords()
    resp = {"tiles": tiles, "nation_colors": colors, "nation_overlords": overlords}
    resp.update(_cfg_fields(src))
    return jsonify(resp)


def _node_resource(node):
    """Extract the resource type string from a tile node dict or string."""
    if not node:
        return ""
    if isinstance(node, dict):
        return node.get("resource_type") or node.get("value") or ""
    return str(node)


def _sync_district_node(district_ref, node_resource, owner_name):
    """Write the tile's node resource type into the placed district instance."""
    if not isinstance(district_ref, dict) or not district_ref.get("id"):
        return
    instance_id = str(district_ref["id"])
    if not owner_name:
        return
    nation = mongo.db.nations.find_one(
        {"name": owner_name}, {"districts": 1, "imperial_district": 1}
    )
    if not nation:
        return
    for d in nation.get("districts", []):
        if isinstance(d, dict) and str(d.get("_id", "")) == instance_id:
            mongo.db.nations.update_one(
                {"name": owner_name, "districts._id": instance_id},
                {"$set": {"districts.$.node": node_resource}},
            )
            return
    imp = nation.get("imperial_district") or {}
    if isinstance(imp, dict) and str(imp.get("_id", "")) == instance_id:
        mongo.db.nations.update_one(
            {"name": owner_name},
            {"$set": {"imperial_district.node": node_resource}},
        )


def _clear_district_node(district_ref, owner_name):
    """Clear the node field on a district instance when it's removed from a tile."""
    _sync_district_node(district_ref, "", owner_name)


def _grid_bounds():
    """Return (max_cols, max_rows) from the stored hex map config."""
    cfg = mongo.db.global_modifiers.find_one({"name": "hex_map_config"}) or {}
    return cfg.get("cols", 20), cfg.get("rows", 15)


def _tile_in_bounds(q, r, max_cols, max_rows):
    """Return True if (q, r) falls within the configured flat-top even-q grid."""
    col = q
    row = r + math.floor(q / 2)
    return 0 <= col < max_cols and 0 <= row < max_rows


def purge_out_of_bounds_tiles():
    """Delete tiles whose flat-top offset falls outside the configured grid.

    This removes phantom tiles left behind when the coordinate system changed
    from pointy-top to flat-top — they're invisible in the viewer but still
    pollute owner tile counts and territory_types.

    Returns the number of tiles deleted.
    """
    max_cols, max_rows = _grid_bounds()
    all_tiles = list(mongo.db.hex_map_tiles.find({}, {"q": 1, "r": 1}))
    stale_ids = [
        t["_id"] for t in all_tiles
        if not _tile_in_bounds(t["q"], t["r"], max_cols, max_rows)
    ]
    if stale_ids:
        mongo.db.hex_map_tiles.delete_many({"_id": {"$in": stale_ids}})
    return len(stale_ids)


def _resync_nation_territory(nation_name):
    """Recount terrain types from hex_map_tiles and write to nations.territory_types."""
    if not nation_name:
        return
    pipeline = [
        {"$match": {"owner": nation_name, "terrain": {"$exists": True, "$ne": None}}},
        {"$group": {"_id": "$terrain", "count": {"$sum": 1}}},
    ]
    counts = {doc["_id"]: doc["count"] for doc in mongo.db.hex_map_tiles.aggregate(pipeline)}
    mongo.db.nations.update_one({"name": nation_name}, {"$set": {"territory_types": counts}})


def _resync_nation_routes(nation_name):
    """Recount route tiles owned by nation_name and write to nations.road_usage."""
    if not nation_name:
        return
    count = mongo.db.hex_map_tiles.count_documents({"route.owner": nation_name})
    mongo.db.nations.update_one({"name": nation_name}, {"$set": {"road_usage": count}})


def _is_water_terrain(terrain_key):
    """Return True if the terrain is a water-only tile (naval-accessible but not land-traversable)."""
    data = json_data.get("terrains", {}).get(terrain_key, {})
    return bool(data.get("naval_speed_cost") and not data.get("speed_cost"))


def _nation_blocks_water_routes(nation_name):
    """Return True if the named nation has the no_water_routes modifier active."""
    if not nation_name:
        return False
    nation = mongo.db.nations.find_one({"name": nation_name}, {"overall_total_modifiers": 1})
    return bool((nation or {}).get("overall_total_modifiers", {}).get("no_water_routes", 0))


def _sync_wonder(wonder_ref, owner_name, node_resource):
    """Update a wonder's owner_nation (string _id) and node from tile data."""
    if not isinstance(wonder_ref, dict) or not wonder_ref.get("id"):
        return
    try:
        wid = ObjectId(str(wonder_ref["id"]))
    except Exception:
        return
    update = {"node": node_resource}
    if owner_name:
        nation = mongo.db.nations.find_one({"name": owner_name}, {"_id": 1})
        update["owner_nation"] = str(nation["_id"]) if nation else None
    else:
        update["owner_nation"] = None
    mongo.db.wonders.update_one({"_id": wid}, {"$set": update})


def _tile_filter(q, r):
    """Type-flexible (q, r) match — tiles may be stored as int or float."""
    return {"q": {"$in": [q, float(q)]}, "r": {"$in": [r, float(r)]}}


def _upsert_tile_fields(q, r, fields):
    """Write `fields` onto the tile at (q, r), creating its document if one
    doesn't exist yet and deduping any stale copies — mirrors
    update_hex_map_tile's own find-or-insert-plus-cleanup logic (lines
    ~673-682 below) for a tile that isn't the one the request was actually
    submitted for.

    Needed because a bare update_one silently matches zero documents (no
    error, nothing written) for any tile that has never been individually
    saved before — true for most of a large map, where only
    actively-edited tiles get their own hex_map_tiles document. Without
    this, _resolve_portal_link's side-effect write to a portal's PARTNER
    tile would vanish whenever that partner happened to be an
    untouched tile — exactly the "linked one side, only one side rendered"
    bug reported 2026-11-29."""
    existing = mongo.db.hex_map_tiles.find_one(_tile_filter(q, r))
    doc = dict(fields)
    doc["q"] = q
    doc["r"] = r
    if existing and existing.get("_id"):
        tile_id = existing["_id"]
        mongo.db.hex_map_tiles.update_one({"_id": tile_id}, {"$set": doc})
        mongo.db.hex_map_tiles.delete_many({
            "q": {"$in": [q, float(q)]}, "r": {"$in": [r, float(r)]},
            "_id": {"$ne": tile_id},
        })
    else:
        mongo.db.hex_map_tiles.insert_one(doc)


def _resolve_portal_link(q, r, portal_field):
    """Resolve the submitted `portal` value into the shape actually stored
    on the tile ({"pair_id": "..."} or None), performing the matching
    side-effect writes on any OTHER tile the pairing touches.

    Replaces the old "both tiles happen to share the same color" pairing
    (see _build_portal_map in helpers/trade_route_helpers.py) with an
    explicit link: the admin picks the exact partner tile, and a fresh
    pair_id is generated for that pair — no risk of a 3rd/4th tile
    accidentally sharing an identifier and silently breaking the pairing
    for all of them (see the 2026-10-11 Taika/Bloodlight Vigil report).

    portal_field shapes accepted from the client:
      - None                          → unlink (clear this tile's portal
                                         AND its current partner's, if any)
      - {"link_to": {"q": X, "r": Y}} → link this tile with (X, Y): any
                                         existing partner on EITHER side is
                                         cleared first, then both tiles get
                                         a freshly generated shared pair_id
    """
    current_portal = (mongo.db.hex_map_tiles.find_one(_tile_filter(q, r), {"portal": 1}) or {}).get("portal")
    old_pair_id = (current_portal or {}).get("pair_id")

    def _clear_partner_of(pair_id, except_q, except_r):
        if not pair_id:
            return
        mongo.db.hex_map_tiles.update_many(
            {
                "portal.pair_id": pair_id,
                "$nor": [{"q": {"$in": [except_q, float(except_q)]}, "r": {"$in": [except_r, float(except_r)]}}],
            },
            {"$set": {"portal": None}},
        )

    if portal_field is None:
        _clear_partner_of(old_pair_id, q, r)
        return None

    if isinstance(portal_field, dict) and "link_to" in portal_field:
        link_to = portal_field.get("link_to") or {}
        target_q, target_r = link_to.get("q"), link_to.get("r")
        if target_q is None or target_r is None or (target_q == q and target_r == r):
            return current_portal  # malformed/no-op request — leave untouched

        target_portal = (mongo.db.hex_map_tiles.find_one(_tile_filter(target_q, target_r), {"portal": 1}) or {}).get("portal")
        target_old_pair_id = (target_portal or {}).get("pair_id")

        # Clear whatever either side was previously paired with — a tile
        # can only ever have one partner at a time.
        _clear_partner_of(old_pair_id, q, r)
        _clear_partner_of(target_old_pair_id, target_q, target_r)

        import uuid
        new_pair_id = uuid.uuid4().hex[:8]
        _upsert_tile_fields(target_q, target_r, {"portal": {"pair_id": new_pair_id}})
        return {"pair_id": new_pair_id}

    # Defensive fallback for an already-resolved {"pair_id": ...} payload.
    return portal_field


@hex_map_routes.route("/api/hex-map/tile/<signed_int:q>/<signed_int:r>", methods=["POST"])
def update_hex_map_tile(q, r):
    if getattr(g, "edit_access_level", 0) < 10:
        return jsonify({"error": "Unauthorized"}), 403
    data = request.get_json() or {}
    allowed = {"terrain", "node", "city", "district", "wonder", "owner", "capital", "region", "portal", "route", "bandit_camp"}
    update = {k: v for k, v in data.items() if k in allowed}
    if not update:
        return jsonify({"ok": True})

    # Enforce: the capital hex may only ever hold a city, never a district —
    # matches the AI-side exclusion in calculations.field_calculations
    # _compute_legal_placement. Checked against the EFFECTIVE state (this
    # update layered over whatever isn't being changed) since either field
    # can be edited independently of the other.
    def _effective_tile_field(field):
        if field in update:
            return update[field]
        existing = mongo.db.hex_map_tiles.find_one(
            {"q": {"$in": [q, float(q)]}, "r": {"$in": [r, float(r)]}}, {field: 1, "_id": 0}
        ) or {}
        return existing.get(field)

    if update.get("district") and _effective_tile_field("capital"):
        return jsonify({"error": "The capital hex cannot have a district — only a city may be built there."}), 422
    if update.get("capital") and _effective_tile_field("district"):
        return jsonify({"error": "This tile has a district and cannot be marked as the capital — clear the district first."}), 422

    # Enforce route terrain restrictions
    _ROUTE_BLOCKED = {
        1: {"hazardous_land", "hazardous_water", "mountain", "deep_water"},
        2: {"hazardous_land", "hazardous_water", "mountain", "deep_water"},
        3: {"deep_water"},
    }
    if "route" in update and update["route"]:
        route_tier    = update["route"].get("tier")
        tile_terrain  = update.get("terrain") or (mongo.db.hex_map_tiles.find_one(
            {"q": {"$in": [q, float(q)]}, "r": {"$in": [r, float(r)]}}, {"terrain": 1, "_id": 0}
        ) or {}).get("terrain", "")
        if tile_terrain in _ROUTE_BLOCKED.get(route_tier, set()):
            return jsonify({"error": f"Tier {route_tier} routes cannot be built on {tile_terrain} terrain."}), 422
        route_owner = update["route"].get("owner", "")
        if _is_water_terrain(tile_terrain) and _nation_blocks_water_routes(route_owner):
            return jsonify({"error": f"{route_owner} cannot build routes on water terrain."}), 422

    # Enforce territory restrictions before saving
    if "owner" in update and update["owner"]:
        if not is_tile_legally_controllable(q, r, update["owner"]):
            return jsonify({"error": "This tile cannot be claimed: it violates a territory restriction."}), 422

    # Find the existing tile using a type-flexible query (q/r may be stored as int or float)
    # to avoid a silent upsert-creates-duplicate bug when types don't match exactly.
    current = mongo.db.hex_map_tiles.find_one(
        {"q": {"$in": [q, float(q)]}, "r": {"$in": [r, float(r)]}}
    ) or {}

    if "portal" in update:
        update["portal"] = _resolve_portal_link(q, r, update["portal"])

    update["q"] = q
    update["r"] = r
    if current.get("_id"):
        tile_id = current["_id"]
        mongo.db.hex_map_tiles.update_one({"_id": tile_id}, {"$set": update})
        # Remove any duplicate documents at the same coordinate so stale copies
        # don't win on the next page load.
        mongo.db.hex_map_tiles.delete_many({
            "q": {"$in": [q, float(q)]},
            "r": {"$in": [r, float(r)]},
            "_id": {"$ne": tile_id},
        })
    else:
        tile_id = mongo.db.hex_map_tiles.insert_one(update).inserted_id

    # Effective state after update
    effective = {**current, **update}
    eff_node     = effective.get("node") or {}
    eff_owner    = effective.get("owner", "")
    eff_district = effective.get("district") or {}
    eff_wonder   = effective.get("wonder") or {}
    node_res     = _node_resource(eff_node)

    prev_district = current.get("district") or {}
    prev_wonder   = current.get("wonder") or {}
    prev_owner    = current.get("owner", "")

    # ── District node sync ──────────────────────────────────────────────────
    if "district" in update:
        new_district = update.get("district") or {}
        if prev_district.get("id") and not new_district.get("id"):
            # District removed — clear its node
            _clear_district_node(prev_district, prev_owner)
        elif new_district.get("id"):
            # District placed (or replaced) — write current tile node
            _sync_district_node(new_district, node_res, eff_owner)
    elif ("node" in update or "owner" in update) and eff_district.get("id"):
        # Node or owner changed on a tile that already has a district
        _sync_district_node(eff_district, node_res, eff_owner)

    # ── Wonder owner / node sync ─────────────────────────────────────────────
    if "wonder" in update:
        new_wonder = update.get("wonder") or {}
        if prev_wonder.get("id") and not new_wonder.get("id"):
            # Wonder removed — clear its owner
            _sync_wonder(prev_wonder, "", "")
        elif new_wonder.get("id"):
            # Wonder placed (or replaced)
            _sync_wonder(new_wonder, eff_owner, node_res)
    elif ("owner" in update or "node" in update) and eff_wonder.get("id"):
        # Owner or node changed on a tile that already has a wonder
        _sync_wonder(eff_wonder, eff_owner, node_res)

    # ── Territory type sync ───────────────────────────────────────────────────
    if "owner" in update or "terrain" in update:
        _resync_nation_territory(eff_owner)
        if "owner" in update and prev_owner and prev_owner != eff_owner:
            _resync_nation_territory(prev_owner)

    # ── Route capacity sync ───────────────────────────────────────────────────
    if "route" in update:
        eff_route_owner  = (effective.get("route") or {}).get("owner", "")
        prev_route_owner = (current.get("route") or {}).get("owner", "")
        _resync_nation_routes(eff_route_owner)
        if prev_route_owner and prev_route_owner != eff_route_owner:
            _resync_nation_routes(prev_route_owner)

    notify_tile_changed(tile_id)
    return jsonify({"ok": True})


@hex_map_routes.route("/api/hex-map/purge-oob-tiles", methods=["POST"])
@admin_required
def purge_oob_tiles():
    """Delete tiles outside the current configured grid bounds.

    Run this after configuring the correct cols/rows to remove phantom tiles
    left behind by coordinate system changes (e.g., pointy-top → flat-top).
    """
    deleted = purge_out_of_bounds_tiles()
    # Re-sync territory for all nations after the purge
    pipeline = [
        {"$match": {"owner": {"$exists": True, "$ne": None, "$ne": ""}, "terrain": {"$exists": True, "$ne": None}}},
        {"$group": {"_id": {"owner": "$owner", "terrain": "$terrain"}, "count": {"$sum": 1}}},
    ]
    nation_counts = {}
    for doc in mongo.db.hex_map_tiles.aggregate(pipeline):
        nation_counts.setdefault(doc["_id"]["owner"], {})[doc["_id"]["terrain"]] = doc["count"]
    for nation_name, counts in nation_counts.items():
        mongo.db.nations.update_one({"name": nation_name}, {"$set": {"territory_types": counts}})
    owned = set(nation_counts.keys())
    mongo.db.nations.update_many(
        {"name": {"$nin": list(owned)}, "territory_types": {"$exists": True}},
        {"$set": {"territory_types": {}}},
    )
    if deleted:
        bump_tile_version()
    return jsonify({"ok": True, "tiles_deleted": deleted, "nations_resynced": len(nation_counts)})


@hex_map_routes.route("/api/hex-map/normalize-tile-coords", methods=["POST"])
@admin_required
def normalize_tile_coords():
    """Fix tile coordinate types and remove duplicate tiles at the same position.

    Two problems are fixed in one pass:
    1. Float q/r (e.g. 5.0) converted to integer (5).
    2. Duplicate documents at the same (q, r) — the one with the most fields
       (most data) is kept; all others are deleted.

    Safe to run multiple times.
    """
    from collections import defaultdict
    all_tiles = list(mongo.db.hex_map_tiles.find({}, {"_id": 1, "q": 1, "r": 1}))

    # Step 1: normalise float coords to int
    type_fixed = 0
    for tile in all_tiles:
        q_val, r_val = tile.get("q"), tile.get("r")
        if not isinstance(q_val, int) or not isinstance(r_val, int):
            try:
                mongo.db.hex_map_tiles.update_one(
                    {"_id": tile["_id"]},
                    {"$set": {"q": int(q_val), "r": int(r_val)}},
                )
                tile["q"] = int(q_val)
                tile["r"] = int(r_val)
                type_fixed += 1
            except (TypeError, ValueError):
                pass

    # Step 2: find and remove duplicates — group by (q, r), keep richest doc
    coord_groups = defaultdict(list)
    for tile in all_tiles:
        try:
            coord_groups[(int(tile["q"]), int(tile["r"]))].append(tile["_id"])
        except (TypeError, ValueError, KeyError):
            pass

    dupes_removed = 0
    for (q_int, r_int), ids in coord_groups.items():
        if len(ids) <= 1:
            continue
        # Fetch full docs to pick the one with the most fields (most complete data)
        docs = list(mongo.db.hex_map_tiles.find({"_id": {"$in": ids}}))
        best = max(docs, key=lambda d: len(d))
        stale_ids = [d["_id"] for d in docs if d["_id"] != best["_id"]]
        mongo.db.hex_map_tiles.delete_many({"_id": {"$in": stale_ids}})
        dupes_removed += len(stale_ids)

    if type_fixed or dupes_removed:
        bump_tile_version()
    return jsonify({"ok": True, "types_fixed": type_fixed, "duplicates_removed": dupes_removed})


@hex_map_routes.route("/api/hex-map/post-map-to-discord", methods=["POST"])
@admin_required
def post_map_to_discord():
    """Manually (re)post the current map image to Discord -- for when the
    automatic post inside tick_helpers.give_tick_summary failed or was
    skipped (missing/misconfigured screenshotone/Discord env vars, a
    transient failure, etc.) and an admin wants to retry it without waiting
    for the next tick. Mirrors post_tick_summary_to_discord's role for the
    text summary, including surfacing the actual failure reason rather
    than a bare "it didn't post"."""
    from helpers.map_export_helpers import post_map_image_to_discord
    result = post_map_image_to_discord()
    if result.get("ok"):
        return jsonify({"ok": True, "message": "Posted to Discord"})
    return jsonify({"ok": False, "message": f"Failed: {result.get('error')}"}), 502


@hex_map_routes.route("/api/hex-map/sync-all-territory", methods=["POST"])
@admin_required
def sync_all_territory():
    """Recount terrain types for every nation from current tile data.

    Also purges any tiles outside the configured grid bounds (stale tiles
    from old coordinate systems are invisible and must not count).
    """
    purge_out_of_bounds_tiles()

    pipeline = [
        {"$match": {"owner": {"$exists": True, "$ne": None, "$ne": ""}, "terrain": {"$exists": True, "$ne": None}}},
        {"$group": {"_id": {"owner": "$owner", "terrain": "$terrain"}, "count": {"$sum": 1}}},
    ]
    nation_counts = {}
    for doc in mongo.db.hex_map_tiles.aggregate(pipeline):
        owner   = doc["_id"]["owner"]
        terrain = doc["_id"]["terrain"]
        nation_counts.setdefault(owner, {})[terrain] = doc["count"]

    updated = 0
    for nation_name, counts in nation_counts.items():
        mongo.db.nations.update_one({"name": nation_name}, {"$set": {"territory_types": counts}})
        updated += 1

    # Zero out nations that own no tiles
    owned_nations = set(nation_counts.keys())
    mongo.db.nations.update_many(
        {"name": {"$nin": list(owned_nations)}, "territory_types": {"$exists": True}},
        {"$set": {"territory_types": {}}},
    )
    bump_tile_version()
    return jsonify({"ok": True, "nations_updated": updated})


@hex_map_routes.route("/api/hex-map/sync-all-routes", methods=["POST"])
@admin_required
def sync_all_routes():
    """Recount route tiles per nation and write to road_usage on each nation."""
    pipeline = [
        {"$match": {"route.owner": {"$exists": True, "$ne": None, "$ne": ""}}},
        {"$group": {"_id": "$route.owner", "count": {"$sum": 1}}},
    ]
    route_counts = {doc["_id"]: doc["count"] for doc in mongo.db.hex_map_tiles.aggregate(pipeline)}

    updated = 0
    for nation_name, count in route_counts.items():
        result = mongo.db.nations.update_one({"name": nation_name}, {"$set": {"road_usage": count}})
        if result.matched_count:
            updated += 1

    owned = set(route_counts.keys())
    mongo.db.nations.update_many(
        {"name": {"$nin": list(owned)}, "road_usage": {"$gt": 0}},
        {"$set": {"road_usage": 0}},
    )
    return jsonify({"ok": True, "nations_updated": updated})


@hex_map_routes.route("/api/hex-map/tile/<signed_int:q>/<signed_int:r>/adjacency")
def hex_tile_adjacency(q, r):
    return jsonify({"neighbors": get_neighbor_tiles(q, r)})


@hex_map_routes.route("/api/hex-map/trade-distances")
def trade_distances_api():
    """Return terrain-weighted city→city trade distances from a given nation.

    ?nation=<name> — the source nation.
    Returns {nation_name: {cost, delay, connectable}} for all other nations.
    """
    nation_name = request.args.get("nation", "").strip()
    if not nation_name:
        return jsonify({"error": "nation parameter required"}), 400
    from helpers.trade_route_helpers import get_all_trade_distances
    result = get_all_trade_distances(nation_name)
    return jsonify({"nation": nation_name, "distances": result})


@hex_map_routes.route("/api/hex-map/diplomatic-range")
def diplomatic_range_api():
    """Return which nations are within diplomatic range of a given nation.

    ?nation=<name> — the source nation.
    Returns {nation_name: {in_range, cost}} for all other nations.
    """
    nation_name = request.args.get("nation", "").strip()
    if not nation_name:
        return jsonify({"error": "nation parameter required"}), 400

    source = mongo.db.nations.find_one(
        {"name": nation_name},
        {"diplomatic_range": 1, "_id": 0},
    )
    if not source:
        return jsonify({"error": "Nation not found"}), 404

    dip_range = int(source.get("diplomatic_range") or 0)

    from helpers.trade_route_helpers import get_all_trade_distances
    distances = get_all_trade_distances(nation_name)

    result = {}
    for other_name, data in distances.items():
        cost = data.get("cost")
        result[other_name] = {
            "in_range":  cost is not None and cost <= dip_range,
            "cost":      cost,
            "dip_range": dip_range,
        }
    return jsonify({"nation": nation_name, "dip_range": dip_range, "nations": result})


# ---------------------------------------------------------------------------
# City type images
# ---------------------------------------------------------------------------

_ALLOWED_IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}


@hex_map_routes.route("/api/cities/image-map")
def city_type_image_map():
    """Returns {city_type_key: image_url} for all types that have a custom image."""
    doc = mongo.db.global_modifiers.find_one({"name": "city_type_images"}) or {}
    return jsonify(doc.get("images", {}))


@hex_map_routes.route("/admin/grid-calibration")
@admin_required
def grid_calibration_page():
    return render_template("grid_calibration.html")


@hex_map_routes.route("/admin/city-type-images")
@admin_required
def city_type_images_page():
    doc = mongo.db.global_modifiers.find_one({"name": "city_type_images"}) or {}
    current_images = doc.get("images", {})
    city_types = [
        {"key": k, "display_name": v.get("display_name", k), "image": current_images.get(k, "")}
        for k, v in json_data.get("cities", {}).items()
    ]
    return render_template("city_type_images.html", city_types=city_types)


@hex_map_routes.route("/admin/city-type-images/upload", methods=["POST"])
@admin_required
def city_type_image_upload():
    if "image" not in request.files:
        return jsonify({"success": False, "error": "No file provided"}), 400
    file = request.files["image"]
    if not file.filename:
        return jsonify({"success": False, "error": "No file selected"}), 400

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in _ALLOWED_IMAGE_EXTENSIONS:
        return jsonify({"success": False, "error": f"File type '{ext}' not allowed"}), 400

    city_type = request.form.get("city_type", "").strip()
    if not city_type:
        return jsonify({"success": False, "error": "No city_type provided"}), 400

    safe_type = "".join(c if c.isalnum() or c in "-_" else "_" for c in city_type).lower()
    s3_key = f"city_type_images/{safe_type}{ext}"

    file_bytes = file.read()
    content_type = file.content_type or "image/jpeg"

    success, result = upload_bytes_to_s3(file_bytes, s3_key, content_type)
    if success:
        mongo.db.global_modifiers.update_one(
            {"name": "city_type_images"},
            {"$set": {f"images.{city_type}": result}},
            upsert=True,
        )
        return jsonify({"success": True, "url": result})
    else:
        return jsonify({"success": False, "error": result}), 500


# ---------------------------------------------------------------------------
# Imperial district images
# ---------------------------------------------------------------------------
# Imperial districts (json-data/nation_imperial_districts.json) aren't
# district_defs, so they have no def_key image; the map looks their icon up
# here by the district's type key instead (tile.district.type, e.g. "arsenal").


def _imperial_district_images():
    doc = mongo.db.global_modifiers.find_one({"name": "imperial_district_images"}) or {}
    return doc.get("images", {}) or {}


@hex_map_routes.route("/api/imperial-districts/image-map")
def imperial_district_image_map():
    """Returns {imperial_district_key: image_url} for all imperial districts
    that have a custom image."""
    return jsonify(_imperial_district_images())


@hex_map_routes.route("/admin/imperial-district-images")
@admin_required
def imperial_district_images_page():
    current_images = _imperial_district_images()
    districts = [
        {"key": k, "display_name": v.get("display_name", k), "image": current_images.get(k, "")}
        for k, v in json_data.get("nation_imperial_districts", {}).items()
    ]
    return render_template("imperial_district_images.html", districts=districts)


@hex_map_routes.route("/admin/imperial-district-images/upload", methods=["POST"])
@admin_required
def imperial_district_image_upload():
    if "image" not in request.files:
        return jsonify({"success": False, "error": "No file provided"}), 400
    file = request.files["image"]
    if not file.filename:
        return jsonify({"success": False, "error": "No file selected"}), 400

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in _ALLOWED_IMAGE_EXTENSIONS:
        return jsonify({"success": False, "error": f"File type '{ext}' not allowed"}), 400

    district = request.form.get("district", "").strip()
    if district not in json_data.get("nation_imperial_districts", {}):
        return jsonify({"success": False, "error": f"Unknown imperial district {district!r}"}), 400

    s3_key = f"imperial_district_images/{district}{ext}"
    success, result = upload_bytes_to_s3(file.read(), s3_key, file.content_type or "image/png")
    if not success:
        return jsonify({"success": False, "error": result}), 500
    mongo.db.global_modifiers.update_one(
        {"name": "imperial_district_images"},
        {"$set": {f"images.{district}": result}},
        upsert=True,
    )
    return jsonify({"success": True, "url": result})


# ---------------------------------------------------------------------------
# Nation stats / reachability
# ---------------------------------------------------------------------------

@hex_map_routes.route("/api/hex-map/nation/<path:nation_name>/stats")
def nation_tile_stats(nation_name):
    return jsonify(get_nation_tile_stats(nation_name))


@hex_map_routes.route("/api/hex-map/nation/<path:nation_name>/reachable/<signed_int:q>/<signed_int:r>")
def nation_tile_reachable(nation_name, q, r):
    return jsonify({"reachable": is_tile_legally_controllable(q, r, nation_name)})


@hex_map_routes.route("/api/hex-map/nation/<path:nation_name>/restriction-tiles")
def nation_restriction_tiles(nation_name):
    """Return all map tiles that violate the nation's territory proximity restrictions."""
    restrictions = get_nation_node_proximity_restrictions(nation_name)
    if not restrictions:
        return jsonify({"forbidden": []})
    all_tiles = list(mongo.db.hex_map_tiles.find({}, {"q": 1, "r": 1, "_id": 0}))
    forbidden = set()
    for resource_type, max_distance in restrictions:
        node_positions = get_node_resource_positions(resource_type)
        if not node_positions:
            continue
        for tile in all_tiles:
            q, r = tile["q"], tile["r"]
            if not is_within_distance_of_node_resource(q, r, resource_type, max_distance, node_positions):
                forbidden.add((q, r))
    return jsonify({"forbidden": [[q, r] for q, r in forbidden]})


# ---------------------------------------------------------------------------
# Region endpoints
# ---------------------------------------------------------------------------

@hex_map_routes.route("/api/hex-map/region-list")
def hex_region_list():
    """Return all regions with their map colors, pulled from the regions collection."""
    regions = list(mongo.db.regions.find({}, {"name": 1, "map_color": 1, "_id": 0}))
    return jsonify({"regions": [
        {"name": r["name"], "color": r.get("map_color") or "#888888"}
        for r in regions if r.get("name")
    ]})


@hex_map_routes.route("/api/hex-map/region/<path:region_name>/color", methods=["POST"])
@admin_required
def update_region_map_color(region_name):
    """Update just the map_color field on an existing region."""
    data  = request.get_json() or {}
    color = (data.get("color") or "#888888").strip()
    result = mongo.db.regions.update_one({"name": region_name}, {"$set": {"map_color": color}})
    if result.matched_count == 0:
        return jsonify({"error": "Region not found"}), 404
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Sync nation regions
# ---------------------------------------------------------------------------

@hex_map_routes.route("/api/hex-map/sync-nation-regions", methods=["POST"])
@admin_required
def sync_nation_regions():
    """Set each nation's region field based on their capital tile's region.

    Falls back to the region covering the majority of the nation's tiles if
    no capital tile exists or the capital has no region assigned.
    """
    region_id_map = {
        r["name"]: str(r["_id"])
        for r in mongo.db.regions.find({}, {"name": 1})
        if r.get("name")
    }

    updated = 0
    skipped = 0

    for nation in mongo.db.nations.find({}, {"name": 1}):
        name = nation.get("name")
        if not name:
            continue

        region_id = None

        # Prefer capital tile's region
        capital_tile = mongo.db.hex_map_tiles.find_one(
            {"owner": name, "capital": True},
            {"region": 1}
        )
        if capital_tile and capital_tile.get("region"):
            region_id = region_id_map.get(capital_tile["region"])

        # Fallback: region with the most owned tiles
        if not region_id:
            pipeline = [
                {"$match": {"owner": name, "region": {"$exists": True, "$ne": None, "$ne": ""}}},
                {"$group": {"_id": "$region", "count": {"$sum": 1}}},
                {"$sort": {"count": -1}},
                {"$limit": 1},
            ]
            result = list(mongo.db.hex_map_tiles.aggregate(pipeline))
            if result:
                region_id = region_id_map.get(result[0]["_id"])

        if region_id:
            mongo.db.nations.update_one({"name": name}, {"$set": {"region": region_id}})
            updated += 1
        else:
            skipped += 1

    return jsonify({"ok": True, "updated": updated, "skipped": skipped})


# ---------------------------------------------------------------------------
# Map change request (players and admins)
# ---------------------------------------------------------------------------

@hex_map_routes.route("/api/hex-map/request-change", methods=["POST"])
def request_hex_map_change():
    """Submit a set of tile edits as a pending change request."""
    if not g.user:
        return jsonify({"error": "You must be logged in."}), 401

    player = mongo.db.players.find_one({"id": g.user.get("id")})
    if not player:
        return jsonify({"error": "Player record not found."}), 401

    data = request.get_json() or {}
    tiles = data.get("tiles", {})
    reason = (data.get("reason") or "").strip() or None
    before_image_raw = data.get("before_image")
    after_image_raw = data.get("after_image")

    if not tiles:
        return jsonify({"error": "No tile changes provided."}), 400

    before_tiles = {}
    after_tiles = {}
    for coord_key, edit in tiles.items():
        before_tiles[coord_key] = edit.get("before") or {}
        after_tiles[coord_key] = edit.get("after") or {}

    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)

    # Insert without images first so we have the change_id for the S3 key
    change_doc = {
        "target_collection": "hex_map",
        "target": None,
        "time_requested": now,
        "last_modified_time": now,
        "requester": player["_id"],
        "change_type": "Update",
        "before_requested_data": {"tiles": before_tiles},
        "after_requested_data": {"tiles": after_tiles},
        "differential_data": {},
        "request_reason": reason,
        "status": "Pending",
    }
    result = mongo.db.changes.insert_one(change_doc)
    change_id = str(result.inserted_id)

    # Upload images to S3 and patch the change document with URLs
    image_updates = {}
    if before_image_raw:
        ok, val = compress_and_upload_image_to_s3(
            before_image_raw, f"map-changes/{change_id}/before.jpg"
        )
        image_updates["before_image"] = val if ok else None
    if after_image_raw:
        ok, val = compress_and_upload_image_to_s3(
            after_image_raw, f"map-changes/{change_id}/after.jpg"
        )
        image_updates["after_image"] = val if ok else None
    if image_updates:
        mongo.db.changes.update_one(
            {"_id": result.inserted_id}, {"$set": image_updates}
        )
    return jsonify({"ok": True, "change_id": str(result.inserted_id)})


@hex_map_routes.route("/api/hex-map/save-map-edits", methods=["POST"])
def save_hex_map_edits():
    """Batch-save tile edits directly (admin only). Writes an auto-approved change record."""
    if getattr(g, "edit_access_level", 0) < 10:
        return jsonify({"error": "Unauthorized"}), 403

    data = request.get_json() or {}
    tiles = data.get("tiles", {})
    reason = (data.get("reason") or "").strip() or None
    before_image_raw = data.get("before_image")
    after_image_raw = data.get("after_image")

    if not tiles:
        return jsonify({"ok": True})

    before_tiles = {}
    after_tiles = {}
    affected_nations = set()
    affected_route_owners = set()
    errors = []

    for coord_key, tile_entry in tiles.items():
        # tile_entry may be {before, after} (new format) or a plain tile dict (legacy).
        if isinstance(tile_entry, dict) and ("before" in tile_entry or "after" in tile_entry):
            tile_data = tile_entry.get("after") or {}
            client_before = tile_entry.get("before") or {}
        else:
            tile_data = tile_entry
            client_before = {}

        try:
            q, r = map(int, coord_key.split(","))
        except (ValueError, TypeError):
            continue

        allowed = {"terrain", "node", "city", "district", "wonder", "owner", "capital", "region", "portal", "route", "bandit_camp"}
        update = {k: v for k, v in tile_data.items() if k in allowed}
        if not update:
            continue
        update["q"] = q
        update["r"] = r

        existing = mongo.db.hex_map_tiles.find_one(
            {"q": {"$in": [q, float(q)]}, "r": {"$in": [r, float(r)]}}
        ) or {}

        # Enforce no_water_routes restriction
        if "route" in update and update["route"]:
            tile_terrain = update.get("terrain") or existing.get("terrain", "")
            route_owner = (update["route"] or {}).get("owner", "")
            if _is_water_terrain(tile_terrain) and _nation_blocks_water_routes(route_owner):
                errors.append(f"{coord_key}: {route_owner} cannot build routes on water terrain.")
                continue

        # Capture before state from DB (authoritative) or client fallback.
        before_tiles[coord_key] = {
            k: existing.get(k)
            for k in allowed
            if existing.get(k) is not None
        } if existing else client_before

        after_tiles[coord_key] = {k: v for k, v in update.items() if k in allowed}

        if existing.get("_id"):
            mongo.db.hex_map_tiles.update_one({"_id": existing["_id"]}, {"$set": update})
        else:
            mongo.db.hex_map_tiles.insert_one(update)

        for n in [existing.get("owner"), tile_data.get("owner")]:
            if n:
                affected_nations.add(n)

        if "route" in update:
            for n in [(existing.get("route") or {}).get("owner"), (tile_data.get("route") or {}).get("owner")]:
                if n:
                    affected_route_owners.add(n)

    for nation_name in affected_nations:
        pipeline = [
            {"$match": {"owner": nation_name, "terrain": {"$exists": True, "$ne": None}}},
            {"$group": {"_id": "$terrain", "count": {"$sum": 1}}},
        ]
        counts = {doc["_id"]: doc["count"] for doc in mongo.db.hex_map_tiles.aggregate(pipeline)}
        mongo.db.nations.update_one({"name": nation_name}, {"$set": {"territory_types": counts}})

    for nation_name in affected_route_owners:
        _resync_nation_routes(nation_name)

    # Write an auto-approved change record so the edit appears in the change log.
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    player = mongo.db.players.find_one({"id": g.user.get("id")}) if g.user else None
    global_modifiers = mongo.db.global_modifiers.find_one({"name": "global_modifiers"})
    session_number = global_modifiers.get("session_counter", 0) if global_modifiers else 0

    change_doc = {
        "target_collection": "hex_map",
        "target": None,
        "time_requested": now,
        "last_modified_time": now,
        "requester": player["_id"] if player else None,
        "change_type": "Update",
        "before_requested_data": {"tiles": before_tiles},
        "after_requested_data": {"tiles": after_tiles},
        "differential_data": {},
        "request_reason": reason,
        "status": "Approved",
        "time_implemented": now,
        "approver": player["_id"] if player else None,
        "session_number": session_number,
        "before_implemented_data": {"tiles": before_tiles},
        "after_implemented_data": {"tiles": after_tiles},
    }
    result = mongo.db.changes.insert_one(change_doc)
    change_id = str(result.inserted_id)

    # Upload images to S3 and patch the change document with URLs
    image_updates = {}
    if before_image_raw:
        ok, val = compress_and_upload_image_to_s3(
            before_image_raw, f"map-changes/{change_id}/before.jpg"
        )
        image_updates["before_image"] = val if ok else None
    if after_image_raw:
        ok, val = compress_and_upload_image_to_s3(
            after_image_raw, f"map-changes/{change_id}/after.jpg"
        )
        image_updates["after_image"] = val if ok else None
    if image_updates:
        mongo.db.changes.update_one(
            {"_id": result.inserted_id}, {"$set": image_updates}
        )

    if after_tiles:
        bump_tile_version()
    response = {"ok": True, "saved": len(after_tiles), "change_id": change_id}
    if errors:
        response["errors"] = errors
    return jsonify(response)


# ---------------------------------------------------------------------------
# Manual snapshot endpoint
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Visibility data for the hex map
# ---------------------------------------------------------------------------

@hex_map_routes.route("/api/hex-map/visibility")
def hex_map_visibility():
    from calculations.visibility import get_viewer_nations, compute_all_visibilities
    viewer_nations = get_viewer_nations(g.user)
    if not viewer_nations:
        return jsonify({})
    return jsonify(compute_all_visibilities(viewer_nations))


@hex_map_routes.route("/api/hex-map/admin-view-log", methods=["POST"])
def hex_map_admin_view_log():
    if not (g.user and getattr(g, "edit_access_level", 0) >= 10):
        return jsonify({"error": "Unauthorized"}), 403
    from datetime import datetime, timezone
    mongo.db.admin_visibility_logs.insert_one({
        "admin_id":       g.user.get("id"),
        "admin_username": g.user.get("name", "unknown"),
        "timestamp":      datetime.now(timezone.utc),
        "action":         "map_admin_view_enabled",
    })
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# S3 tile proxy — serves DZI tiles from our domain so the capture canvas
# stays same-origin and is never tainted (no crossOriginPolicy needed).
# ---------------------------------------------------------------------------

_S3_ALLOWED_PREFIX = "https://poa-website-static-assets.s3.us-east-1.amazonaws.com/"

@hex_map_routes.route("/api/hex-map/s3-proxy/manifest")
def s3_proxy_manifest():
    url = request.args.get("url", "")
    if not url.startswith(_S3_ALLOWED_PREFIX) or not url.endswith(".dzi"):
        return jsonify({"error": "Invalid URL"}), 400
    try:
        resp = http_req.get(url, timeout=10)
        return Response(resp.content, content_type="application/xml")
    except Exception as exc:
        return jsonify({"error": str(exc)}), 502

@hex_map_routes.route("/api/hex-map/s3-proxy/tile")
def s3_proxy_tile():
    url = request.args.get("url", "")
    if not url.startswith(_S3_ALLOWED_PREFIX):
        return jsonify({"error": "Invalid URL"}), 400
    try:
        resp = http_req.get(url, timeout=10)
        response = Response(resp.content,
                            content_type=resp.headers.get("Content-Type", "image/jpeg"))
        response.headers["Cache-Control"] = "public, max-age=3600"
        return response
    except Exception as exc:
        return jsonify({"error": str(exc)}), 502


# ---------------------------------------------------------------------------

@hex_map_routes.route("/api/hex-map/snapshot", methods=["POST"])
def take_snapshot():
    if getattr(g, "edit_access_level", 0) < 10:
        return jsonify({"error": "Unauthorized"}), 403
    gm = mongo.db.global_modifiers.find_one({"name": "global_modifiers"})
    session_num = gm.get("session_counter", 1) if gm else 1
    message = snapshot_current_map(session_num)
    return jsonify({"ok": True, "message": message})
