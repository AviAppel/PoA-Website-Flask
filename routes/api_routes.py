import math
import uuid
from contextlib import contextmanager
from copy import deepcopy
from bson import ObjectId
from flask import Blueprint, request, jsonify, g
from app_core import category_data, json_data, mongo
from calculations.field_calculations import build_cost, check_district_requirements
from helpers.tech_helpers import whole_tech_cost
from helpers.auth_helpers import api_key_required
from helpers.change_helpers import request_change
from helpers.election_helpers import roll_election_candidates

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
_NAME_LIST_DATA_TYPES = {'artifacts', 'characters', 'merchants', 'regions'}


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


# ---------------------------------------------------------------------------
# Trading: market offers and trade routes
# ---------------------------------------------------------------------------

@contextmanager
def _acting_as(user_id):
    """Run the shared website logic as the given Discord user. It reads the
    requester off g.user (normally set by the Discord OAuth session), so set
    it for just this block. Never marked as admin, so the bot can't use a
    moderator's rights."""
    previous_g_user = getattr(g, 'user', None)
    g.user = {'id': str(user_id)}
    try:
        yield
    finally:
        g.user = previous_g_user


def _trade_resources():
    """[{key, name}] of everything a trade route can carry — the same list
    the website's propose form offers."""
    resources = [
        {'key': r['key'], 'name': r['name']}
        for group in ('general_resources', 'unique_resources', 'luxury_resources')
        for r in json_data.get(group, [])
        if r['key'] != 'research'
    ]
    resources.append({'key': 'money', 'name': 'Money'})
    return sorted(resources, key=lambda r: r['name'])


def _player_nation_names(player):
    """Names of the nations a player rules: by a ruling character, or by
    being listed on the nation — the same two paths trade route permission
    checks use."""
    player_id = str(player['_id'])
    nation_ids = {
        c.get('ruling_nation_org')
        for c in mongo.db.characters.find(
            {'player': player_id, 'ruling_nation_org': {'$nin': [None, '']}},
            {'ruling_nation_org': 1},
        )
    }
    object_ids = [ObjectId(n) for n in nation_ids if n and ObjectId.is_valid(n)]
    names = {
        n['name']
        for n in mongo.db.nations.find(
            {'$or': [{'players': player_id}, {'_id': {'$in': object_ids}}]},
            {'name': 1},
        )
        if n.get('name')
    }
    return sorted(names)


def _player_merchant_names(player):
    """Names of the merchant companies a player runs, through a character
    whose ruling_nation_org is the company — the ownership rule
    is_item_owner (and so trade route permission checks) uses."""
    player_id = str(player['_id'])
    org_ids = [
        c.get('ruling_nation_org')
        for c in mongo.db.characters.find(
            {'player': player_id, 'ruling_nation_org': {'$nin': [None, '']}},
            {'ruling_nation_org': 1},
        )
    ]
    object_ids = [ObjectId(str(o)) for o in org_ids if o and ObjectId.is_valid(str(o))]
    names = {
        m['name']
        for m in mongo.db.merchants.find({'_id': {'$in': object_ids}}, {'name': 1})
        if m.get('name')
    }
    return sorted(names)


def _route_summary(route):
    return {
        'id': str(route['_id']),
        'proposer': route.get('nation_a'),
        'proposer_type': route.get('nation_a_type') or 'nation',
        'partner': route.get('nation_b'),
        'partner_type': route.get('nation_b_type') or 'nation',
        'proposer_sends': route.get('resources_a_to_b', []),
        'partner_sends': route.get('resources_b_to_a', []),
        'duration_ticks': route.get('duration_ticks'),
        'note': route.get('proposal_note'),
    }


def _json_result(result):
    body = {k: v for k, v in result.items() if k in ('ok', 'message', 'route_id', 'change_id')}
    if not result['ok']:
        body['error'] = result['message']
    return jsonify(body), result['status']


@api_routes.route('/api/trade-resources', methods=['GET'])
@api_key_required
def list_trade_resources():
    """{"resources": [{"key", "name"}]}: what a trade route can carry."""
    return jsonify({'resources': _trade_resources()})


