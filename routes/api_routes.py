from contextlib import contextmanager
from copy import deepcopy
from bson import ObjectId
from flask import Blueprint, request, jsonify, g
from app_core import category_data, json_data, mongo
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


def _route_summary(route):
    return {
        'id': str(route['_id']),
        'proposer': route.get('nation_a'),
        'partner': route.get('nation_b'),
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
    """{"nations": [...], "pending": [...]}: the nations this Discord user
    rules, and the trade routes waiting for one of them to accept or
    reject."""
    player = mongo.db.players.find_one({'id': str(user_id)})
    if not player:
        return jsonify({'error': f'No player found for user {user_id!r}'}), 404
    nations = _player_nation_names(player)
    pending = [
        _route_summary(r)
        for r in mongo.db.trade_routes.find({
            'status': 'pending',
            'nation_b': {'$in': nations},
            'nation_b_type': {'$in': [None, 'nation']},
        })
    ]
    return jsonify({'nations': nations, 'pending': pending})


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
    """Propose a trade route between two nations, like the propose form on a
    nation's page, with the same checks: the user must rule the proposing
    nation, the nations must be connected by road, and the proposer needs
    the export/import slots. Goes to the partner to accept, or to a
    moderator if either nation is AI.

    Expected JSON body:
      {"user": "<discord id>", "proposer": "<nation>", "partner": "<nation>",
       "proposer_sends": [{"resource": "<key>", "quantity": 2}, ...],
       "partner_sends": [...],
       "duration_ticks": 0,   // optional; 0 or omitted = indefinite
       "note": "optional"}
    """
    payload = request.get_json(silent=True) or {}
    user_id = payload.get('user')
    proposer = (payload.get('proposer') or '').strip()
    partner = (payload.get('partner') or '').strip()
    if not user_id or not proposer or not partner:
        return jsonify({'error': 'Required fields: user, proposer, partner'}), 400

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
    for name in (proposer, partner):
        if not mongo.db.nations.find_one({'name': name}, {'_id': 1}):
            return jsonify({'error': f'No nation named {name!r}'}), 404

    from routes.trade_route_routes import propose_route
    with _acting_as(user_id):
        result = propose_route(
            proposer, partner, 'nation', 'nation', sends, receives, duration, payload.get('note'),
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
