from flask import Blueprint, render_template, redirect, flash, g, request, jsonify, get_flashed_messages
from helpers.auth_helpers import admin_required
from helpers.data_helpers import get_data_on_category, get_data_on_item
from helpers.render_helpers import get_linked_objects
from helpers.change_helpers import (
    approve_change, deny_change, force_approve_change, rescind_change, revert_change,
    get_change_drift_conflicts, is_blank_value,
)
from helpers.ai_review_helpers import review_change
from app_core import category_data, mongo, app
from pymongo import DESCENDING, ASCENDING
from bson import ObjectId

# Add max and min functions to Jinja environment
app.jinja_env.globals.update(max=max, min=min)

change_routes = Blueprint("change_routes", __name__)


def _conflicts_under(drift_conflicts, key):
    """All drift-conflict entries (see get_change_drift_conflicts /
    helpers.change_helpers.describe_check_no_other_changes_conflicts) whose
    path is exactly `key` or nested/indexed under it — e.g. key="stockpiles"
    matches "stockpiles", "stockpiles.wood", and "stockpiles[id=...]", but
    not an unrelated sibling like "stockpiles_limit". Used by
    templates/macros/pagination.html to decide which field-change block to
    highlight, independent of how deep the actual conflicting unit is
    nested inside that top-level field."""
    if not drift_conflicts:
        return []
    return [
        c for c in drift_conflicts
        if c["path"] == key or c["path"].startswith(f"{key}.") or c["path"].startswith(f"{key}[")
    ]


def _district_label(item):
    """The name to show for a district in a list of changes, "Empty slot" for
    a district slot with nothing picked, or None if the item isn't a district
    (the lists of changes show every kind of item the same way)."""
    # Imported here so the change pages don't load the calculations module
    # before the app has finished setting up.
    from calculations.field_calculations import _resolve_def

    if not isinstance(item, dict) or item.get("name"):
        return None
    name = _resolve_def(item).get("display_name")
    if name:
        return name
    if "def_key" not in item:
        return None
    # A district whose definition has since been deleted still has its key.
    key = item.get("def_key") or item.get("type")
    return str(key).replace("_", " ").title() if key else "Empty slot"


app.jinja_env.globals.update(
    conflicts_under=_conflicts_under, is_blank_value=is_blank_value, district_label=_district_label,
)


# ---------------------------------------------------------------------------
# Visibility helpers — delegated to the unified module
# ---------------------------------------------------------------------------
from helpers.visibility_helpers import (
    is_change_visibility_bypassed  as _is_visibility_bypassed,
    build_nation_visibility_map    as _build_nation_visibility_map,
    apply_nation_visibility        as _apply_nation_visibility,
    log_visibility_bypass          as _log_visibility_bypass,
)

def _log_change_visibility_bypass():
    """Record an admin visibility bypass for the change log."""
    _log_visibility_bypass(
        page_url=request.url,
        nation_name="",
        source="changes",
        user=g.user,
    )

NOTHING_TICKED = "Nothing was ticked. Tick at least one part of the change first."


def _nothing_ticked():
    """True when the form had checkboxes but none were ticked. No `units` on
    its own means the whole change, which is right only for a change that has
    no checkboxes (an Add or Remove, or a map edit)."""
    return bool(request.form.getlist("units_shown")) and not request.form.getlist("units")


def _attach_drift_conflicts(changes):
    """Attach each change's current drift-conflict report (see
    get_change_drift_conflicts) under "_drift_conflicts", for a
    pending-changes list page to render inline right next to the affected
    field (templates/macros/pagination.html's render_changes_preview) —
    most approve/deny actions happen from these list pages, not the
    single-change page, so the warning needs to be visible here too."""
    for change in changes:
        change["_drift_conflicts"] = get_change_drift_conflicts(change)