@api_routes.route('/api/market-offers', methods=['GET'])
@api_key_required
def list_market_offers():
    """{"offers": [...]}: every open market offer (a nation's resource
    desire with quantity left), as listed on the markets' pages. Each has
    nation, resource (key), resource_name, trade_type, price and quantity."""
    names = {r['key']: r['name'] for r in _trade_resources()}
    offers = []
    for nation in mongo.db.nations.find(
        {'resource_desires.0': {'$exists': True}}, {'name': 1, 'resource_desires': 1}
    ):
        for desire in nation.get('resource_desires') or []:
            if (desire.get('quantity') or 0) > 0:
                resource = desire.get('resource', '')
                offers.append({
                    'nation': nation.get('name'),
                    'resource': resource,
                    'resource_name': names.get(resource, resource),
                    'trade_type': desire.get('trade_type'),
                    'price': desire.get('price', 0),
                    'quantity': desire.get('quantity', 0),
                })
    offers.sort(key=lambda o: (o['resource_name'], o['price'], o['nation'] or ''))
    return jsonify({'offers': offers})


@api_routes.route('/api/market-trade', methods=['POST'])
@api_key_required
def create_market_trade_request():
    """Request to fill a nation's market offer, like "Request Trade" on a
    market's page: files a Pending change to that nation, for a moderator
    to approve.

    Expected JSON body:
      {"user": "<discord id>", "nation": "<offering nation>",
       "resource": "<key>", "trade_type": "...", "price": 200,
       "quantity": 3, "reason": "optional"}
    resource, trade_type and price identify the offer, as listed by
    /api/market-offers.
    """
    payload = request.get_json(silent=True) or {}
    user_id = payload.get('user')
    nation_name = payload.get('nation')
    resource = payload.get('resource')
    trade_type = payload.get('trade_type')
    price = payload.get('price')
    quantity = payload.get('quantity')
    reason = payload.get('reason') or 'Submitted via Discord bot'

    if not user_id or not nation_name or not resource or not trade_type:
        return jsonify({'error': 'Required fields: user, nation, resource, trade_type, price, quantity'}), 400
    if isinstance(price, bool) or not isinstance(price, int) or isinstance(quantity, bool) or not isinstance(quantity, int):
        return jsonify({'error': 'price and quantity must be whole numbers'}), 400
    if quantity <= 0:
        return jsonify({'error': 'quantity must be at least 1'}), 400

    if not mongo.db.players.find_one({'id': str(user_id)}):
        return jsonify({'error': f'No player found for user {user_id!r}'}), 404
    nation = mongo.db.nations.find_one({'name': nation_name})
    if not nation:
        return jsonify({'error': f'No nation named {nation_name!r}'}), 404

    from routes.data_item_routes import fulfil_market_desire
    before_data, after_data, fulfilled = fulfil_market_desire(nation, resource, trade_type, price, quantity)
    if fulfilled is None:
        return jsonify({'error': f'{nation_name} has no such offer open'}), 404
    if fulfilled == 0:
        return jsonify({
            'error': 'Trade could not be fulfilled — the nation lacks the stock or funds to complete it.'
        }), 409

    with _acting_as(user_id):
        change_id = request_change(
            'nations', nation['_id'], 'Update', before_data, after_data,
            f'Trade request: {trade_type} {quantity} {resource} at {price} gold each. {reason}',
        )
    if not change_id:
        return jsonify({'error': 'Failed to create change request'}), 500
    return jsonify({'change_id': str(change_id), 'status': 'Pending', 'quantity': fulfilled}), 201


@api_routes.route('/api/trade-routes/for-user/<user_id>', methods=['GET'])
@api_key_required
def trade_routes_for_user(user_id):
    """{"nations": [...], "merchants": [...], "pending": [...], "slots": {...}}:
    the nations this Discord user rules, the merchant companies they run, the
    trade routes waiting for one of those to accept or reject, and each
    ruled nation's remaining export/import slots this session:
    {"<nation>": {"export": 2, "import": 1}} (None if not calculated yet).
    Remaining slots are visible to a nation's own players on its page."""
    player = mongo.db.players.find_one({'id': str(user_id)})
    if not player:
        return jsonify({'error': f'No player found for user {user_id!r}'}), 404
    nations = _player_nation_names(player)
    merchants = _player_merchant_names(player)
    pending = [
        _route_summary(r)
        for r in mongo.db.trade_routes.find({
            'status': 'pending',
            '$or': [
                {'nation_b': {'$in': nations}, 'nation_b_type': {'$in': [None, 'nation']}},
                {'nation_b': {'$in': merchants}, 'nation_b_type': 'merchant'},
            ],
        })
    ]
    slots = {
        n['name']: {
            'export': n.get('remaining_export_slots'),
            'import': n.get('remaining_import_slots'),
        }
        for n in mongo.db.nations.find(
            {'name': {'$in': nations}},
            {'name': 1, 'remaining_export_slots': 1, 'remaining_import_slots': 1},
        )
    }
    return jsonify({'nations': nations, 'merchants': merchants, 'pending': pending, 'slots': slots})


