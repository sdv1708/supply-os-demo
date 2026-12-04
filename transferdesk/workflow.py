import json
from datetime import date
from time import perf_counter
from uuid import uuid4

from .extraction import ExtractionError, extract, extractor_mode
from .planning import simulate_delay as calculate_delay
from .store import snapshot_for


class StaleProposal(Exception):
    pass


OUTCOMES = {
    'transfer_ready': 'A stock transfer can reduce the projected shortage.',
    'already_covered': 'An approved transfer already covers this delay.',
    'no_impact': 'The revised arrival adds no unmet demand in this plan.',
    'no_feasible_transfer': 'The donor or the transfer lead time prevents a useful transfer.',
    'outside_horizon': 'The revised date extends beyond the available demand plan.',
}


def match_purchase_order(store, notice_id):
    """Resolve a stored notice and bind the match to one read transaction."""
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        record = db.execute('SELECT claim FROM cases WHERE id = ?', (notice_id,)).fetchone()
        claim = json.loads(record['claim'])
        candidates = db.execute('SELECT * FROM purchase_orders WHERE upper(number) = upper(?)', (claim['po_number'],)).fetchall()
        if claim['line']:
            candidates = [row for row in candidates if row['line'] == claim['line']]
        if claim['sku_hint']:
            candidates = [row for row in candidates if row['sku'].casefold() == claim['sku_hint'].casefold()]
        if len(candidates) != 1:
            return {'status': 'ambiguous' if candidates else 'unmatched', 'match_id': None}
        snapshot = snapshot_for(db, candidates[0])
        match_id = uuid4().hex
        db.execute('INSERT INTO matches VALUES (?, ?, ?)', (match_id, notice_id, json.dumps(snapshot)))
    return {'status': 'matched', 'match_id': match_id, 'po_line': snapshot['purchase_order']['id']}


def simulate_delay(store, match_id):
    """Read validation results from the match instead of taking order facts from the caller."""
    with store.connect() as db:
        row = db.execute('SELECT matches.snapshot, cases.claim FROM matches JOIN cases ON cases.id = matches.case_id WHERE matches.id = ?',
                         (match_id,)).fetchone()
    snapshot = json.loads(row['snapshot'])
    return snapshot, calculate_delay(snapshot, json.loads(row['claim'])['new_eta'])


def add_trace(trace, step, outcome, started, **details):
    trace.append({'step': step, 'outcome': outcome, 'ms': round((perf_counter() - started) * 1000, 2), **details})


def ingest(store, body, source_id):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        existing = db.execute('SELECT cases.id, messages.body FROM cases JOIN messages ON messages.id = cases.message_id WHERE source_id = ?',
                              (source_id,)).fetchone()
        if existing:
            if existing['body'] != body:
                raise ValueError('This source ID is already linked to a different message.')
            return existing['id']
        case_id, message_id = uuid4().hex, uuid4().hex
        as_of = date.fromisoformat(db.execute('SELECT as_of FROM plan').fetchone()['as_of'])
        db.execute('INSERT INTO messages (id, source_id, body) VALUES (?, ?, ?)', (message_id, source_id, body))
        db.execute("INSERT INTO cases (id, message_id, status) VALUES (?, ?, 'processing')", (case_id, message_id))

    trace = []
    started = perf_counter()
    try:
        claim = extract(body, as_of)
    except ExtractionError as exc:
        add_trace(trace, 'Email extraction', 'provider_error', started, mode=extractor_mode())
        return finish(store, case_id, 'analysis_failed', str(exc), trace)
    add_trace(trace, 'Email extraction', claim.intent, started, mode=extractor_mode())
    with store.connect() as db:
        db.execute('UPDATE cases SET claim = ? WHERE id = ?', (claim.model_dump_json(), case_id))
    if claim.intent != 'eta_update':
        return finish(store, case_id, claim.intent, claim.reason, trace)

    started = perf_counter()
    match = match_purchase_order(store, case_id)
    add_trace(trace, 'match_purchase_order', match['status'], started, po_line=match.get('po_line'))
    if match['status'] != 'matched':
        return finish(store, case_id, 'needs_review', 'The claim could not be matched to one purchase-order line.', trace)

    started = perf_counter()
    snapshot, result = simulate_delay(store, match['match_id'])
    outcome = result['outcome']
    add_trace(trace, 'simulate_delay', outcome, started, plan_version=snapshot['version'])
    with store.connect() as db:
        db.execute('INSERT INTO scenarios VALUES (?, ?)', (case_id, json.dumps(result)))
        if result['draft']:
            db.execute('INSERT INTO proposals VALUES (?, ?, 1, ?, ?)',
                       (uuid4().hex, case_id, snapshot['version'], json.dumps(result['draft'])))
        db.execute('UPDATE cases SET status = ?, note = ?, trace = ? WHERE id = ?',
                   (outcome, OUTCOMES[outcome], json.dumps(trace), case_id))
    return case_id