def get_preview_references(schema, collections_to_preview):
    """Helper function to get preview references for all collections"""
    preview_overall_lookup_dict = {}
    
    for field, collection_name in collections_to_preview.items():
        if collection_name in category_data:
            preview_db = category_data[collection_name]["database"]
            preview_individual_lookup_dict = {}
            preview_data = list(preview_db.find({}, {"_id": 1, "name": 1}))
            for data in preview_data:
                preview_individual_lookup_dict[str(data["_id"])] = {
                    "name": data.get("name", "None"),
                    "link": f"/{collection_name}/item/{data.get('name', data.get('_id', '#'))}"
                }
            preview_overall_lookup_dict[field] = preview_individual_lookup_dict
            # Also add by collection name for direct lookups
            preview_overall_lookup_dict[collection_name] = preview_individual_lookup_dict
    
    return preview_overall_lookup_dict

@change_routes.route("/changes")
def change_list_redirect():
    # Redirect to pending changes by default
    return redirect("/changes/pending")

@change_routes.route("/changes/pending")
@change_routes.route("/changes/pending/page/<int:page>")
def pending_change_list(page=1):
    items_per_page = 10
    schema, db = get_data_on_category("changes")
    query_dict = {"_id": 1, "name": 1}
    collections_to_preview = {}
    target_schemas = {}

    # Get all target collection schemas
    for collection_name in category_data:
        target_schemas[collection_name] = category_data[collection_name]["schema"]

    # Add standard fields to query
    for preview_item in schema.get("preview", {}):
        query_dict[preview_item] = 1
        collection_names = schema.get("properties", {}).get(preview_item, {}).get("collections")
        if collection_names:
            for collection_name in collection_names:
                collections_to_preview[preview_item] = collection_name
    # Always include image fields (not in schema preview to keep schema clean)
    query_dict["before_image"] = 1
    query_dict["after_image"]  = 1

    # Count total documents for pagination
    pending_count = db.count_documents({"status": "Pending"})
    
    # Calculate pagination
    total_pages = (pending_count + items_per_page - 1) // items_per_page
    
    # Get paginated results
    skip = (page - 1) * items_per_page
    pending_changes = list(db.find({"status": "Pending"}, query_dict)
                          .sort([("last_modified_time", ASCENDING), ("time_requested", ASCENDING)])
                          .skip(skip).limit(items_per_page))

    # Add all collection types that appear in changes
    for change in pending_changes:
        if change["target_collection"] in category_data:
            collections_to_preview[change["target_collection"]] = change["target_collection"]
            
            # Add collections for linked fields in the target schema
            target_schema = target_schemas.get(change["target_collection"], {}).get("properties", {})
            for field_name, field_schema in target_schema.items():
                if field_schema.get("bsonType") == "linked_object" and field_schema.get("collections"):
                    for linked_collection in field_schema.get("collections", []):
                        collections_to_preview[linked_collection] = linked_collection

    # Get preview references for all collections
    preview_overall_lookup_dict = get_preview_references(schema, collections_to_preview)

    # Pending changes: admins, non-player admins/RP mods, and RP mods with
    # explicit bypass always get full visibility. Automatic and silent.
    visibility_bypassed = bool(
        (g.user and g.user.get("is_admin"))
        or getattr(g, "view_access_level", 0) >= 7
        or _is_visibility_bypassed()
    )
    visibility_map = None if visibility_bypassed else _build_nation_visibility_map()
    pending_changes = _apply_nation_visibility(pending_changes, visibility_map)
    _attach_drift_conflicts(pending_changes)

    return render_template(
        "pending_changes.html",
        title="Pending Changes",
        changes=pending_changes,
        schema=schema,
        preview_references=preview_overall_lookup_dict,
        target_schemas=target_schemas,
        current_page=page,
        total_pages=total_pages,
        total_count=pending_count,
        visibility_bypassed=visibility_bypassed,
    )

