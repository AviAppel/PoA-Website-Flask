from copy import deepcopy
from bson import ObjectId
from flask import Blueprint, request, jsonify, g
from app_core import category_data, mongo
from helpers.auth_helpers import api_key_required
from helpers.change_helpers import request_change

api_routes = Blueprint('api_routes', __name__)


@api_routes.route('/api/hello', methods=['POST'])
@api_key_required
def hello():
    """Minimal connectivity check for external integrations (e.g. the Discord bot)."""
    data = request.get_json(silent=True) or {}
    if data.get('message') != 'Hello':
        return jsonify({'error': 'Expected {"message": "Hello"}'}), 400
    return jsonify({'message': 'World'})


# data_types whose item names /api/names/<data_type> will list. Only types
# whose names are public (visibility tier 0) everywhere on the site — the
# Discord bot uses these for autocomplete when building change requests.
_NAME_LIST_DATA_TYPES = {'artifacts', 'characters', 'regions'}


@api_routes.route('/api/names/<data_type>', methods=['GET'])
@api_key_required
def list_names(data_type):
    """Sorted names of every item of a data_type, for autocomplete in
    external integrations: {"names": ["...", ...]}. Names only — no other
    fields, so nothing above visibility tier 0 is exposed."""
    if data_type not in _NAME_LIST_DATA_TYPES:
        return jsonify({'error': f'Names are not available for data_type {data_type!r}'}), 404
    db = category_data[data_type]['database']
    names = sorted({doc['name'] for doc in db.find({}, {'name': 1, '_id': 0}) if doc.get('name')})
    return jsonify({'names': names})


def _linked_object_literals(field, field_schema):
    """Plain-text values a linked_object field accepts besides a linked item,
    mirroring the options the site's edit form offers for it
    (forms.py populate_select_field): the schema's default_options, plus
    "Lost in <region>" for an artifact's owner."""
    literals = set(field_schema.get('default_options', []))
    if field == 'owner':
        for region in category_data['regions']['database'].find({}, {'name': 1}):
            if region.get('name'):
                literals.add('Lost in ' + region['name'])
    return literals


def _resolve_linked_object(field, field_schema, value):
    """Turn a value for a linked_object field into what the site stores for
    it. Accepts the linked item's exact name (stored as its id string, the
    same as the edit form submits), an existing linked item's id, or one of
    the field's plain-text options (see _linked_object_literals).

    Returns (stored_value, None) or (None, (error_message, status_code))."""
    if not isinstance(value, str) or not value.strip():
        return None, (f'{field} must be a non-empty string', 400)
    value = value.strip()

    if value in _linked_object_literals(field, field_schema):
        return value, None

    collections = field_schema.get('collections', [])
    if ObjectId.is_valid(value):
        for collection in collections:
            if category_data[collection]['database'].find_one({'_id': ObjectId(value)}, {'_id': 1}):
                return value, None

    matches = []
    for collection in collections:
        matches += list(category_data[collection]['database'].find({'name': value}, {'_id': 1}))
    if not matches:
        return None, (f'No {" or ".join(collections)} item named {value!r} for {field}', 404)
    if len(matches) > 1:
        return None, (f'{len(matches)} items are named {value!r}; {field} is ambiguous', 400)
    return str(matches[0]['_id']), None


# data_types that don't behave like a normal named item and can't be safely
# targeted by this endpoint: hex_map uses a per-tile diff format instead of
# name lookup, and requesting a change against "changes" itself is nonsensical.
_DISALLOWED_DATA_TYPES = {'hex_map', 'changes'}