def _parse_route_resources(entries, valid_keys, side):
    if entries is None:
        return [], None
    if not isinstance(entries, list):
        return None, f'{side} must be a list of {{"resource", "quantity"}}'
    parsed = []
    for entry in entries:
        if not isinstance(entry, dict):
            return None, f'{side} must be a list of {{"resource", "quantity"}}'
        resource, quantity = entry.get('resource'), entry.get('quantity')
        if resource not in valid_keys:
            return None, f'{resource!r} is not a tradeable resource'
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            return None, f'Quantity of {resource} must be a whole number of at least 1'
        parsed.append({'resource': resource, 'quantity': quantity})
    return parsed, None


@api_routes.route('/api/trade-routes/propose', methods=['POST'])
@api_key_required
def propose_trade_route_api():
    """Propose a trade route between nations and/or merchant companies, like
    the propose form on a nation's or merchant's page, with the same
    checks: the user must rule the proposing nation or run the proposing
    company, the parties must be connected by road, and the proposer needs
    the export/import slots. Goes to the partner to accept, or to a
    moderator if either party is AI.

    Expected JSON body:
      {"user": "<discord id>", "proposer": "<nation>", "partner": "<nation>",
       "proposer_sends": [{"resource": "<key>", "quantity": 2}, ...],
       "partner_sends": [...],
       "proposer_type": "nation", // optional: "nation" (default) or "merchant"
       "partner_type": "nation",  // optional: "nation" (default) or "merchant"
       "duration_ticks": 0,   // optional; 0 or omitted = indefinite
       "note": "optional"}
    """
    payload = request.get_json(silent=True) or {}
    user_id = payload.get('user')
    proposer = (payload.get('proposer') or '').strip()
    partner = (payload.get('partner') or '').strip()
    if not user_id or not proposer or not partner:
        return jsonify({'error': 'Required fields: user, proposer, partner'}), 400
    proposer_type = payload.get('proposer_type') or 'nation'
    partner_type = payload.get('partner_type') or 'nation'
    for key, value in (('proposer_type', proposer_type), ('partner_type', partner_type)):
        if value not in ('nation', 'merchant'):
            return jsonify({'error': f'{key} must be "nation" or "merchant"'}), 400

    valid_keys = {r['key'] for r in _trade_resources()}
    sends, error = _parse_route_resources(payload.get('proposer_sends'), valid_keys, 'proposer_sends')
    if error:
        return jsonify({'error': error}), 400
    receives, error = _parse_route_resources(payload.get('partner_sends'), valid_keys, 'partner_sends')
    if error:
        return jsonify({'error': error}), 400

    duration = payload.get('duration_ticks') or 0
    if isinstance(duration, bool) or not isinstance(duration, int) or duration < 0:
        return jsonify({'error': 'duration_ticks must be a whole number, 0 for indefinite'}), 400

    if not mongo.db.players.find_one({'id': str(user_id)}):
        return jsonify({'error': f'No player found for user {user_id!r}'}), 404
    for name, party_type in ((proposer, proposer_type), (partner, partner_type)):
        collection = mongo.db.merchants if party_type == 'merchant' else mongo.db.nations
        if not collection.find_one({'name': name}, {'_id': 1}):
            kind = 'merchant company' if party_type == 'merchant' else 'nation'
            return jsonify({'error': f'No {kind} named {name!r}'}), 404

    from routes.trade_route_routes import propose_route
    with _acting_as(user_id):
        result = propose_route(
            proposer, partner, proposer_type, partner_type, sends, receives, duration, payload.get('note'),
        )
    return _json_result(result)


def _respond_to_route(route_id, action):
    payload = request.get_json(silent=True) or {}
    user_id = payload.get('user')
    if not user_id:
        return jsonify({'error': 'Required field: user'}), 400
    if not mongo.db.players.find_one({'id': str(user_id)}):
        return jsonify({'error': f'No player found for user {user_id!r}'}), 404
    with _acting_as(user_id):
        result = action(route_id)
    return _json_result(result)