@change_routes.route("/changes/archived")
@change_routes.route("/changes/archived/page/<int:page>")
def archived_change_list(page=1):
    items_per_page = 10
    schema, db = get_data_on_category("changes")
    query_dict = {"_id": 1, "name": 1}
    collections_to_preview = {}
    target_schemas = {}

    # Get all target collection schemas
    for collection_name in category_data:
        target_schemas[collection_name] = category_data[collection_name]["schema"]

    # Add standard fields to query
    for preview_item in schema.get("preview", {}):
        query_dict[preview_item] = 1
        collection_names = schema.get("properties", {}).get(preview_item, {}).get("collections")
        if collection_names:
            for collection_name in collection_names:
                collections_to_preview[preview_item] = collection_name
    query_dict["before_image"] = 1
    query_dict["after_image"]  = 1

    # Count total documents for pagination
    archived_count = db.count_documents({"status": {"$ne": "Pending"}})
    
    # Calculate pagination
    total_pages = (archived_count + items_per_page - 1) // items_per_page
    
    # Get paginated results
    skip = (page - 1) * items_per_page
    archived_changes = list(
        db.find({"status": {"$ne": "Pending"}}, query_dict, allow_disk_use=True)
        .sort([("last_modified_time", DESCENDING), ("time_requested", DESCENDING)])
        .skip(skip).limit(items_per_page)
    )

    # Add all collection types that appear in changes
    for change in archived_changes:
        if change["target_collection"] in category_data:
            collections_to_preview[change["target_collection"]] = change["target_collection"]
            
            # Add collections for linked fields in the target schema
            target_schema = target_schemas.get(change["target_collection"], {}).get("properties", {})
            for field_name, field_schema in target_schema.items():
                if field_schema.get("bsonType") == "linked_object" and field_schema.get("collections"):
                    for linked_collection in field_schema.get("collections", []):
                        collections_to_preview[linked_collection] = linked_collection

    # Get preview references for all collections
    preview_overall_lookup_dict = get_preview_references(schema, collections_to_preview)

    # Archived changes: non-player admins auto-bypass silently; regular admins must
    # explicitly click "Bypass Visibility" (?bypass_visibility=1) which logs the action.
    explicit_bypass = _is_visibility_bypassed()
    auto_bypass = getattr(g, "is_non_player_admin", False) or getattr(g, "is_non_player_rp_mod", False)
    visibility_bypassed = explicit_bypass or auto_bypass
    if explicit_bypass and not auto_bypass:
        _log_change_visibility_bypass()
    visibility_map = None if visibility_bypassed else _build_nation_visibility_map()
    archived_changes = _apply_nation_visibility(archived_changes, visibility_map)

    return render_template(
        "archived_changes.html",
        title="Archived Changes",
        changes=archived_changes,
        schema=schema,
        preview_references=preview_overall_lookup_dict,
        target_schemas=target_schemas,
        current_page=page,
        total_pages=total_pages,
        total_count=archived_count,
        visibility_bypassed=visibility_bypassed,
    )

@change_routes.route("/changes/item/<item_ref>")
def change_item(item_ref):
    schema, db, item = get_data_on_item("changes", item_ref)
    target_schema = None
    if item["target_collection"] in category_data:
        target_schema = category_data[item["target_collection"]]["schema"]

    linked_objects = get_linked_objects(schema, item)

    if item["target_collection"] and item["target"]:
        obj = mongo.db[item["target_collection"]].find_one({"_id": item["target"]}, {"name": 1, "_id": 1})
        if obj:
            linked_objects["target"] = {
                "name": obj.get("name", obj["_id"]),
                "link": f"/{item['target_collection']}/item/{obj.get('name', obj['_id'])}"
            }
        else:
            linked_objects["target"] = {"name": item["target"]}

    drift_conflicts = get_change_drift_conflicts(item)

    return render_template(
        "change.html",
        title=item_ref,
        schema=schema,
        item=item,
        linked_objects=linked_objects,
        target_schema=target_schema,
        drift_conflicts=drift_conflicts,
    )

@change_routes.route("/changes/item/<item_ref>/request-ai-review", methods=["POST"])
@admin_required
def request_ai_review_route(item_ref):
    # Bypasses the worker's "ai_reviewed" gate (see
    # helpers/ai_review_helpers.py's _claim_next_change_for_review) — for
    # retrying after a Discord outage, or once more context has been
    # posted, without waiting on a query that, by design, won't
    # reconsider an already-reviewed change on its own.
    try:
        change_id = ObjectId(item_ref)
        change = mongo.db.changes.find_one({"_id": change_id})
        if change is None:
            flash("Change not found.", "error")
        else:
            result = review_change(change)
            if "skipped" in result:
                flash(f"AI review skipped: {result['skipped']}", "error")
            elif result.get("error"):
                flash(f"AI review failed: {result['error']}", "error")
            else:
                approved_paths = result.get("approved_paths", [])
                if approved_paths:
                    flash(f"AI review approved: {', '.join(approved_paths)}", "success")
                else:
                    flash("AI review completed — nothing was sufficiently explained to approve.", "success")
    except Exception as e:
        flash(f"Error requesting AI review: {e}", "error")
    return redirect(request.referrer or "/changes")


