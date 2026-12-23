import hashlib
import json
import re
from datetime import UTC, date, datetime
from uuid import uuid4

from .planning import project, simulate_promotion
from .store import (catalog_products, insert_transfer, next_sequence_id,
                    planning_snapshot, snapshot_for, stock_locations)
from .workflow import StaleProposal, schedule_transfer


class ActionConflict(Exception):
    pass


WORD_TOKENS = re.compile(r'[a-z0-9]+')
MAIL_STOPWORDS = frozenset({'the', 'for', 'find', 'po', 'about', 'latest', 'email', 'supplier', 'on'})
STALE_PROMOTION = 'The supply plan changed. Rerun the promotion before approving a transfer.'


def catalog_matches(store, query):
    normalized = ' '.join(WORD_TOKENS.findall(query.casefold()))
    with store.connect() as db:
        labels = db.execute('''SELECT sku, name, name AS term FROM catalog UNION ALL SELECT sku, name, sku FROM catalog
                         UNION ALL SELECT catalog.sku, name, alias FROM catalog JOIN catalog_aliases USING (sku)''').fetchall()
    matches = []
    for row in labels:
        term = ' '.join(WORD_TOKENS.findall(row['term'].casefold()))
        if not term:
            continue
        matches.extend((hit.start(), hit.end(), row['sku'], row['name'])
                       for hit in re.finditer(r'\b' + re.escape(term) + r'\b', normalized))
    strongest = [match for match in matches if not any(
        other[0] <= match[0] and match[1] <= other[1] and (other[0], other[1]) != (match[0], match[1]) for other in matches
    )]
    products = {sku: {'sku': sku, 'name': name} for _, _, sku, name in strongest}
    locations = {(start, end) for start, end, _, _ in strongest}
    ambiguous = any(len({sku for a, b, sku, _ in strongest if a == start and b == end}) > 1 for start, end in locations)
    return {'products': list(products.values()), 'ambiguous': ambiguous}


def purchase_orders_for(db, sku):
    rows = db.execute('''SELECT purchase_orders.*, COALESCE((
                       SELECT json_extract(cases.claim, '$.new_eta') FROM cases JOIN matches ON matches.case_id = cases.id
                       JOIN messages ON messages.id = cases.message_id
                       LEFT JOIN case_mail_sources ON case_mail_sources.case_id = cases.id
                       LEFT JOIN supplier_mail ON supplier_mail.id = case_mail_sources.supplier_mail_id
                       WHERE json_extract(matches.snapshot, '$.purchase_order.id') = purchase_orders.id
                       AND json_extract(cases.claim, '$.intent') = 'eta_update'
                       AND json_extract(cases.claim, '$.new_eta') IS NOT NULL
                       ORDER BY COALESCE(julianday(supplier_mail.received_at), julianday(messages.received_at)) DESC, cases.rowid DESC LIMIT 1
                     ), purchase_orders.eta) AS expected_eta FROM purchase_orders WHERE sku = ? ORDER BY expected_eta''', (sku,))
    return [{**dict(row), 'status': 'open', 'eta_source': 'supplier_update' if row['expected_eta'] != row['eta'] else 'purchase_order'} for row in rows]