@api_routes.route('/api/trade-routes/<route_id>/accept', methods=['POST'])
@api_key_required
def accept_trade_route_api(route_id):
    """Accept a pending trade route, as the user ruling its partner nation,
    with the website's slot checks. Body: {"user": "<discord id>"}."""
    from routes.trade_route_routes import accept_route
    return _respond_to_route(route_id, accept_route)


@api_routes.route('/api/trade-routes/<route_id>/reject', methods=['POST'])
@api_key_required
def reject_trade_route_api(route_id):
    """Reject a pending trade route, as the user ruling its partner nation.
    Body: {"user": "<discord id>"}."""
    from routes.trade_route_routes import reject_route
    return _respond_to_route(route_id, reject_route)


# ---------------------------------------------------------------------------
# Research: assign research points to technologies, like the tech tree's
# "Investing" boxes on a nation's own page.
# ---------------------------------------------------------------------------

def _nation_techs(nation):
    techs = nation.get('technologies')
    return techs if isinstance(techs, dict) and techs else {'political_philosophy': {'researched': True}}


def _tech_researched(techs, key):
    entry = techs.get(key)
    return isinstance(entry, dict) and entry.get('researched') is True


def _tech_available(techs, tech_def):
    """Prerequisites met, as the tech tree decides "available"."""
    if not all(_tech_researched(techs, p) for p in tech_def.get('prerequisites_all') or []):
        return False
    one = tech_def.get('prerequisites_one') or []
    if one and not any(_tech_researched(techs, p) for p in one):
        return False
    two = tech_def.get('prerequisites_two') or []
    if two and sum(_tech_researched(techs, p) for p in two) < 2:
        return False
    return True