def _change_action_reply(item_ref):
    """What an approve or deny route returns. The pending lists send these in
    the background (static/js/change-actions.js) and get the change's status
    now, plus anything the moderator should know. A plain form submit goes back
    to the page it came from, with the messages flashed there."""
    if request.headers.get("X-Requested-With") != "fetch":
        return redirect(request.referrer or "/changes")

    # Take the messages, so they don't also appear on the next page loaded.
    errors = [message for category, message in get_flashed_messages(with_categories=True) if category == "error"]
    change = None
    if ObjectId.is_valid(item_ref):
        change = mongo.db.changes.find_one({"_id": ObjectId(item_ref)}, {"status": 1, "partial": 1})
    status = change.get("status") if change else None
    message = " ".join(errors)
    if not message and change and change.get("partial"):
        message = "The unticked parts are still pending. Refresh to see them."
    return jsonify({"status": status, "message": message})


@change_routes.route("/changes/item/<item_ref>/approve", methods=["POST"])
@admin_required
def approve_change_route(item_ref):
    # `units` (repeated form values, from render_changes_preview's
    # selectable checkboxes) are the subset of the change to approve now;
    # empty/absent approves the whole change at once — see
    # helpers/change_helpers.py's approve_change/_apply_selected_units.
    selected_paths = request.form.getlist("units") or None
    try:
        change_id = ObjectId(item_ref)
        # approve_change returns False (without raising) when it can't approve
        # — e.g. the target changed since the request was made, or a name
        # collision — and already flashes its own specific "error" message in
        # that case. Flashing "has been approved" unconditionally here would
        # show a false success message right alongside the real error.
        if _nothing_ticked():
            flash(NOTHING_TICKED, "error")
        elif approve_change(change_id, selected_paths=selected_paths):
            flash(f"Change #{item_ref} has been approved.", "success")
    except Exception as e:
        flash(f"Error approving change: {e}", "error")

    return _change_action_reply(item_ref)

@change_routes.route("/changes/item/<item_ref>/force-approve", methods=["POST"])
@admin_required
def force_approve_change_route(item_ref):
    selected_paths = request.form.getlist("units") or None
    try:
        change_id = ObjectId(item_ref)
        if _nothing_ticked():
            flash(NOTHING_TICKED, "error")
        elif force_approve_change(change_id, selected_paths=selected_paths):
            flash(f"Change #{item_ref} has been force-approved.", "success")
    except Exception as e:
        flash(f"Error force-approving change: {e}", "error")

    return redirect(request.referrer or "/changes")


@change_routes.route("/changes/item/<item_ref>/deny", methods=["POST"])
@admin_required
def deny_change_route(item_ref):
    selected_paths = request.form.getlist("units") or None
    try:
        change_id = ObjectId(item_ref)
        if _nothing_ticked():
            flash(NOTHING_TICKED, "error")
        elif deny_change(change_id, selected_paths=selected_paths):
            flash(f"Change #{item_ref} has been denied.", "success")
        else:
            flash("This change was already handled, so it wasn't denied.", "error")
    except Exception as e:
        flash(f"Error denying change: {e}", "error")

    return _change_action_reply(item_ref)

@change_routes.route("/changes/edit/<item_ref>")
def change_edit(item_ref):
    flash("No editing changes!")
    return redirect("/changes")

@change_routes.route("/changes/edit/<item_ref>/request")
def change_edit_request(item_ref):
    flash("No editing changes!")
    return redirect("/changes")

@change_routes.route("/changes/edit/<item_ref>/save")
def change_edit_save(item_ref):
    flash("No editing changes!")
    return redirect("/changes")

@change_routes.route("/changes/delete/<item_ref>")
def change_delete(item_ref):
    flash("No deleting changes!")
    return redirect("/changes")

