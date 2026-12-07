import json
from uuid import uuid4

from . import llm


def trace_metrics(meta: dict | None, *, fallback_model: str | None = None) -> dict:
    """Extract normalized model/token/cost fields for trace and activity records."""
    details: dict = {}
    if meta:
        details['mode'] = meta['model']
        if meta.get('total_tokens') is not None:
            details['tokens'] = meta['total_tokens']
        if meta.get('cost_usd') is not None:
            details['cost_usd'] = meta['cost_usd']
    elif fallback_model is not None:
        details['mode'] = fallback_model
    return details


def record_telemetry(store, *, scope: str, ref_id: str | None, task: str, meta: dict | None, outcome: str) -> None:
    if not meta:
        return
    with store.connect() as db:
        db.execute(
            '''INSERT INTO llm_telemetry
               (id, scope, ref_id, task, provider, model, latency_ms, prompt_tokens, completion_tokens, total_tokens, cost_usd, outcome)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (
                uuid4().hex,
                scope,
                ref_id,
                task,
                meta['provider'],
                meta['model'],
                meta['latency_ms'],
                meta.get('prompt_tokens'),
                meta.get('completion_tokens'),
                meta.get('total_tokens'),
                meta.get('cost_usd'),
                outcome,
            ),
        )


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    index = int(round((len(sorted_values) - 1) * pct))
    return round(sorted_values[index], 2)


def telemetry_summary(store) -> dict:
    with store.connect() as db:
        db.execute('BEGIN')
        metric_rows = db.execute(
            'SELECT model, provider, latency_ms, prompt_tokens, completion_tokens, total_tokens, cost_usd FROM llm_telemetry'
        ).fetchall()
        recent_calls = [dict(row) for row in db.execute(
            'SELECT * FROM llm_telemetry ORDER BY created_at DESC, rowid DESC LIMIT 25'
        )]
        case_rows = db.execute('SELECT status, COUNT(*) AS n FROM cases GROUP BY status').fetchall()
        action_rows = db.execute('SELECT status, COUNT(*) AS n FROM chat_actions GROUP BY status').fetchall()
        rejected_tools = db.execute(
            """SELECT COUNT(*) FROM chat_turns, json_each(chat_turns.activity)
               WHERE chat_turns.activity != '[]' AND json_extract(json_each.value, '$.outcome') = 'rejected'"""
        ).fetchone()[0]
        feedback_rows = [dict(row) for row in db.execute(
            'SELECT * FROM operator_feedback ORDER BY created_at DESC, rowid DESC LIMIT 20'
        )]
        feedback_count = db.execute('SELECT COUNT(*) FROM operator_feedback').fetchone()[0]

    latencies = sorted(float(row['latency_ms']) for row in metric_rows)
    prompt_tokens = sum(row['prompt_tokens'] or 0 for row in metric_rows)
    completion_tokens = sum(row['completion_tokens'] or 0 for row in metric_rows)
    total_tokens = sum(row['total_tokens'] or 0 for row in metric_rows)
    costs = [row['cost_usd'] for row in metric_rows if row['cost_usd'] is not None]

    by_model_map: dict[tuple[str, str], dict] = {}
    for row in metric_rows:
        key = (row['model'], row['provider'])
        entry = by_model_map.setdefault(key, {
            'model': row['model'],
            'provider': row['provider'],
            'calls': 0,
            'latencies': [],
            'total_tokens': 0,
            'cost_usd': 0.0,
            'has_cost': False,
        })
        entry['calls'] += 1
        entry['latencies'].append(float(row['latency_ms']))
        entry['total_tokens'] += row['total_tokens'] or 0
        if row['cost_usd'] is not None:
            entry['cost_usd'] += row['cost_usd']
            entry['has_cost'] = True

    by_model = []
    for entry in by_model_map.values():
        model_lat = sorted(entry['latencies'])
        by_model.append({
            'model': entry['model'],
            'provider': entry['provider'],
            'calls': entry['calls'],
            'avg_latency_ms': round(sum(model_lat) / len(model_lat), 2),
            'p95_latency_ms': _percentile(model_lat, 0.95),
            'total_tokens': entry['total_tokens'],
            'cost_usd': round(entry['cost_usd'], 6) if entry['has_cost'] else None,
        })

    case_counts = {row['status']: row['n'] for row in case_rows}
    action_counts = {row['status']: row['n'] for row in action_rows}

    return {
        'routing': llm.routing_summary(),
        'totals': {
            'calls': len(metric_rows),
            'avg_latency_ms': round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
            'p50_latency_ms': _percentile(latencies, 0.50),
            'p95_latency_ms': _percentile(latencies, 0.95),
            'prompt_tokens': prompt_tokens,
            'completion_tokens': completion_tokens,
            'total_tokens': total_tokens,
            'cost_usd': round(sum(costs), 6) if costs else None,
        },
        'by_model': by_model,
        'guardrails': {
            'cases_by_status': case_counts,
            'needs_review': case_counts.get('needs_review', 0),
            'stale_proposals_blocked': case_counts.get('stale', 0) + action_counts.get('stale', 0),
            'approved_erp_writes': case_counts.get('applied', 0) + action_counts.get('applied', 0),
            'rejected_tool_calls': rejected_tools,
            'actions_by_status': action_counts,
        },
        'recent_calls': recent_calls,
        'feedback_count': feedback_count,
        'recent_feedback': [
            {**row, 'payload': json.loads(row['payload'])}
            for row in feedback_rows
        ],
    }


def _snapshot_for_feedback(db, ref_type: str, ref_id: str) -> dict:
    if ref_type == 'case':
        row = db.execute(
            '''SELECT cases.id, cases.status, cases.note, cases.claim, messages.body
               FROM cases JOIN messages ON messages.id = cases.message_id WHERE cases.id = ?''',
            (ref_id,),
        ).fetchone()
        if row:
            return {
                'status': row['status'],
                'note': row['note'],
                'claim': json.loads(row['claim']) if row['claim'] else None,
                'body': row['body'],
            }
    elif ref_type == 'turn':
        row = db.execute('SELECT id, message, reply, status, sources FROM chat_turns WHERE id = ?', (ref_id,)).fetchone()
        if row:
            return {
                'message': row['message'],
                'reply': row['reply'],
                'status': row['status'],
                'sources': json.loads(row['sources']),
            }
    elif ref_type == 'scenario':
        row = db.execute('SELECT id, result FROM promotion_scenarios WHERE id = ?', (ref_id,)).fetchone()
        if row:
            return {'result': json.loads(row['result'])}
    elif ref_type == 'action':
        row = db.execute('SELECT id, kind, status, payload, receipt FROM chat_actions WHERE id = ?', (ref_id,)).fetchone()
        if row:
            return {
                'kind': row['kind'],
                'status': row['status'],
                'payload': json.loads(row['payload']),
                'receipt': json.loads(row['receipt']) if row['receipt'] else None,
            }
    return {'ref_type': ref_type, 'ref_id': ref_id}


def record_feedback(store, *, ref_type: str, ref_id: str, verdict: str, reason: str | None = None, notes: str | None = None) -> dict:
    feedback_id = uuid4().hex
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        payload = _snapshot_for_feedback(db, ref_type, ref_id)
        db.execute(
            'INSERT INTO operator_feedback (id, ref_type, ref_id, verdict, reason, notes, payload) VALUES (?, ?, ?, ?, ?, ?, ?)',
            (feedback_id, ref_type, ref_id, verdict, reason, notes, json.dumps(payload)),
        )
        row = dict(db.execute('SELECT * FROM operator_feedback WHERE id = ?', (feedback_id,)).fetchone())
    return {**row, 'payload': json.loads(row['payload'])}


def export_feedback_jsonl(store) -> str:
    with store.connect() as db:
        rows = db.execute('SELECT * FROM operator_feedback ORDER BY created_at DESC, rowid DESC').fetchall()
    lines = []
    for row in rows:
        payload = json.loads(row['payload'])
        entry = {
            'id': f"feedback-{row['id'][:8]}",
            'kind': 'case' if row['ref_type'] == 'case' else 'feedback',
            'ref_type': row['ref_type'],
            'ref_id': row['ref_id'],
            'verdict': row['verdict'],
            'reason': row['reason'],
            'notes': row['notes'],
            'created_at': row['created_at'],
            'snapshot': payload,
        }
        lines.append(json.dumps(entry))
    return '\n'.join(lines) + ('\n' if lines else '')