def inventory_snapshot(db, sku=None, *, projections=False):
    plan = dict(db.execute('SELECT as_of, through, version, sku, item_name FROM plan').fetchone())
    catalog = catalog_products(db, plan['sku'])
    selected = next((product for product in catalog if product['sku'] == (sku or plan['sku']).upper()), None)
    if not selected:
        raise LookupError('Product was not found in inventory.')
    selected_sku = selected['sku']
    transfers = [dict(row) for row in db.execute('''SELECT transfers.*, dispatches.dispatched_at FROM transfers
                 LEFT JOIN dispatches ON transfer_id = transfers.id WHERE sku = ? ORDER BY transfers.id DESC''', (selected_sku,))]
    raw_locations = stock_locations(db, selected_sku, plan['sku'])
    avg_demands = (
        {row['warehouse']: int(round(row['avg_d'])) for row in db.execute('SELECT warehouse, AVG(quantity) AS avg_d FROM demand GROUP BY warehouse') if row['avg_d'] is not None}
        if selected_sku == plan['sku'] else {}
    )
    warehouses = []
    for location in raw_locations:
        outbound = [row for row in transfers if row['source'] == location['id']]
        on_hand = location['opening'] - sum(row['quantity'] for row in outbound if row['dispatched_at'])
        reserved = sum(row['quantity'] for row in outbound if not row['dispatched_at'])
        inbound = sum(row['quantity'] for row in transfers if row['destination'] == location['id'] and row['dispatched_at'])
        daily_demand = location.get('daily_demand')
        if daily_demand is None:
            daily_demand = avg_demands.get(location['id'], 0)
        warehouses.append({**dict(location), 'daily_demand': daily_demand, 'on_hand': on_hand, 'reserved': reserved,
                           'available': on_hand - reserved, 'in_transit': inbound})
    inbound_pos = purchase_orders_for(db, selected_sku)
    lanes = [dict(row) for row in db.execute('SELECT * FROM lanes ORDER BY source, destination')]
    result = {
        'plan': {**plan, 'sku': selected_sku, 'item_name': selected['name']},
        'catalog': catalog,
        'warehouses': warehouses,
        'transfers': transfers,
        'purchase_orders': inbound_pos,
        'lanes': lanes,
        'refreshed_at': datetime.now(UTC).isoformat(),
    }
    if projections and inbound_pos:
        purchase = inbound_pos[0]
        ordered_transfers = sorted(transfers, key=lambda row: (row['ship_date'], row['id']))
        scenario = snapshot_for(db, purchase, plan=plan, warehouses=raw_locations, transfers=ordered_transfers)
        has_supplier_eta = purchase['expected_eta'] != purchase['eta']
        mitigated = any(row['po_line_id'] == purchase['id'] for row in transfers)
        if has_supplier_eta and not mitigated:
            # Keep main projection on current ERP baseline until approved; expose supplier ETA as a preview overlay.
            scenario['purchase_orders'] = [dict(inbound) for inbound in inbound_pos]
            preview_scenario = {**scenario, 'purchase_orders': [{**inbound, 'eta': inbound['expected_eta']} for inbound in inbound_pos]}
            result['projection'] = {
                'warehouses': project(scenario, purchase['eta']),
                'eta': purchase['eta'],
                'po': purchase['number'],
                'revised': False,
                'preview': {
                    'warehouses': project(preview_scenario, purchase['expected_eta']),
                    'eta': purchase['expected_eta'],
                    'po': purchase['number'],
                },
            }
        else:
            scenario['purchase_orders'] = [{**inbound, 'eta': inbound['expected_eta']} for inbound in inbound_pos]
            eta = purchase['expected_eta']
            result['projection'] = {
                'warehouses': project(scenario, eta),
                'eta': eta,
                'po': purchase['number'],
                'revised': has_supplier_eta,
                'preview': None,
            }
    return result


def read_inventory(store, sku=None, *, projections=False):
    with store.connect() as db:
        db.execute('BEGIN')
        return inventory_snapshot(db, sku, projections=projections)


def read_desk(store):
    with store.connect() as db:
        db.execute('BEGIN')
        plan = dict(db.execute('SELECT * FROM plan').fetchone())
        orders = [dict(row) for row in db.execute('SELECT * FROM purchase_orders ORDER BY number, line')]
        warehouses = [dict(row) for row in db.execute('SELECT * FROM warehouses ORDER BY id')]
        transfers = [dict(row) for row in db.execute('SELECT * FROM transfers ORDER BY approved_at DESC, id DESC')]
    return {'plan': plan, 'orders': orders, 'warehouses': warehouses, 'transfers': transfers}


def read_supply_orders(store, sku):
    current = read_inventory(store, sku)
    locations = {row['id']: row['name'] for row in current['warehouses']}
    return {
        'product': {'sku': current['plan']['sku'], 'name': current['plan']['item_name']},
        'as_of': current['refreshed_at'],
        'purchase_orders': [{**row, 'destination': locations[row['warehouse']]} for row in current['purchase_orders']],
        'transfer_orders': [{**row, 'status': 'in transit' if row['dispatched_at'] else 'scheduled',
                             'origin': locations[row['source']], 'destination_name': locations[row['destination']]}
                            for row in current['transfers']],
    }


def promotion_snapshot(db, sku, destination, source):
    snapshot = planning_snapshot(db, sku)
    snapshot['purchase_orders'] = [{'id': row['id'], 'warehouse': row['warehouse'], 'quantity': row['quantity'],
                                    'eta': row['expected_eta']} for row in purchase_orders_for(db, sku)]
    snapshot['lanes'] = [dict(row) for row in db.execute(
        'SELECT * FROM lanes WHERE destination = ? ORDER BY source', (destination,))
        if (not source or row['source'] == source) and row['source'] in snapshot['demand'] and row['source'] != destination]
    return snapshot