@api_routes.route('/api/change-request', methods=['POST'])
@api_key_required
def create_change_request():
    """Submit a change request against an existing named item, as if it had
    been edited through the item's own edit form. Always creates a Pending
    request — nothing is applied until a moderator approves it, exactly like
    a normal player-submitted edit.

    Expected JSON body:
      {
        "user": "<discord id, matches players.id>",
        "data_type": "nations",              // any key in app_core.category_data
        "name": "Some Nation",               // looked up by exact name
        "new_data": {"field": "new value"},  // partial patch — only these fields change
        "reason": "optional; defaults if omitted"
      }

    Linked fields (bsonType "linked_object", e.g. an artifact's "owner")
    take the linked item's exact name, e.g. {"owner": "Some Character"};
    it's stored as that item's id, the same as the edit form does.
    """
    payload = request.get_json(silent=True) or {}
    user_id = payload.get('user')
    data_type = payload.get('data_type')
    name = payload.get('name')
    new_data = payload.get('new_data')
    reason = payload.get('reason') or 'Submitted via Discord bot'

    if not user_id or not data_type or not name or not isinstance(new_data, dict):
        return jsonify({
            'error': 'Required fields: user (string), data_type (string), '
                     'name (string), new_data (object)'
        }), 400

    if data_type not in category_data or data_type in _DISALLOWED_DATA_TYPES:
        return jsonify({'error': f'Invalid data_type: {data_type!r}'}), 400

    player = mongo.db.players.find_one({'id': str(user_id)})
    if not player:
        return jsonify({'error': f'No player found for user {user_id!r}'}), 404

    db = category_data[data_type]['database']
    item = db.find_one({'name': name})
    if not item:
        return jsonify({'error': f'No {data_type} item named {name!r}'}), 404

    # Only fields the item's own edit form would actually submit are eligible.
    # The raw document also carries calculated/derived bookkeeping that isn't
    # in the schema at all (breakdowns, district_details, unit stat_breakdowns,
    # ...) or is marked "calculated": true — including that verbatim would
    # make request_change's diffing treat its unstable internal IDs as real
    # changes, burying the actual edit in thousands of lines of noise.
    schema = category_data[data_type].get('schema', {})
    editable_fields = {
        field for field, field_schema in schema.get('properties', {}).items()
        if isinstance(field_schema, dict) and not field_schema.get('calculated', False)
    }

    unknown_fields = set(new_data.keys()) - editable_fields
    if unknown_fields:
        return jsonify({
            'error': f'new_data includes fields that are not directly editable: {sorted(unknown_fields)}'
        }), 400

    # Linked fields (e.g. an artifact's owner) store the linked item's id, so
    # accept a name here and translate it, rather than storing the name
    # verbatim and breaking the link.
    new_data = dict(new_data)
    for field, value in new_data.items():
        field_schema = schema['properties'][field]
        if field_schema.get('bsonType') == 'linked_object' and field_schema.get('collections'):
            stored, error = _resolve_linked_object(field, field_schema, value)
            if error:
                return jsonify({'error': error[0]}), error[1]
            new_data[field] = stored

    before_data = {k: v for k, v in item.items() if k in editable_fields}
    after_data = deepcopy(before_data)
    after_data.update(new_data)

    # request_change reads the requester off g.user (normally populated by the
    # Discord OAuth session) — set it for just this request so the existing,
    # already-tested change-request logic (diffing, ID reconciliation, etc.)
    # can be reused as-is instead of duplicated here.
    previous_g_user = getattr(g, 'user', None)
    g.user = {'id': str(user_id)}
    try:
        change_id = request_change(data_type, item['_id'], 'Update', before_data, after_data, reason)
    finally:
        g.user = previous_g_user

    if not change_id:
        return jsonify({'error': 'Failed to create change request'}), 500

    return jsonify({'change_id': str(change_id), 'status': 'Pending'}), 201


# data_types /api/create-request can request new items of. Kept to an
# explicit allowlist so each type's creation path is considered on its own.
_CREATE_DATA_TYPES = {'artifacts'}