@change_routes.route("/changes/delete/<item_ref>/request")
def change_delete_request(item_ref):
    flash("No deleting changes!")
    return redirect("/changes")

@change_routes.route("/changes/delete/<item_ref>/save")
def change_delete_save(item_ref):
    flash("No deleting changes!")
    return redirect("/changes")

@change_routes.route("/changes/clone/<item_ref>")
def change_clone(item_ref):
    flash("No copying changes!")
    return redirect("/changes")

@change_routes.route("/changes/clone/<item_ref>/request")
def change_clone_request(item_ref):
    flash("No copying changes!")
    return redirect("/changes")

@change_routes.route("/changes/clone/<item_ref>/save")
def change_clone_save(item_ref):
    flash("No copying changes!")
    return redirect("/changes")

@change_routes.route("/<data_type>/changes/pending")
@change_routes.route("/<data_type>/changes/pending/page/<int:page>")
def data_type_pending_changes(data_type, page=1):
    # Verify data_type exists
    if data_type not in category_data:
        flash(f"Unknown data type: {data_type}")
        return redirect("/changes/pending")
    
    items_per_page = 10
    schema, db = get_data_on_category("changes")
    query_dict = {"_id": 1, "name": 1}
    collections_to_preview = {}
    target_schemas = {}

    # Get all target collection schemas
    for collection_name in category_data:
        target_schemas[collection_name] = category_data[collection_name]["schema"]

    # Add standard fields to query
    for preview_item in schema.get("preview", {}):
        query_dict[preview_item] = 1
        collection_names = schema.get("properties", {}).get(preview_item, {}).get("collections")
        if collection_names:
            for collection_name in collection_names:
                collections_to_preview[preview_item] = collection_name
    query_dict["before_image"] = 1
    query_dict["after_image"]  = 1

    # Count total documents for pagination - filter by data_type
    pending_count = db.count_documents({"status": "Pending", "target_collection": data_type})
    
    # Calculate pagination
    total_pages = (pending_count + items_per_page - 1) // items_per_page
    
    # Get paginated results - filter by data_type
    skip = (page - 1) * items_per_page
    pending_changes = list(db.find(
        {"status": "Pending", "target_collection": data_type},
        query_dict,
        allow_disk_use=True,
    ).sort([("last_modified_time", ASCENDING), ("time_requested", ASCENDING)])
     .skip(skip).limit(items_per_page))

    # Add the data_type to collections_to_preview
    collections_to_preview[data_type] = data_type
    
    # Add collections for linked fields in the target schema
    target_schema = target_schemas.get(data_type, {}).get("properties", {})
    for field_name, field_schema in target_schema.items():
        if field_schema.get("bsonType") == "linked_object" and field_schema.get("collections"):
            for linked_collection in field_schema.get("collections", []):
                collections_to_preview[linked_collection] = linked_collection

    # Get preview references for all collections
    preview_overall_lookup_dict = get_preview_references(schema, collections_to_preview)

    visibility_bypassed = _is_visibility_bypassed()
    if visibility_bypassed:
        _log_change_visibility_bypass()
    visibility_map = _build_nation_visibility_map()
    pending_changes = _apply_nation_visibility(pending_changes, visibility_map)
    _attach_drift_conflicts(pending_changes)

    return render_template(
        "data_type_changes.html",
        title=f"Pending Changes for {category_data[data_type]['pluralName']}",
        changes=pending_changes,
        schema=schema,
        preview_references=preview_overall_lookup_dict,
        target_schemas=target_schemas,
        current_page=page,
        total_pages=total_pages,
        total_count=pending_count,
        data_type=data_type,
        change_type="pending",
        collection_name=category_data[data_type]['pluralName'],
        visibility_bypassed=visibility_bypassed,
    )