def snapshot_key(snapshot):
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def resolve_warehouse(warehouses, value):
    label = value.casefold().strip()
    matches = [row for row in warehouses if label in (row['id'].casefold(), row['name'].casefold(),
                                                      row['name'].casefold().removesuffix(' dc'))]
    if len(matches) != 1:
        raise ActionConflict('Choose a warehouse by name or code from the inventory dashboard.')
    return matches[0]


def run_promotion(store, thread_id, turn_id, sku, args):
    try:
        start, end = (date.fromisoformat(args[key]).isoformat() for key in ('start_date', 'end_date'))
    except ValueError as exc:
        raise ActionConflict('Provide promotion start and end dates.') from exc
    extra = args['extra_units_per_day']
    if not 1 <= extra <= 100_000:
        raise ActionConflict('Enter additional demand from 1 to 100,000 units per day.')
    with store.connect() as db:
        db.execute('BEGIN')
        warehouses = list(db.execute('SELECT id, name FROM warehouses'))
        destination = resolve_warehouse(warehouses, args['destination'])
        source = resolve_warehouse(warehouses, args['source']) if args['source'] else None
        if source and destination['id'] == source['id']:
            raise ActionConflict('Choose a donor warehouse different from the promotion destination.')
        snapshot = promotion_snapshot(db, sku, destination['id'], source['id'] if source else None)
    if not snapshot['as_of'] <= start <= end <= snapshot['through']:
        raise ActionConflict(f"Use a date range within the planning window, {snapshot['as_of']} to {snapshot['through']}.")
    if destination['id'] not in snapshot['demand']:
        raise ActionConflict('This product has no demand plan at the selected destination.')
    result = simulate_promotion(snapshot, destination['id'], start, end, extra)
    result.update(sku=sku, product=snapshot['item_name'], destination=destination['id'], source=source['id'] if source else None,
                  destination_name=destination['name'], start_date=start, end_date=end, extra_units_per_day=extra,
                  as_of=snapshot['as_of'], through=snapshot['through'])
    key = snapshot_key(snapshot)
    serialized = json.dumps(result, sort_keys=True)
    with store.connect() as db:
        db.execute('INSERT OR IGNORE INTO promotion_scenarios VALUES (?, ?, ?, ?, ?)',
                   (uuid4().hex, thread_id, turn_id, key, serialized))
        scenario = db.execute('SELECT id FROM promotion_scenarios WHERE turn_id = ? AND snapshot_key = ? AND result = ?',
                              (turn_id, key, serialized)).fetchone()
    return {**result, 'id': scenario['id']}


def promotion_is_current(db, scenario, result):
    return scenario['snapshot_key'] == snapshot_key(promotion_snapshot(db, result['sku'], result['destination'], result['source']))


def prepare_promotion_transfer(store, thread_id, scenario_id, *, allowed_skus=None):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        scenario = db.execute('SELECT * FROM promotion_scenarios WHERE id = ? AND thread_id = ?', (scenario_id, thread_id)).fetchone()
        if not scenario:
            raise LookupError('Promotion scenario was not found in this chat.')
        result = json.loads(scenario['result'])
        if allowed_skus is not None and result['sku'] not in allowed_skus:
            raise ActionConflict('Choose the promotion scenario for the requested product.')
        if not result['transfer']:
            raise ActionConflict('This promotion scenario has no recommended transfer to approve.')
        if not promotion_is_current(db, scenario, result):
            raise ActionConflict(STALE_PROMOTION)
        payload = {**result['transfer'], 'scenario_id': scenario_id, 'product': result['product']}
        return save_action(db, thread_id, 'promotion_transfer', f'promotion:{scenario_id}', payload)


def mailbox(store, query=None):
    with store.connect() as db:
        if not query:
            return [dict(row) for row in db.execute('SELECT * FROM supplier_mail ORDER BY received_at DESC LIMIT 30')]
        terms = list(dict.fromkeys(WORD_TOKENS.findall(query.lower())))[:8]
        terms = [term for term in terms if term not in MAIL_STOPWORDS]
        if not terms:
            return []
        score = ' + '.join("(instr(lower(subject), ?) > 0) * 3 + (instr(lower(body || ' ' || sender), ?) > 0)" for _ in terms)
        values = [term for term in terms for _ in range(2)]
        return [dict(row) for row in db.execute(f'''SELECT id, sender, subject, received_at, {score} AS relevance
                     FROM supplier_mail WHERE relevance > 0 ORDER BY relevance DESC, received_at DESC LIMIT 5''', values)]


