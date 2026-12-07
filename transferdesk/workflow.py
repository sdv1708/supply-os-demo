import json
from datetime import date
from time import perf_counter
from uuid import uuid4

from . import llm
from .extraction import ExtractionError, extract
from .ops import record_telemetry, trace_metrics
from .planning import select_option, simulate_delay as calculate_delay, simulation_summary
from .store import insert_transfer, snapshot_for
from .tool_agent import ToolCallError, TransferAgent, tool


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


def request_tool(agent, trace, *tools, store=None, case_id=None):
    started = perf_counter()
    try:
        name, arguments, call_id, meta = agent.choose(*tools)
    except ToolCallError:
        elapsed_ms = round((perf_counter() - started) * 1000, 2)
        if store:
            record_telemetry(store, scope='case', ref_id=case_id, task='agent', meta={
                'provider': llm.provider_name(), 'model': llm.model_for('agent'), 'latency_ms': elapsed_ms,
            }, outcome='tool_error')
        add_trace(trace, 'Model tool selection', 'tool_error', started, mode=llm.model_for('agent'))
        raise
    if store and meta:
        record_telemetry(store, scope='case', ref_id=case_id, task='agent', meta=meta, outcome=name)
    details = {'actor': 'model', 'call_id': call_id, **trace_metrics(meta, fallback_model=llm.model_for('agent'))}
    if name == 'request_review':
        add_trace(trace, name, 'needs_review', started, **details)
    return name, arguments, started, details


def save_plan(store, case_id, snapshot, result, trace, *, review_note=None):
    outcome = result['outcome'] if review_note is None else 'needs_review'
    if review_note:
        result = {**result, 'draft': None, 'mitigated': None, 'selected_option': None,
                  'remaining_shortage': result['delayed_shortage'], 'units_avoided': 0}
    with store.connect() as db:
        db.execute('INSERT INTO scenarios VALUES (?, ?)', (case_id, json.dumps(result)))
        if result['draft']:
            db.execute('INSERT INTO proposals VALUES (?, ?, 1, ?, ?)',
                       (uuid4().hex, case_id, snapshot['version'], json.dumps(result['draft'])))
        db.execute('UPDATE cases SET status = ?, note = ?, trace = ? WHERE id = ?',
                   (outcome, review_note or OUTCOMES[outcome], json.dumps(trace), case_id))
    return case_id


def plan_case(store, case_id, claim, trace, *, use_agent=True):
    agent = TransferAgent(case_id, claim) if use_agent and llm.model_for('agent') != 'local rules' else None
    started, details = perf_counter(), {'actor': 'backend'}
    try:
        if agent:
            name, arguments, started, details = request_tool(agent, trace, tool(
                'match_purchase_order', 'Resolve the validated notice to one purchase order in the current plan.', notice_id=[case_id],
            ), store=store, case_id=case_id)
            if name == 'request_review':
                return finish(store, case_id, 'needs_review', 'The agent requested a review before matching the order.', trace)
            case_reference = arguments['notice_id']
        else:
            case_reference = case_id

        match = match_purchase_order(store, case_reference)
        add_trace(trace, 'match_purchase_order', match['status'], started, po_line=match.get('po_line'), **details)
        if match['status'] != 'matched':
            return finish(store, case_id, 'needs_review', 'The claim could not be matched to one purchase-order line.', trace)

        started = perf_counter()
        if agent:
            agent.return_result(match)
            name, arguments, started, details = request_tool(agent, trace, tool(
                'simulate_delay', 'Measure unmet demand and compare feasible transfer times against keeping the plan.',
                match_id=[match['match_id']],
            ), store=store, case_id=case_id)
            if name == 'request_review':
                return finish(store, case_id, 'needs_review', 'The agent requested a review before running the simulation.', trace)
            match_reference = arguments['match_id']
        else:
            match_reference = match['match_id']

        snapshot, result = simulate_delay(store, match_reference)
        add_trace(trace, 'simulate_delay', result['outcome'], started, plan_version=snapshot['version'], **details)

        if agent:
            agent.return_result(simulation_summary(result))
            if result['options']:
                decision_tools = [tool('draft_transfer', 'Draft the selected feasible option for human approval. This tool cannot create an order.',
                                       option_id=[option['id'] for option in result['options']])]
            elif result['outcome'] == 'outside_horizon':
                decision_tools = []
            else:
                decision_tools = [tool('keep_current_plan', 'Close the analysis with the existing plan and the simulation’s reason.')]
            name, arguments, started, details = request_tool(agent, trace, *decision_tools, store=store, case_id=case_id)
            if name == 'request_review':
                return save_plan(store, case_id, snapshot, result, trace,
                                 review_note=f"{OUTCOMES[result['outcome']]} The agent requested review.")
            if name == 'draft_transfer':
                selected = next(option for option in result['options'] if option['id'] == arguments['option_id'])
                if selected['id'] != result['selected_option']:
                    add_trace(trace, name, 'policy_review', started, option=selected['id'], **details)
                    return save_plan(store, case_id, snapshot, result, trace,
                                     review_note='The agent’s choice differed from the configured service and cost priorities.')
                result = select_option(result, selected)
            add_trace(trace, name, result['outcome'], started, option=result['selected_option'], **details)
    except ToolCallError as exc:
        return finish(store, case_id, 'analysis_failed', str(exc), trace)

    return save_plan(store, case_id, snapshot, result, trace)


