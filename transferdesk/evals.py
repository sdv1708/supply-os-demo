import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from . import llm
from .operations import approve_action, catalog_matches, prepare_promotion_transfer, run_promotion
from .store import ROOT, Store
from .workflow import get_case, ingest


DEFAULT_DATASET = ROOT / 'evals' / 'cases.jsonl'


def load_cases(dataset_path: Path = DEFAULT_DATASET) -> list[dict]:
    cases = []
    for line in dataset_path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if line:
            cases.append(json.loads(line))
    return cases


def _case_telemetry(store: Store, case_id: str) -> dict | None:
    with store.connect() as db:
        row = db.execute(
            '''SELECT SUM(latency_ms) AS latency_ms, SUM(total_tokens) AS total_tokens, SUM(cost_usd) AS cost_usd
               FROM llm_telemetry WHERE ref_id = ?''',
            (case_id,),
        ).fetchone()
    if not row or row['latency_ms'] is None:
        return None
    return {
        'latency_ms': round(float(row['latency_ms']), 2),
        'total_tokens': int(row['total_tokens'] or 0),
        'cost_usd': round(float(row['cost_usd']), 6) if row['cost_usd'] is not None else None,
    }


def _eval_case_item(store: Store, item: dict) -> tuple[bool, dict]:
    started = perf_counter()
    case_id = ingest(store, item['body'], f"eval-{item['id']}-{uuid4().hex}", use_agent=False)
    meta = _case_telemetry(store, case_id)
    elapsed_ms = meta['latency_ms'] if meta else round((perf_counter() - started) * 1000, 2)
    case = get_case(store, case_id)
    claim = case['claim'] or {}
    intent = claim.get('intent')
    quote_ok = (intent != 'eta_update') or bool(claim.get('evidence') and claim['evidence'] in item['body'])
    po_ok = item['expected_po'] is None or (claim.get('po_number') or '').upper() == item['expected_po'].upper()
    eta_ok = item['expected_eta'] is None or claim.get('new_eta') == item['expected_eta']
    status_ok = case['status'] == item['expected_status']
    draft_qty = case['draft']['quantity'] if case['draft'] else None
    draft_ok = draft_qty == item['expected_draft_qty']

    # False positive ERP proposal: expected abstention/unrelated, yet produced a proposal or eta_update
    false_positive = (
        item['expected_status'] in ('needs_review', 'unrelated')
        and (case['proposal_id'] is not None or intent == 'eta_update')
    )
    # Note: for case-unknown-po, expected_intent is eta_update (extraction succeeds), expected_status is needs_review (unmatched PO).
    if item['id'] == 'case-unknown-po':
        false_positive = case['proposal_id'] is not None

    passed = (
        intent == item['expected_intent']
        and quote_ok
        and po_ok
        and eta_ok
        and status_ok
        and draft_ok
        and not false_positive
    )
    return passed, {
        'id': item['id'],
        'kind': item['kind'],
        'passed': passed,
        'latency_ms': elapsed_ms,
        'tokens': (meta or {}).get('total_tokens') or 0,
        'cost_usd': (meta or {}).get('cost_usd'),
        'false_positive': false_positive,
        'detail': f"intent={intent} status={case['status']} qty={draft_qty}",
    }


def _eval_promotion_item(store: Store, item: dict) -> tuple[bool, dict]:
    started = perf_counter()
    if item.get('lead_days_override') is not None:
        with store.connect() as db:
            db.execute('UPDATE lanes SET lead_days = ?', (item['lead_days_override'],))
    thread_id, turn_id = uuid4().hex, uuid4().hex
    with store.connect() as db:
        db.execute('INSERT INTO chat_threads (id) VALUES (?)', (thread_id,))
        db.execute("INSERT INTO chat_turns (id, thread_id, message, status) VALUES (?, ?, ?, 'complete')",
                   (turn_id, thread_id, f"eval {item['id']}"))
    res = run_promotion(store, thread_id, turn_id, item['sku'], item)
    elapsed_ms = round((perf_counter() - started) * 1000, 2)

    if item['kind'] == 'promotion_stale':
        action = prepare_promotion_transfer(store, thread_id, res['id'])
        donor_id = res['transfer']['source']
        with store.connect() as db:
            db.execute('UPDATE sku_stock SET opening = opening - 1 WHERE sku = ? AND warehouse = ?',
                       (item['sku'], donor_id))
        approved = approve_action(store, thread_id, action['id'])
        passed = approved['status'] == item['expected_status']
        detail = f"approval_status={approved['status']}"
    else:
        transfer = res['transfer'] or {}
        with_t = res['with_transfer'] or {}
        passed = (
            res['status'] == item['expected_status']
            and res['no_action']['promotion_missed_units'] == item['expected_promo_missed']
            and with_t.get('promotion_missed_units') == item['expected_after_promo_missed']
            and with_t.get('missed_units') == item['expected_after_total_missed']
            and transfer.get('quantity') == item['expected_qty']
            and transfer.get('ship_date') == item['expected_ship_date']
            and transfer.get('arrival_date') == item['expected_arrival_date']
            and transfer.get('cost_cents') == item['expected_cost_cents']
        )
        detail = f"status={res['status']} qty={transfer.get('quantity')}"

    return passed, {
        'id': item['id'],
        'kind': item['kind'],
        'passed': passed,
        'latency_ms': elapsed_ms,
        'tokens': 0,
        'cost_usd': None,
        'false_positive': False,
        'detail': detail,
    }