def read_mail(store, message_id):
    with store.connect() as db:
        row = db.execute('SELECT * FROM supplier_mail WHERE id = ?', (message_id,)).fetchone()
    if not row:
        raise LookupError('Supplier email was not found.')
    return dict(row)


def add_mail(store, sender, subject, body):
    message_id = f'mail-{uuid4().hex}'
    with store.connect() as db:
        db.execute('INSERT INTO supplier_mail VALUES (?, ?, ?, ?, ?)',
                   (message_id, sender, subject, body, datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')))
    return read_mail(store, message_id)


def outbox(store):
    with store.connect() as db:
        return [dict(row) for row in db.execute('SELECT * FROM supplier_outbox ORDER BY sent_at DESC, rowid DESC LIMIT 30')]


def action_view(row):
    return {key: json.loads(row[key]) if key in ('payload', 'receipt') and row[key] else row[key]
            for key in ('id', 'kind', 'status', 'payload', 'receipt')}


def save_action(db, thread_id, kind, key, payload):
    row = db.execute('SELECT * FROM chat_actions WHERE thread_id = ? AND action_key = ?', (thread_id, key)).fetchone()
    if not row:
        action_id = uuid4().hex
        db.execute('INSERT INTO chat_actions (id, thread_id, kind, action_key, payload) VALUES (?, ?, ?, ?, ?)',
                   (action_id, thread_id, kind, key, json.dumps(payload)))
        row = db.execute('SELECT * FROM chat_actions WHERE id = ?', (action_id,)).fetchone()
    return action_view(row)


def prepare_dispatch(store, thread_id, reference):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        plan = db.execute('SELECT as_of, version FROM plan').fetchone()
        if reference.startswith('TO-'):
            transfer = db.execute('SELECT * FROM transfers WHERE id = ?', (reference,)).fetchone()
            if not transfer:
                raise LookupError('The transfer order was not found.')
            if db.execute('SELECT transfer_id FROM dispatches WHERE transfer_id = ?', (reference,)).fetchone():
                raise ActionConflict(f'{reference} is already in transit.')
            draft = dict(transfer)
            target = {'transfer_id': reference}
        else:
            proposal = db.execute('SELECT * FROM proposals WHERE case_id = ?', (reference,)).fetchone()
            if not proposal:
                raise ActionConflict('The scenario produced no dispatchable transfer.')
            if proposal['plan_version'] != plan['version']:
                raise ActionConflict('The inventory plan changed. Analyze the supplier update again.')
            draft = json.loads(proposal['draft'])
            target = {'proposal_id': proposal['id'], 'revision': proposal['revision']}
        if draft['ship_date'] != plan['as_of']:
            raise ActionConflict(f"This transfer is scheduled for {draft['ship_date']}, outside today's dispatch window.")
        preview = {key: draft[key] for key in ('quantity', 'sku', 'source', 'destination', 'ship_date', 'arrival_date')}
        preview.update(target, plan_version=plan['version'])
        if 'cost_cents' in draft:
            preview['cost_cents'] = draft['cost_cents']
        return save_action(db, thread_id, 'dispatch', f"dispatch:{reference}:{plan['version']}", preview)


def prepare_email(store, thread_id, message_id, subject, body):
    message = read_mail(store, message_id)
    fingerprint = hashlib.sha256(json.dumps([message_id, subject, body], ensure_ascii=False).encode()).hexdigest()
    payload = {'message_id': message_id, 'recipient': message['sender'], 'subject': subject, 'body': body}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        return save_action(db, thread_id, 'email', f'email:{fingerprint}', payload)


def _source_stock_position(db, sku, warehouse_id):
    primary_sku = db.execute('SELECT sku FROM plan').fetchone()['sku']
    if sku == primary_sku:
        loc = db.execute('SELECT opening, floor FROM warehouses WHERE id = ?', (warehouse_id,)).fetchone()
    else:
        loc = db.execute('SELECT opening, floor FROM sku_stock WHERE sku = ? AND warehouse = ?', (sku, warehouse_id)).fetchone()
    if not loc:
        raise ActionConflict('The source warehouse has no stock record for this SKU.')
    rows = db.execute(
        '''SELECT transfers.quantity, dispatches.dispatched_at FROM transfers
           LEFT JOIN dispatches ON transfer_id = transfers.id
           WHERE transfers.sku = ? AND transfers.source = ?''',
        (sku, warehouse_id),
    ).fetchall()
    dispatched_qty = sum(row['quantity'] for row in rows if row['dispatched_at'])
    reserved_qty = sum(row['quantity'] for row in rows if not row['dispatched_at'])
    on_hand = loc['opening'] - dispatched_qty
    return {'on_hand': on_hand, 'available': on_hand - reserved_qty, 'floor': loc['floor']}


def apply_dispatch(db, payload):
    transfer = None
    if 'transfer_id' in payload:
        transfer = db.execute('SELECT * FROM transfers WHERE id = ?', (payload['transfer_id'],)).fetchone()
    elif 'proposal_id' in payload:
        transfer = db.execute('SELECT * FROM transfers WHERE proposal_id = ?', (payload['proposal_id'],)).fetchone()
    if transfer:
        dispatched = db.execute('SELECT dispatched_at FROM dispatches WHERE transfer_id = ?', (transfer['id'],)).fetchone()
        if dispatched:
            return {'id': transfer['id'], 'status': 'in_transit', 'at': dispatched['dispatched_at']}
    plan = db.execute('SELECT version, as_of FROM plan').fetchone()
    if plan['version'] != payload['plan_version']:
        raise ActionConflict('The inventory plan changed. Ask the agent to prepare a fresh dispatch.')
    if not transfer:
        transfer = schedule_transfer(db, payload['proposal_id'], payload['revision'])
    warehouse = _source_stock_position(db, transfer['sku'], transfer['source'])
    if (transfer['ship_date'] != plan['as_of'] or warehouse['on_hand'] < transfer['quantity']
            or warehouse['available'] < warehouse['floor']):
        raise ActionConflict('The dispatch would violate the current stock or safety-floor constraints.')
    db.execute('INSERT INTO dispatches (transfer_id) VALUES (?)', (transfer['id'],))
    db.execute('UPDATE plan SET version = version + 1 WHERE id = 1')
    dispatched = db.execute('SELECT dispatched_at FROM dispatches WHERE transfer_id = ?', (transfer['id'],)).fetchone()
    return {'id': transfer['id'], 'status': 'in_transit', 'at': dispatched['dispatched_at']}


def approve_action(store, thread_id, action_id):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM chat_actions WHERE thread_id = ? AND id = ?', (thread_id, action_id)).fetchone()
        if not row:
            raise LookupError('Approval was not found.')
        action = action_view(row)
        if action['status'] in ('applied', 'stale'):
            return action
        payload = action['payload']
        if action['kind'] == 'dispatch':
            try:
                receipt = apply_dispatch(db, payload)
            except StaleProposal as exc:
                raise ActionConflict(str(exc)) from exc
        elif action['kind'] == 'promotion_transfer':
            scenario = db.execute('SELECT * FROM promotion_scenarios WHERE id = ? AND thread_id = ?',
                                  (payload['scenario_id'], thread_id)).fetchone()
            if not scenario:
                raise LookupError('Promotion scenario was not found in this chat.')
            result = json.loads(scenario['result'])
            if not promotion_is_current(db, scenario, result):
                db.execute("UPDATE chat_actions SET status = 'stale' WHERE id = ?", (action_id,))
                return {**action, 'status': 'stale'}
            transfer = insert_transfer(db, result['transfer'], promotion_id=scenario['id'])
            receipt = {'id': transfer['id'], 'status': 'scheduled'}
        elif action['kind'] == 'email':
            email_id = next_sequence_id(db, 'supplier_outbox', 'MAIL-')
            db.execute('''INSERT INTO supplier_outbox (id, action_id, message_id, recipient, subject, body)
                VALUES (:id, :action_id, :message_id, :recipient, :subject, :body)''',
                       {**payload, 'id': email_id, 'action_id': action_id})
            receipt = {'id': email_id, 'status': 'mock_sent'}
        else:
            raise ActionConflict('Unknown approval type.')
        db.execute("UPDATE chat_actions SET status = 'applied', receipt = ? WHERE id = ?", (json.dumps(receipt), action_id))
        return {**action, 'status': 'applied', 'receipt': receipt}
