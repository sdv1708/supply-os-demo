import hashlib
import json
import re
from datetime import UTC, datetime
from uuid import uuid4

from .planning import project
from .store import snapshot_for, stock_locations
from .workflow import StaleProposal, schedule_transfer


class ActionConflict(Exception):
    pass


def inventory_snapshot(db, sku=None, *, projections=False):
    plan = dict(db.execute('SELECT as_of, through, version, sku, item_name FROM plan').fetchone())
    catalog = [{'sku': plan['sku'], 'name': plan['item_name']},
               *(dict(row) for row in db.execute('SELECT * FROM catalog ORDER BY name'))]
    selected = next((product for product in catalog if product['sku'] == (sku or plan['sku']).upper()), None)
    if not selected:
        raise LookupError('Product was not found in inventory.')
    selected_sku = selected['sku']
    transfers = [dict(row) for row in db.execute('''SELECT transfers.*, dispatches.dispatched_at FROM transfers
                 LEFT JOIN dispatches ON transfer_id = transfers.id WHERE sku = ? ORDER BY transfers.id DESC''', (selected_sku,))]
    warehouses = []
    for location in stock_locations(db, selected_sku, plan['sku']):
        outbound = [row for row in transfers if row['source'] == location['id']]
        on_hand = location['opening'] - sum(row['quantity'] for row in outbound if row['dispatched_at'])
        reserved = sum(row['quantity'] for row in outbound if not row['dispatched_at'])
        inbound = sum(row['quantity'] for row in transfers if row['destination'] == location['id'] and row['dispatched_at'])
        warehouses.append({**dict(location), 'on_hand': on_hand, 'reserved': reserved,
                           'available': on_hand - reserved, 'in_transit': inbound})
    inbound_pos = [dict(row) for row in db.execute('SELECT * FROM purchase_orders WHERE sku = ? ORDER BY eta', (selected_sku,))]
    result = {'plan': {**plan, 'sku': selected_sku, 'item_name': selected['name']}, 'catalog': catalog,
              'warehouses': warehouses, 'transfers': transfers, 'purchase_orders': inbound_pos,
              'refreshed_at': datetime.now(UTC).isoformat()}
    if projections and inbound_pos:
        purchase = inbound_pos[0]
        scenario = snapshot_for(db, purchase)
        scenario['purchase_orders'] = inbound_pos
        update = db.execute('''SELECT json_extract(cases.claim, '$.new_eta') AS eta FROM cases JOIN matches ON matches.case_id = cases.id
                  WHERE json_extract(matches.snapshot, '$.purchase_order.id') = ?
                  AND json_extract(cases.claim, '$.intent') = 'eta_update' ORDER BY cases.rowid DESC LIMIT 1''', (purchase['id'],)).fetchone()
        eta = update['eta'] if update and update['eta'] else purchase['eta']
        result['projection'] = {'warehouses': project(scenario, eta), 'eta': eta, 'po': purchase['number'],
                                'revised': eta != purchase['eta']}
    return result


def read_inventory(store, sku=None, *, projections=False):
    with store.connect() as db:
        db.execute('BEGIN')
        return inventory_snapshot(db, sku, projections=projections)


def mailbox(store, query=None):
    with store.connect() as db:
        if not query:
            return [dict(row) for row in db.execute('SELECT * FROM supplier_mail ORDER BY received_at DESC LIMIT 30')]
        terms = list(dict.fromkeys(re.findall(r'[a-z0-9]+', query.lower())))[:8]
        terms = [term for term in terms if term not in {'the', 'for', 'find', 'po', 'about', 'latest', 'email', 'supplier', 'on'}]
        if not terms:
            return []
        score = ' + '.join("(lower(subject) LIKE '%' || ? || '%') * 3 + (lower(body || ' ' || sender) LIKE '%' || ? || '%')" for _ in terms)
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
    warehouse = next(row for row in inventory_snapshot(db, transfer['sku'])['warehouses'] if row['id'] == transfer['source'])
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
        if action['status'] == 'applied':
            return action
        payload = action['payload']
        if action['kind'] == 'dispatch':
            try:
                receipt = apply_dispatch(db, payload)
            except StaleProposal as exc:
                raise ActionConflict(str(exc)) from exc
        else:
            email_id = f'MAIL-{1001 + db.execute("SELECT COUNT(*) FROM supplier_outbox").fetchone()[0]}'
            db.execute('''INSERT INTO supplier_outbox (id, action_id, message_id, recipient, subject, body)
                VALUES (:id, :action_id, :message_id, :recipient, :subject, :body)''',
                       {**payload, 'id': email_id, 'action_id': action_id})
            receipt = {'id': email_id, 'status': 'mock_sent'}
        db.execute("UPDATE chat_actions SET status = 'applied', receipt = ? WHERE id = ?", (json.dumps(receipt), action_id))
        return {**action, 'status': 'applied', 'receipt': receipt}