def _tech_cost(nation, key, entry):
    """The tech's cost for this nation, as the nation page shows it."""
    tech_def = json_data.get('tech', {}).get(key, {})
    base_cost = tech_def.get('cost', 0) or 0
    stored = (entry or {}).get('cost')
    if stored is None:
        category = (tech_def.get('type') or '').lower()
        cat_modifier = (nation.get('technology_category_cost_modifiers') or {}).get(category, 0)
        cost = base_cost + (nation.get('technology_cost_modifier') or 0) + cat_modifier
        return whole_tech_cost(max(cost, nation.get('technology_cost_minimum') or 0, (base_cost + 1) // 2))
    return max(stored, (base_cost + 1) // 2) if base_cost > 0 else stored


def _research_budget(nation, techs):
    """(research made per session, research used by things other than tech
    investing, research currently assigned to techs). Research can't be
    stored, so a session's investing comes out of that session's research."""
    production = (nation.get('resource_production') or {}).get('research', 0) or 0
    consumption = (nation.get('resource_consumption') or {}).get('research', 0) or 0
    assigned = sum((e.get('investing') or 0) for e in techs.values() if isinstance(e, dict))
    return production, max(consumption - assigned, 0), assigned


def _research_summary(nation):
    techs = _nation_techs(nation)
    production, other, assigned = _research_budget(nation, techs)
    available = []
    for key, tech_def in json_data.get('tech', {}).items():
        if _tech_researched(techs, key) or not _tech_available(techs, tech_def):
            continue
        entry = techs.get(key) if isinstance(techs.get(key), dict) else {}
        available.append({
            'key': key,
            'name': tech_def.get('display_name', key),
            'type': tech_def.get('type', ''),
            'cost': _tech_cost(nation, key, entry),
            'invested': entry.get('invested', 0) or 0,
            'investing': entry.get('investing', 0) or 0,
        })
    available.sort(key=lambda t: t['name'])
    return {
        'research': {'production': production, 'other_consumption': other, 'assigned': assigned},
        'techs': available,
    }


@api_routes.route('/api/research/for-user/<user_id>', methods=['GET'])
@api_key_required
def research_for_user(user_id):
    """{"nations": {"<nation>": {"research": {...}, "techs": [...]}}} for
    each nation this Discord user rules: its research budget and the techs
    it can research now (prerequisites met, not researched yet) with their
    cost, points invested so far and points being invested this session.
    The same information the nation's own page shows its players."""
    player = mongo.db.players.find_one({'id': str(user_id)})
    if not player:
        return jsonify({'error': f'No player found for user {user_id!r}'}), 404
    names = _player_nation_names(player)
    nations = {}
    for nation in mongo.db.nations.find({'name': {'$in': names}}):
        nations[nation['name']] = _research_summary(nation)
    return jsonify({'nations': nations})


@api_routes.route('/api/research', methods=['POST'])
@api_key_required
def assign_research():
    """Set how many research points a nation invests in a tech this session,
    like the tech tree's "Investing" box. Files a Pending change for a
    moderator to approve.

    Expected JSON body:
      {"user": "<discord id>", "nation": "<a nation the user rules>",
       "tech": "<tech key>", "points": 3, "reason": "optional"}
    points replaces the tech's current investing; 0 clears it.
    """
    payload = request.get_json(silent=True) or {}
    user_id = payload.get('user')
    nation_name = payload.get('nation')
    tech_key = payload.get('tech')
    points = payload.get('points')
    reason = payload.get('reason') or 'Submitted via Discord bot'

    if not user_id or not nation_name or not tech_key:
        return jsonify({'error': 'Required fields: user, nation, tech, points'}), 400
    if isinstance(points, bool) or not isinstance(points, int) or points < 0:
        return jsonify({'error': 'points must be a whole number, 0 or more'}), 400

    player = mongo.db.players.find_one({'id': str(user_id)})
    if not player:
        return jsonify({'error': f'No player found for user {user_id!r}'}), 404
    if nation_name not in _player_nation_names(player):
        return jsonify({'error': f'You can only assign research for a nation you rule, not {nation_name}'}), 403
    nation = mongo.db.nations.find_one({'name': nation_name})
    if not nation:
        return jsonify({'error': f'No nation named {nation_name!r}'}), 404

    tech_def = json_data.get('tech', {}).get(tech_key)
    if not tech_def:
        return jsonify({'error': f'No technology {tech_key!r}'}), 404
    display = tech_def.get('display_name', tech_key)
    techs = _nation_techs(nation)
    if _tech_researched(techs, tech_key):
        return jsonify({'error': f'{nation_name} has already researched {display}'}), 409
    if not _tech_available(techs, tech_def):
        return jsonify({'error': f"{nation_name} hasn't met the prerequisites for {display}"}), 409

    entry = dict(techs.get(tech_key) or {}) if isinstance(techs.get(tech_key), dict) else {}
    cost = _tech_cost(nation, tech_key, entry)
    remaining = max(cost - (entry.get('invested', 0) or 0), 0)
    if points > remaining:
        return jsonify({'error': f'{display} only needs {remaining} more research points'}), 409

    production, other, assigned = _research_budget(nation, techs)
    current = entry.get('investing', 0) or 0
    new_total = assigned - current + points
    budget = production - other
    if points > current and new_total > budget:
        return jsonify({
            'error': f'{nation_name} has {max(budget - (assigned - current), 0)} research points free '
                     f'this session ({budget} in total, {assigned - current} assigned to other techs)'
        }), 409

    entry['investing'] = points
    entry.setdefault('invested', 0)
    entry.setdefault('researched', False)
    entry.setdefault('cost', cost)
    after_techs = deepcopy(techs)
    after_techs[tech_key] = entry

    with _acting_as(user_id):
        change_id = request_change(
            'nations', nation['_id'], 'Update',
            {'technologies': deepcopy(techs)}, {'technologies': after_techs},
            f'Research: invest {points} in {display}. {reason}',
        )
    if not change_id:
        return jsonify({'error': 'Failed to create change request'}), 500
    return jsonify({
        'change_id': str(change_id), 'status': 'Pending',
        'tech': {'key': tech_key, 'name': display, 'cost': cost,
                 'invested': entry.get('invested', 0) or 0, 'investing': points},
        'research': {'production': production, 'other_consumption': other, 'assigned': new_total},
    }), 201


# The seven tenets every religion takes a stance on, in the order the site
# shows them (json-data/schemas/religions.json).
RELIGION_TENETS = ['faith', 'integrity', 'empathy', 'death', 'pleasure', 'aspiration', 'funeral']


# ---------------------------------------------------------------------------
# Buildings: add a district or city to a nation, or remove one.
# ---------------------------------------------------------------------------

def _buildings():
    """Every district and city a nation can build, sorted by name. When two
    share a display name (both "Citadel" cities), the one whose key differs
    from its name goes by its key, e.g. "Vandadorian Citadel"."""
    found = [
        {'kind': 'district', 'key': d['key'], 'name': d.get('display_name') or d['key'],
         'cost': d.get('cost') or {}, 'def': d}
        for d in mongo.db.district_defs.find({}) if d.get('key')
    ] + [
        {'kind': 'city', 'key': key, 'name': c.get('display_name') or key, 'cost': c.get('cost') or {}, 'def': c}
        for key, c in json_data.get('cities', {}).items()
    ]
    names = [b['name'].lower() for b in found]
    for building in found:
        from_key = building['key'].replace('_', ' ')
        if names.count(building['name'].lower()) > 1 and from_key != building['name'].lower():
            building['name'] = from_key.title()
    return sorted(found, key=lambda b: b['name'])


def _built(nation, building):
    """The nation's instances of a building, as [(typed name, entry)]. With
    more than one they're told apart by city name, or else by number."""
    field, key_field = ('districts', 'def_key') if building['kind'] == 'district' else ('cities', 'type')
    entries = [e for e in nation.get(field) or [] if isinstance(e, dict) and e.get(key_field) == building['key']]
    if len(entries) == 1:
        return [(building['name'], entries[0])]
    names = [(e.get('name') or '').strip() for e in entries]
    return [
        (f"{building['name']} ({name if name and names.count(name) == 1 else number})", entry)
        for number, (name, entry) in enumerate(zip(names, entries), 1)
    ]


def _find_building(typed, nation):
    """(building, entry to remove or None) for a typed building name, which
    may name one of several, like "Generic City (New Avalon)"."""
    typed = typed.strip().lower()
    buildings = _buildings()
    for building in buildings:
        if typed == building['name'].lower():
            return building, None
    for building in buildings:
        for label, entry in _built(nation, building):
            if typed == label.lower():
                return building, entry
    return None, None


def _meets_requirements(nation, building):
    if building['kind'] == 'district':
        return check_district_requirements(nation, building['def'])
    requirements = building['def'].get('requirements') or {}
    if requirements.get('tech') and not _tech_researched(_nation_techs(nation), requirements['tech']):
        return False
    if requirements.get('name') and requirements['name'] != nation.get('name'):
        return False
    return building['key'] == 'generic' or not _built(nation, building)


def _resources_text(amounts):
    names = {r['key']: r['name'] for r in _trade_resources()}
    return ', '.join(
        f"{amount:,} {names.get(key, key.replace('_', ' ').title())}" for key, amount in amounts.items() if amount
    ) or 'nothing'


@api_routes.route('/api/buildings', methods=['GET'])
@api_key_required
def list_buildings():
    """{"buildings": ["Academy", ...]}: the name of every district and city."""
    return jsonify({'buildings': [b['name'] for b in _buildings()]})


@api_routes.route('/api/buildings', methods=['POST'])
@api_key_required
def change_building():
    """File a Pending change adding a district or city to a nation, or
    removing one. The change's reason lists what the player should spend (the
    nation's cost after its reductions) or is refunded (a quarter of that,
    each resource rounded up). Storage isn't changed: players do that by hand.

    Expected JSON body:
      {"user": "<discord id>", "nation": "<name>",
       "action": "construct" or "deconstruct", "building": "<name>"}
    """
    payload = request.get_json(silent=True) or {}
    user_id = payload.get('user')
    nation_name = payload.get('nation')
    action = payload.get('action')
    typed = payload.get('building')
    if not user_id or not nation_name or not isinstance(typed, str) or not typed.strip():
        return jsonify({'error': 'Required fields: user, nation, action, building'}), 400
    if action not in ('construct', 'deconstruct'):
        return jsonify({'error': 'action must be "construct" or "deconstruct"'}), 400
    if not mongo.db.players.find_one({'id': str(user_id)}):
        return jsonify({'error': f'No player found for user {user_id!r}'}), 404
    nation = mongo.db.nations.find_one({'name': nation_name})
    if not nation:
        return jsonify({'error': f'No nation named {nation_name!r}'}), 404
    building, entry = _find_building(typed, nation)
    if not building:
        return jsonify({'error': f'No building named {typed.strip()!r}'}), 404

    kind, name = building['kind'], building['name']
    field, key_field = ('districts', 'def_key') if kind == 'district' else ('cities', 'type')
    before = nation.get(field) or []
    after = deepcopy(before)
    cost = build_cost(nation, kind, building['cost'])
    note = None

    if action == 'construct':
        slots = nation.get('district_slots' if kind == 'district' else 'city_slots') or 0
        used = sum(1 for e in before if isinstance(e, dict) and (e.get(key_field) or e.get('type')))
        if used >= slots:
            return jsonify({'error': f'{nation_name} has no free {kind} slot ({used} of {slots} used)'}), 409
        if not _meets_requirements(nation, building):
            note = f"{nation_name} doesn't seem to meet the requirements for {name}"
        new = ({'type': '', 'def_key': building['key'], 'node': '', 'upgrades': []} if kind == 'district'
               else {'name': '', 'type': building['key'], 'node': '', 'wall': ''})
        empty = next((i for i, e in enumerate(after)
                      if isinstance(e, dict) and not e.get(key_field) and not e.get('type')), None)
        if empty is None:
            after.append({**new, '_id': uuid.uuid4().hex[:8]})
        else:
            # Keep the empty slot's id, unless a map tile still uses it from
            # the slot's previous building: the new one isn't on that tile.
            slot_id = after[empty].get('_id')
            if not slot_id or mongo.db.hex_map_tiles.find_one({f'{kind}.id': slot_id}, {'_id': 1}):
                slot_id = uuid.uuid4().hex[:8]
            after[empty] = {**new, '_id': slot_id}
        resources = cost
        money_line = 'Resources to spend'
    else:
        if entry is None:
            built = _built(nation, building)
            if not built:
                return jsonify({'error': f'{nation_name} has no {name}'}), 409
            if len(built) > 1:
                options = ', '.join(label for label, _ in built)
                return jsonify({'error': f'{nation_name} has more than one {name}. Enter one of: {options}'}), 409
            entry = built[0][1]
        else:
            name = next(label for label, e in _built(nation, building) if e is entry)
        del after[next(i for i, e in enumerate(before) if e is entry)]
        resources = {key: math.ceil(amount / 4) for key, amount in cost.items()}
        money_line = 'Resources refunded (25% of the cost)'

    resources_line = f'{money_line}: {_resources_text(resources)}'
    reason = f'{action.capitalize()} {name}. {resources_line}.' + (f' Note: {note}.' if note else '')
    with _acting_as(user_id):
        change_id = request_change('nations', nation['_id'], 'Update', {field: before}, {field: after}, reason)
    if not change_id:
        return jsonify({'error': 'Failed to create change request'}), 500
    return jsonify({
        'change_id': str(change_id), 'status': 'Pending', 'building': name, 'action': action,
        'resources': resources, 'resources_line': resources_line, 'note': note,
    }), 201


@api_routes.route('/api/religions', methods=['GET'])
@api_key_required
def list_religions():
    """Every religion's name and its stance on each tenet, for the Discord
    bot's /religion-finder: {"tenets": [...], "religions": [{"name": "...",
    "tenets": {"faith": "Devotion", ...}}, ...]}, sorted by name. Religions
    have no visibility gate on the site, so all of this is public."""
    fields = {'name': 1, '_id': 0, **{tenet: 1 for tenet in RELIGION_TENETS}}
    religions = []
    for doc in category_data['religions']['database'].find({}, fields):
        if not doc.get('name'):
            continue
        religions.append({
            'name': doc['name'],
            'tenets': {tenet: doc.get(tenet) or 'None' for tenet in RELIGION_TENETS},
        })
    religions.sort(key=lambda r: r['name'].lower())
    return jsonify({'tenets': RELIGION_TENETS, 'religions': religions})


@api_routes.route('/api/election', methods=['GET'])
@api_key_required
def roll_election():
    """Two random candidates to rule ?nation=<exact name>, for the Discord
    bot's /election: {"nation": "...", "candidates": [...]} (see
    roll_election_candidates). A new roll every time; nothing is saved."""
    name = (request.args.get('nation') or '').strip()
    if not name:
        return jsonify({'error': 'nation is required'}), 400
    nation = category_data['nations']['database'].find_one({'name': name}, {'name': 1})
    if not nation:
        return jsonify({'error': f'Nation {name!r} not found'}), 404
    return jsonify({'nation': nation['name'], 'candidates': roll_election_candidates(nation['_id'])})