@api_routes.route('/api/create-request', methods=['POST'])
@api_key_required
def create_item_request():
    """Submit a request to create a new item, as if it had been filled in
    on the item type's own "new" form. Always creates a Pending request —
    nothing is created until a moderator approves it, exactly like a
    normal player-submitted creation.

    Expected JSON body:
      {
        "user": "<discord id, matches players.id>",
        "data_type": "artifacts",            // see _CREATE_DATA_TYPES
        "new_data": {"name": "...", ...},    // the new item's fields
        "reason": "optional; defaults if omitted"
      }

    Fields must be ones the new form would submit (not calculated). The
    schema's required fields must be present and non-empty, enum fields
    must hold one of their values, and the name must be unique, the same
    checks the new form makes. Linked fields take a name, as in
    /api/change-request. Omitted fields take their schema default
    (booleans default to false, as an unticked checkbox would).
    """
    payload = request.get_json(silent=True) or {}
    user_id = payload.get('user')
    data_type = payload.get('data_type')
    new_data = payload.get('new_data')
    reason = payload.get('reason') or 'Submitted via Discord bot'

    if not user_id or not data_type or not isinstance(new_data, dict):
        return jsonify({
            'error': 'Required fields: user (string), data_type (string), new_data (object)'
        }), 400

    if data_type not in _CREATE_DATA_TYPES or data_type not in category_data:
        return jsonify({'error': f'Creating {data_type!r} items is not supported'}), 400

    player = mongo.db.players.find_one({'id': str(user_id)})
    if not player:
        return jsonify({'error': f'No player found for user {user_id!r}'}), 404

    db = category_data[data_type]['database']
    schema = category_data[data_type].get('schema', {})
    properties = schema.get('properties', {})
    editable_fields = {
        field for field, field_schema in properties.items()
        if isinstance(field_schema, dict) and not field_schema.get('calculated', False)
    }

    unknown_fields = set(new_data.keys()) - editable_fields
    if unknown_fields:
        return jsonify({
            'error': f'new_data includes fields that are not directly editable: {sorted(unknown_fields)}'
        }), 400

    new_data = dict(new_data)
    if isinstance(new_data.get('name'), str):
        new_data['name'] = new_data['name'].strip()

    missing = [
        field for field in schema.get('required', [])
        if new_data.get(field) in (None, '') or (isinstance(new_data.get(field), str) and not new_data[field].strip())
    ]
    if missing:
        return jsonify({'error': f'Missing required fields: {missing}'}), 400

    for field, value in new_data.items():
        field_schema = properties[field]
        if field_schema.get('bsonType') == 'enum' and value not in field_schema.get('enum', []):
            return jsonify({
                'error': f'{field} must be one of {field_schema.get("enum", [])}, not {value!r}'
            }), 400

    if 'name' in new_data and db.find_one({'name': new_data['name']}, {'_id': 1}):
        singular = category_data[data_type].get('singularName', data_type)
        return jsonify({'error': f'{singular} named {new_data["name"]!r} already exists'}), 409

    # Same name-to-id translation as /api/change-request.
    for field, value in list(new_data.items()):
        field_schema = properties[field]
        if field_schema.get('bsonType') == 'linked_object' and field_schema.get('collections'):
            stored, error = _resolve_linked_object(field, field_schema, value)
            if error:
                return jsonify({'error': error[0]}), error[1]
            new_data[field] = stored

    after_data = {}
    for field in editable_fields:
        if field in new_data:
            after_data[field] = new_data[field]
        elif 'default' in properties[field]:
            after_data[field] = deepcopy(properties[field]['default'])
        elif properties[field].get('bsonType') == 'boolean':
            after_data[field] = False

    # request_change reads the requester off g.user — see create_change_request.
    previous_g_user = getattr(g, 'user', None)
    g.user = {'id': str(user_id)}
    try:
        change_id = request_change(data_type, None, 'Add', {}, after_data, reason)
    finally:
        g.user = previous_g_user

    if not change_id:
        return jsonify({'error': 'Failed to create change request'}), 500

    return jsonify({'change_id': str(change_id), 'status': 'Pending'}), 201