@change_routes.route("/<data_type>/changes/archived")
@change_routes.route("/<data_type>/changes/archived/page/<int:page>")
def data_type_archived_changes(data_type, page=1):
    # Verify data_type exists
    if data_type not in category_data:
        flash(f"Unknown data type: {data_type}")
        return redirect("/changes/archived")
    
    items_per_page = 10
    schema, db = get_data_on_category("changes")
    query_dict = {"_id": 1, "name": 1}
    collections_to_preview = {}
    target_schemas = {}

    # Get all target collection schemas
    for collection_name in category_data:
        target_schemas[collection_name] = category_data[collection_name]["schema"]

    # Add standard fields to query
    for preview_item in schema.get("preview", {}):
        query_dict[preview_item] = 1
        collection_names = schema.get("properties", {}).get(preview_item, {}).get("collections")
        if collection_names:
            for collection_name in collection_names:
                collections_to_preview[preview_item] = collection_name
    query_dict["before_image"] = 1
    query_dict["after_image"]  = 1

    # Count total documents for pagination - filter by data_type
    archived_count = db.count_documents({"status": {"$ne": "Pending"}, "target_collection": data_type})
    
    # Calculate pagination
    total_pages = (archived_count + items_per_page - 1) // items_per_page
    
    # Get paginated results - filter by data_type
    skip = (page - 1) * items_per_page
    archived_changes = list(
        db.find(
            {"status": {"$ne": "Pending"}, "target_collection": data_type},
            query_dict,
            allow_disk_use=True,
        ).sort([("last_modified_time", DESCENDING), ("time_requested", DESCENDING)])
         .skip(skip).limit(items_per_page)
    )

    # Add the data_type to collections_to_preview
    collections_to_preview[data_type] = data_type
    
    # Add collections for linked fields in the target schema
    target_schema = target_schemas.get(data_type, {}).get("properties", {})
    for field_name, field_schema in target_schema.items():
        if field_schema.get("bsonType") == "linked_object" and field_schema.get("collections"):
            for linked_collection in field_schema.get("collections", []):
                collections_to_preview[linked_collection] = linked_collection

    # Get preview references for all collections
    preview_overall_lookup_dict = get_preview_references(schema, collections_to_preview)

    visibility_bypassed = _is_visibility_bypassed()
    if visibility_bypassed:
        _log_change_visibility_bypass()
    visibility_map = _build_nation_visibility_map()
    archived_changes = _apply_nation_visibility(archived_changes, visibility_map)

    return render_template(
        "data_type_changes.html",
        title=f"Archived Changes for {category_data[data_type]['pluralName']}",
        changes=archived_changes,
        schema=schema,
        preview_references=preview_overall_lookup_dict,
        target_schemas=target_schemas,
        current_page=page,
        total_pages=total_pages,
        total_count=archived_count,
        data_type=data_type,
        change_type="archived",
        collection_name=category_data[data_type]['pluralName'],
        visibility_bypassed=visibility_bypassed,
    )