def finish(store, case_id, status, note, trace):
    with store.connect() as db:
        db.execute('UPDATE cases SET status = ?, note = ?, trace = ? WHERE id = ?', (status, note, json.dumps(trace), case_id))
    return case_id


def approve(store, proposal_id, revision):
    started = perf_counter()
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        proposal = db.execute('SELECT * FROM proposals WHERE id = ?', (proposal_id,)).fetchone()
        if not proposal:
            raise LookupError('Proposal not found.')
        if revision != proposal['revision']:
            raise StaleProposal('The reviewed proposal revision is no longer current.')
        existing = db.execute('SELECT * FROM transfers WHERE proposal_id = ?', (proposal_id,)).fetchone()
        if existing:
            return dict(existing)
        version = db.execute('SELECT version FROM plan').fetchone()['version']
        if version != proposal['plan_version']:
            raise StaleProposal('The plan changed after this proposal was calculated. Analyze the email again.')

        draft = json.loads(proposal['draft'])
        order_id = f'TO-{1001 + db.execute("SELECT COUNT(*) FROM transfers").fetchone()[0]}'
        db.execute('''INSERT INTO transfers (id, proposal_id, po_line_id, sku, source, destination, quantity, ship_date, arrival_date)
                   VALUES (:id, :proposal_id, :po_line_id, :sku, :source, :destination, :quantity, :ship_date, :arrival_date)''',
                   {**draft, 'id': order_id, 'proposal_id': proposal_id})
        case = db.execute('SELECT trace FROM cases WHERE id = ?', (proposal['case_id'],)).fetchone()
        trace = json.loads(case['trace'])
        add_trace(trace, 'Approval and ERP write', 'applied', started, order_id=order_id)
        db.execute("UPDATE cases SET status = 'applied', note = ?, trace = ? WHERE id = ?",
                   (f'{order_id} is scheduled in the mock ERP.', json.dumps(trace), proposal['case_id']))
        db.execute('UPDATE plan SET version = version + 1 WHERE id = 1')
        return dict(db.execute('SELECT * FROM transfers WHERE id = ?', (order_id,)).fetchone())


def get_case(store, case_id):
    with store.connect() as db:
        db.execute('BEGIN')
        row = db.execute('''SELECT cases.*, messages.body, messages.received_at, matches.snapshot,
                              scenarios.result, proposals.id AS proposal_id, proposals.revision, proposals.draft,
                              proposals.plan_version, transfers.id AS transfer_id, plan.version AS current_version
                            FROM cases JOIN messages ON cases.message_id = messages.id
                            LEFT JOIN matches ON matches.case_id = cases.id LEFT JOIN scenarios ON scenarios.case_id = cases.id
                            LEFT JOIN proposals ON proposals.case_id = cases.id LEFT JOIN transfers ON transfers.proposal_id = proposals.id
                            CROSS JOIN plan WHERE cases.id = ?''', (case_id,)).fetchone()
    if not row:
        raise LookupError('Case not found.')
    result = dict(row)
    for field in ('claim', 'trace', 'snapshot', 'result', 'draft'):
        result[field] = json.loads(result[field]) if result[field] else None
    if result['status'] == 'transfer_ready' and result['plan_version'] != result['current_version']:
        result.update(status='stale', note='The current plan changed. Analyze this email again before approving.')
    return result