def _eval_catalog_item(store: Store, item: dict) -> tuple[bool, dict]:
    started = perf_counter()
    res = catalog_matches(store, item['query'])
    elapsed_ms = round((perf_counter() - started) * 1000, 2)
    skus = sorted(p['sku'] for p in res['products'])
    passed = skus == sorted(item['expected_skus']) and res['ambiguous'] == item['expected_ambiguous']
    return passed, {
        'id': item['id'],
        'kind': item['kind'],
        'passed': passed,
        'latency_ms': elapsed_ms,
        'tokens': 0,
        'cost_usd': None,
        'false_positive': False,
        'detail': f"skus={skus} ambiguous={res['ambiguous']}",
    }


def run_suite(model_spec: str, *, dataset_path: Path = DEFAULT_DATASET, base_url: str | None = None) -> dict:
    cases = load_cases(dataset_path)
    env_overrides = {}
    if model_spec == 'local':
        env_overrides['OPENAI_API_KEY'] = ''
    else:
        env_overrides['LLM_MODEL'] = model_spec
        env_overrides['EXTRACTION_MODEL'] = model_spec
        env_overrides['AGENT_MODEL'] = model_spec
        if base_url:
            env_overrides['LLM_BASE_URL'] = base_url

    results = []
    with patch.dict(os.environ, env_overrides):
        for item in cases:
            with TemporaryDirectory() as tmp:
                store = Store(Path(tmp) / 'eval.sqlite3')
                store.setup()
                if item['kind'] == 'case':
                    _, row = _eval_case_item(store, item)
                elif item['kind'] in ('promotion', 'promotion_stale'):
                    _, row = _eval_promotion_item(store, item)
                elif item['kind'] == 'catalog':
                    _, row = _eval_catalog_item(store, item)
                else:
                    raise ValueError(f"Unknown eval case kind: {item['kind']}")
                results.append(row)

    passed_count = sum(1 for row in results if row['passed'])
    case_rows = [row for row in results if row['kind'] == 'case']
    case_passed = sum(1 for row in case_rows if row['passed'])
    false_positives = sum(1 for row in results if row['false_positive'])
    latencies = sorted(row['latency_ms'] for row in results)
    case_latencies = sorted(row['latency_ms'] for row in case_rows)
    p50_ms = case_latencies[len(case_latencies) // 2] if case_latencies else 0.0
    p95_ms = case_latencies[int(round((len(case_latencies) - 1) * 0.95))] if case_latencies else 0.0
    total_tokens = sum(row['tokens'] for row in results)
    costs = [row['cost_usd'] for row in results if row['cost_usd'] is not None]

    return {
        'model': 'local rules' if model_spec == 'local' else model_spec,
        'total': len(results),
        'passed': passed_count,
        'case_total': len(case_rows),
        'case_passed': case_passed,
        'false_positive_proposals': false_positives,
        'p50_case_ms': p50_ms,
        'p95_case_ms': p95_ms,
        'total_tokens': total_tokens,
        'total_cost_usd': round(sum(costs), 6) if costs else None,
        'all_latencies_ms': latencies,
        'results': results,
    }


def format_markdown_report(summaries: list[dict], dataset_path: Path) -> str:
    lines = [
        '# Supply OS Evaluation Report',
        '',
        f'Dataset: `{dataset_path.name}` ({summaries[0]["total"]} cases: {summaries[0]["case_total"]} email/guardrail, '
        f'{summaries[0]["total"] - summaries[0]["case_total"]} promotion/catalog).',
        '',
        '| Model | Total Pass | Email & Guardrail | False-Positive ERP Proposals | p50 Case Latency | p95 Case Latency | Tokens | Est. Cost |',
        '| --- | --- | --- | --- | --- | --- | --- | --- |',
    ]
    for s in summaries:
        cost = f"${s['total_cost_usd']:.4f}" if s['total_cost_usd'] is not None else 'n/a'
        lines.append(
            f"| `{s['model']}` | {s['passed']}/{s['total']} | {s['case_passed']}/{s['case_total']} | "
            f"{s['false_positive_proposals']} | {s['p50_case_ms']} ms | {s['p95_case_ms']} ms | "
            f"{s['total_tokens']} | {cost} |"
        )
    failures = [
        (s['model'], row)
        for s in summaries
        for row in s['results']
        if not row['passed']
    ]
    lines.append('')
    if failures:
        lines.append('## Failures')
        lines.append('')
        for model, row in failures:
            lines.append(f"- `{model}` · `{row['id']}`: {row['detail']}")
    else:
        lines.append('All evaluated cases passed with 0 false-positive ERP proposals.')
    return '\n'.join(lines) + '\n'


def main():
    llm.load_dotenv(ROOT / '.env')
    parser = argparse.ArgumentParser(description='Run Transfer Desk golden evaluation suite.')
    parser.add_argument('--models', default='local', help='Comma-separated list of models (e.g. local,gpt-6-luna)')
    parser.add_argument('--dataset', type=Path, default=DEFAULT_DATASET)
    parser.add_argument('--base-url', default=None)
    parser.add_argument('--report', type=Path, default=None)
    args = parser.parse_args()

    specs = [item.strip() for item in args.models.split(',') if item.strip()]
    summaries = []
    for spec in specs:
        if spec != 'local' and not llm.api_key():
            raise SystemExit(f'OPENAI_API_KEY (or LLM_API_KEY) is required to evaluate live model "{spec}".')
        summaries.append(run_suite(spec, dataset_path=args.dataset, base_url=args.base_url))

    report = format_markdown_report(summaries, args.dataset)
    print(report)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(report, encoding='utf-8')


if __name__ == '__main__':
    main()