@change_routes.route("/<data_type>/item/<item_ref>/changes/pending")
@change_routes.route("/<data_type>/item/<item_ref>/changes/pending/page/<int:page>")
def item_pending_changes(data_type, item_ref, page=1):
    # Verify data_type exists
    if data_type not in category_data:
        flash(f"Unknown data type: {data_type}")
        return redirect("/changes/pending")
    
    # Get the item to find its ID
    _, _, item = get_data_on_item(data_type, item_ref)
    item_id = item["_id"]
    
    items_per_page = 10
    schema, db = get_data_on_category("changes")
    query_dict = {"_id": 1, "name": 1}
    collections_to_preview = {}
    target_schemas = {}

    # Get all target collection schemas
    for collection_name in category_data:
        target_schemas[collection_name] = category_data[collection_name]["schema"]

    # Add standard fields to query
    for preview_item in schema.get("preview", {}):
        query_dict[preview_item] = 1
        collection_names = schema.get("properties", {}).get(preview_item, {}).get("collections")
        if collection_names:
            for collection_name in collection_names:
                collections_to_preview[preview_item] = collection_name

    # Accept both ObjectId and string forms — restore may leave target as either.
    target_query = {"$in": [item_id, str(item_id)]}

    # Count total documents for pagination - filter by data_type and item_id
    pending_count = db.count_documents({
        "status": "Pending",
        "target_collection": data_type,
        "target": target_query
    })

    # Calculate pagination
    total_pages = (pending_count + items_per_page - 1) // items_per_page

    # Get paginated results - filter by data_type and item_id
    skip = (page - 1) * items_per_page
    pending_changes = list(db.find(
        {
            "status": "Pending",
            "target_collection": data_type,
            "target": target_query
        },
        query_dict
    ).sort([("last_modified_time", ASCENDING), ("time_requested", ASCENDING)])
     .skip(skip).limit(items_per_page))

    # Add the data_type to collections_to_preview
    collections_to_preview[data_type] = data_type
    
    # Add collections for linked fields in the target schema
    target_schema = target_schemas.get(data_type, {}).get("properties", {})
    for field_name, field_schema in target_schema.items():
        if field_schema.get("bsonType") == "linked_object" and field_schema.get("collections"):
            for linked_collection in field_schema.get("collections", []):
                collections_to_preview[linked_collection] = linked_collection

    # Get preview references for all collections
    preview_overall_lookup_dict = get_preview_references(schema, collections_to_preview)

    explicit_bypass = _is_visibility_bypassed()
    auto_bypass = getattr(g, "is_non_player_admin", False) or getattr(g, "is_non_player_rp_mod", False)
    visibility_bypassed = explicit_bypass or auto_bypass
    if explicit_bypass and not auto_bypass:
        _log_change_visibility_bypass()
    visibility_map = None if visibility_bypassed else _build_nation_visibility_map()
    pending_changes = _apply_nation_visibility(pending_changes, visibility_map)
    _attach_drift_conflicts(pending_changes)

    return render_template(
        "item_changes.html",
        title=f"Pending Changes for {item_ref}",
        changes=pending_changes,
        schema=schema,
        preview_references=preview_overall_lookup_dict,
        target_schemas=target_schemas,
        current_page=page,
        total_pages=total_pages,
        total_count=pending_count,
        data_type=data_type,
        item_ref=item_ref,
        change_type="pending",
        collection_name=category_data[data_type]['singularName'],
        visibility_bypassed=visibility_bypassed,
    )

@change_routes.route("/<data_type>/item/<item_ref>/changes/archived")
@change_routes.route("/<data_type>/item/<item_ref>/changes/archived/page/<int:page>")
def item_archived_changes(data_type, item_ref, page=1):
    # Verify data_type exists
    if data_type not in category_data:
        flash(f"Unknown data type: {data_type}")
        return redirect("/changes/archived")
    
    # Get the item to find its ID
    _, _, item = get_data_on_item(data_type, item_ref)
    item_id = item["_id"]
    
    items_per_page = 10
    schema, db = get_data_on_category("changes")
    query_dict = {"_id": 1, "name": 1}
    collections_to_preview = {}
    target_schemas = {}

    # Get all target collection schemas
    for collection_name in category_data:
        target_schemas[collection_name] = category_data[collection_name]["schema"]

    # Add standard fields to query
    for preview_item in schema.get("preview", {}):
        query_dict[preview_item] = 1
        collection_names = schema.get("properties", {}).get(preview_item, {}).get("collections")
        if collection_names:
            for collection_name in collection_names:
                collections_to_preview[preview_item] = collection_name

    # Accept both ObjectId and string forms — restore may leave target as either.
    target_query = {"$in": [item_id, str(item_id)]}

    # Count total documents for pagination - filter by data_type and item_id
    archived_count = db.count_documents({
        "status": {"$ne": "Pending"},
        "target_collection": data_type,
        "target": target_query
    })

    # Calculate pagination
    total_pages = (archived_count + items_per_page - 1) // items_per_page

    # Get paginated results - filter by data_type and item_id
    skip = (page - 1) * items_per_page
    archived_changes = list(db.find(
        {
            "status": {"$ne": "Pending"},
            "target_collection": data_type,
            "target": target_query
        },
        query_dict,
        allow_disk_use=True,
    ).sort([("last_modified_time", DESCENDING), ("time_requested", DESCENDING)])
     .skip(skip).limit(items_per_page))

    # Add the data_type to collections_to_preview
    collections_to_preview[data_type] = data_type
    
    # Add collections for linked fields in the target schema
    target_schema = target_schemas.get(data_type, {}).get("properties", {})
    for field_name, field_schema in target_schema.items():
        if field_schema.get("bsonType") == "linked_object" and field_schema.get("collections"):
            for linked_collection in field_schema.get("collections", []):
                collections_to_preview[linked_collection] = linked_collection

    # Get preview references for all collections
    preview_overall_lookup_dict = get_preview_references(schema, collections_to_preview)

    explicit_bypass = _is_visibility_bypassed()
    auto_bypass = getattr(g, "is_non_player_admin", False) or getattr(g, "is_non_player_rp_mod", False)
    visibility_bypassed = explicit_bypass or auto_bypass
    if explicit_bypass and not auto_bypass:
        _log_change_visibility_bypass()
    visibility_map = None if visibility_bypassed else _build_nation_visibility_map()
    archived_changes = _apply_nation_visibility(archived_changes, visibility_map)

    return render_template(
        "item_changes.html",
        title=f"Archived Changes for {item_ref}",
        changes=archived_changes,
        schema=schema,
        preview_references=preview_overall_lookup_dict,
        target_schemas=target_schemas,
        current_page=page,
        total_pages=total_pages,
        total_count=archived_count,
        data_type=data_type,
        item_ref=item_ref,
        change_type="archived",
        collection_name=category_data[data_type]['singularName'],
        visibility_bypassed=visibility_bypassed,
    )