def ingest(store, body, source_id, *, use_agent=True, supplier_mail_id=None):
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
        if supplier_mail_id:
            db.execute('INSERT INTO case_mail_sources VALUES (?, ?)', (case_id, supplier_mail_id))

    trace = []
    started = perf_counter()
    try:
        try:
            extracted = extract(body, as_of)
        except ExtractionError as exc:
            elapsed_ms = round((perf_counter() - started) * 1000, 2)
            record_telemetry(store, scope='case', ref_id=case_id, task='extraction', meta={
                'provider': llm.provider_name(), 'model': llm.model_for('extraction'), 'latency_ms': elapsed_ms,
            }, outcome='provider_error')
            add_trace(trace, 'Email extraction', 'provider_error', started, mode=llm.model_for('extraction'))
            return finish(store, case_id, 'analysis_failed', str(exc), trace)
        claim, meta = extracted.claim, extracted.meta
        if meta:
            record_telemetry(store, scope='case', ref_id=case_id, task='extraction', meta=meta, outcome=claim.intent)
        add_trace(trace, 'Email extraction', claim.intent, started,
                  **trace_metrics(meta, fallback_model=llm.model_for('extraction')))
        with store.connect() as db:
            db.execute('UPDATE cases SET claim = ? WHERE id = ?', (claim.model_dump_json(), case_id))
        if claim.intent != 'eta_update':
            return finish(store, case_id, claim.intent, claim.reason, trace)
        return plan_case(store, case_id, claim, trace, use_agent=use_agent)
    except Exception:
        finish(store, case_id, 'analysis_failed', 'An unexpected error prevented completing analysis.', trace)
        raise


def finish(store, case_id, status, note, trace):
    with store.connect() as db:
        db.execute('UPDATE cases SET status = ?, note = ?, trace = ? WHERE id = ?', (status, note, json.dumps(trace), case_id))
    return case_id


def approve(store, proposal_id, revision):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        return schedule_transfer(db, proposal_id, revision)


def schedule_transfer(db, proposal_id, revision):
    started = perf_counter()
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
    transfer = insert_transfer(db, draft, proposal_id=proposal_id)
    order_id = transfer['id']
    case = db.execute('SELECT trace FROM cases WHERE id = ?', (proposal['case_id'],)).fetchone()
    trace = json.loads(case['trace'])
    add_trace(trace, 'Approval and ERP write', 'applied', started, order_id=order_id)
    db.execute("UPDATE cases SET status = 'applied', note = ?, trace = ? WHERE id = ?",
               (f'{order_id} is scheduled in the mock ERP.', json.dumps(trace), proposal['case_id']))
    return transfer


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