# ── My Changes ───────────────────────────────────────────────────────────────

@change_routes.route("/my_changes")
@change_routes.route("/my_changes/page/<int:page>")
def my_changes(page=1):
    if not g.user:
        flash("You must be logged in to view your changes.")
        return redirect("/")

    player = mongo.db.players.find_one({"id": g.user.get("id")})
    if not player:
        flash("Could not find your player record.")
        return redirect("/")

    items_per_page = 20
    query = {"requester": player["_id"], "status": "Pending"}
    total_count = mongo.db.changes.count_documents(query)
    total_pages = max(1, (total_count + items_per_page - 1) // items_per_page)
    page = max(1, min(page, total_pages))
    skip = (page - 1) * items_per_page

    changes = list(
        mongo.db.changes.find(query)
        .sort("time_requested", ASCENDING)
        .skip(skip).limit(items_per_page)
    )

    # Build preview references so target names resolve to links
    target_schemas = {name: data["schema"] for name, data in category_data.items()}
    collections_to_preview = {}
    for change in changes:
        col = change.get("target_collection", "")
        if col in category_data:
            collections_to_preview[col] = col

            # Add collections for linked fields in the target schema, so
            # linked_object diffs (e.g. a pop's culture/race/religion) can
            # resolve names instead of falling back to "None".
            target_schema = target_schemas.get(col, {}).get("properties", {})
            for field_name, field_schema in target_schema.items():
                if field_schema.get("bsonType") == "linked_object" and field_schema.get("collections"):
                    for linked_collection in field_schema.get("collections", []):
                        collections_to_preview[linked_collection] = linked_collection
    preview_references = get_preview_references(
        category_data.get("changes", {}).get("schema", {}),
        collections_to_preview
    )

    return render_template(
        "my_changes.html",
        title="My Pending Changes",
        changes=changes,
        target_schemas=target_schemas,
        preview_references=preview_references,
        current_page=page,
        total_pages=total_pages,
        total_count=total_count,
    )


@change_routes.route("/changes/item/<item_ref>/revert", methods=["POST"])
@admin_required
def revert_change_route(item_ref):
    selected_paths = request.form.getlist("units") or None
    try:
        change_id = ObjectId(item_ref)
        if _nothing_ticked():
            flash(NOTHING_TICKED, "error")
        elif revert_change(change_id, selected_paths=selected_paths):
            flash(f"Change #{item_ref} has been reverted.", "success")
    except Exception as e:
        flash(f"Error reverting change: {e}", "error")
    return redirect(request.referrer or "/changes/archived")


@change_routes.route("/changes/item/<item_ref>/rescind", methods=["POST"])
def rescind_change_route(item_ref):
    if not g.user:
        flash("You must be logged in.", "error")
        return redirect("/")
    try:
        change_id = ObjectId(item_ref)
        if rescind_change(change_id):
            flash(f"Change has been rescinded.", "success")
    except Exception as e:
        flash(f"Error rescinding change: {e}", "error")
    return redirect(request.referrer or "/my_changes")
