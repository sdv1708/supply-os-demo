import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from transferdesk import llm
from transferdesk.app import create_app
from transferdesk.chat import run_chat
from transferdesk.evals import _eval_case_item
from transferdesk.extraction import Claim
from transferdesk.operations import mailbox
from transferdesk.ops import record_telemetry, telemetry_summary
from transferdesk.store import Store, insert_transfer, next_sequence_id
from transferdesk.workflow import ingest


class SecurityAndArchitectureTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(temporary) / 'sec.sqlite3'
        self.enterContext(patch.dict(os.environ, {'OPENAI_API_KEY': ''}))
        self.client = self.enterContext(TestClient(create_app(self.db_path)))

    def test_llm_url_validation_blocks_host_spoofing_and_bad_schemes(self):
        with patch.dict(os.environ, {'LLM_BASE_URL': 'https://evil.example/api.openai.com/v1'}):
            self.assertFalse(llm.is_openai_url())
            self.assertEqual(llm.provider_name(), 'openai-compatible')

        with patch.dict(os.environ, {'LLM_BASE_URL': 'https://api.openai.com.evil.example/v1'}):
            self.assertFalse(llm.is_openai_url())
            self.assertEqual(llm.provider_name(), 'openai-compatible')

        with patch.dict(os.environ, {'LLM_BASE_URL': 'https://openrouter.ai.evil.example/api/v1'}):
            self.assertEqual(llm.provider_name(), 'openai-compatible')

        with patch.dict(os.environ, {'LLM_BASE_URL': 'https://api.openai.com/v1'}):
            self.assertTrue(llm.is_openai_url())
            self.assertEqual(llm.provider_name(), 'openai')

        for bad_url in ('file:///etc/passwd', 'ftp://api.openai.com/v1', 'javascript:alert(1)', 'not-a-url'):
            with self.subTest(bad_url=bad_url), patch.dict(os.environ, {'LLM_BASE_URL': bad_url}):
                with self.assertRaises(ValueError):
                    llm.base_url()

    def test_security_headers_and_strict_request_validation(self):
        for path in ('/', '/review', '/ops', '/inventory', '/desk', '/ops/telemetry'):
            res = self.client.get(path)
            self.assertEqual(res.status_code, 200, path)
            self.assertEqual(res.headers.get('x-content-type-options'), 'nosniff')
            self.assertEqual(res.headers.get('x-frame-options'), 'DENY')
            self.assertEqual(res.headers.get('referrer-policy'), 'no-referrer')
            csp = res.headers.get('content-security-policy', '')
            self.assertIn("script-src 'self'", csp)
            self.assertIn("frame-ancestors 'none'", csp)

        # Reject extra fields (mass assignment protection)
        self.assertEqual(self.client.post('/cases', json={'body': 'Hello', 'extra_field': 1}).status_code, 422)
        self.assertEqual(
            self.client.post(f'/chat/{uuid4().hex}/turns', json={
                'turn_id': uuid4().hex, 'message': 'hi', 'injected': True,
            }).status_code,
            422,
        )

        # Reject invalid path IDs
        self.assertEqual(self.client.get('/cases/not-a-hex-id').status_code, 422)
        self.assertEqual(self.client.post('/proposals/not-a-hex-id/approve', json={'revision': 1}).status_code, 422)
        self.assertEqual(self.client.post(f'/chat/{uuid4().hex}/actions/not-hex/approve').status_code, 422)

        # Reject control characters in source_id and ref_id
        self.assertEqual(self.client.post('/cases', json={'body': 'Test', 'source_id': 'bad\r\nid'}).status_code, 422)
        self.assertEqual(
            self.client.post('/ops/feedback', json={
                'ref_type': 'case', 'ref_id': 'bad\nid', 'verdict': 'good',
            }).status_code,
            422,
        )

    def test_inventory_exposes_lanes_and_shared_static_module_serves(self):
        inv = self.client.get('/inventory').json()
        self.assertIn('lanes', inv)
        self.assertEqual(inv['lanes'][0]['lead_days'], 2)
        self.assertEqual(inv['lanes'][0]['unit_cents'], 200)
        shared_js = self.client.get('/static/shared.js')
        self.assertEqual(shared_js.status_code, 200)
        self.assertIn('escapeHtml', shared_js.text)
        ops_css = self.client.get('/static/ops.css')
        self.assertEqual(ops_css.status_code, 200)

    def test_sequence_ids_remain_monotonic_after_deletes(self):
        store = Store(self.db_path)
        case = self.client.post('/cases', json={'body': 'PO 2724 will arrive December 13, 2026.'}).json()
        approved = self.client.post(f"/proposals/{case['proposal_id']}/approve", json={'revision': 1}).json()
        self.assertEqual(approved['id'], 'TO-1001')

        with store.connect() as db:
            # Insert a higher-numbered transfer and delete TO-1001 to simulate historical gap
            case2_id = uuid4().hex
            msg2_id = uuid4().hex
            prop2_id = uuid4().hex
            db.execute('INSERT INTO messages (id, source_id, body) VALUES (?, ?, ?)', (msg2_id, 'seq-2', 'x'))
            db.execute("INSERT INTO cases (id, message_id, status) VALUES (?, ?, 'applied')", (case2_id, msg2_id))
            db.execute('INSERT INTO proposals (id, case_id, revision, plan_version, draft) VALUES (?, ?, 1, 1, ?)',
                       (prop2_id, case2_id, '{}'))
            t2 = insert_transfer(db, {
                'po_line_id': '2724-1', 'sku': 'WHEY-VAN', 'source': 'RNO', 'destination': 'EWR',
                'quantity': 10, 'ship_date': '2026-12-04', 'arrival_date': '2026-12-06',
            }, proposal_id=prop2_id)
            self.assertEqual(t2['id'], 'TO-1002')
            db.execute("DELETE FROM transfers WHERE id = 'TO-1001'")
            self.assertEqual(next_sequence_id(db, 'transfers', 'TO-'), 'TO-1003')

    def test_mailbox_search_handles_wildcards_safely(self):
        store = Store(self.db_path)
        self.assertEqual(mailbox(store, '%%% ___'), [])
        hits = mailbox(store, '2724')
        self.assertGreaterEqual(len(hits), 1)

    def test_run_chat_and_ingest_never_leave_stuck_in_progress_rows(self):
        store = Store(self.db_path)
        thread_id, turn_id = uuid4().hex, uuid4().hex
        with patch('transferdesk.chat.catalog_matches', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                run_chat(store, thread_id, turn_id, 'Check stock')
        with store.connect() as db:
            row = db.execute('SELECT status FROM chat_turns WHERE id = ?', (turn_id,)).fetchone()
        self.assertEqual(row['status'], 'error')

        with patch('transferdesk.workflow.plan_case', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                ingest(store, 'PO 2724 will arrive December 13, 2026.', 'fail-src-1', use_agent=False)
        with store.connect() as db:
            row = db.execute(
                "SELECT cases.status FROM cases JOIN messages ON messages.id = cases.message_id WHERE source_id = 'fail-src-1'"
            ).fetchone()
        self.assertEqual(row['status'], 'analysis_failed')

    def test_telemetry_summary_aggregates_all_rows_beyond_200_and_eval_reads_tokens(self):
        store = Store(self.db_path)
        meta = {
            'provider': 'openai', 'model': 'gpt-4.1-mini', 'latency_ms': 10.0,
            'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15, 'cost_usd': 0.000012,
        }
        with store.connect() as db:
            db.executemany(
                '''INSERT INTO llm_telemetry
                   (id, scope, ref_id, task, provider, model, latency_ms, prompt_tokens, completion_tokens, total_tokens, cost_usd, outcome)
                   VALUES (?, 'case', NULL, 'extraction', 'openai', 'gpt-4.1-mini', 10.0, 10, 5, 15, 0.000012, 'eta_update')''',
                [(uuid4().hex,) for _ in range(210)],
            )
        summary = telemetry_summary(store)
        self.assertEqual(summary['totals']['calls'], 210)
        self.assertEqual(summary['totals']['total_tokens'], 210 * 15)
        self.assertEqual(len(summary['recent_calls']), 25)

        # Verify eval harness reads recorded tokens/cost from llm_telemetry (not empty ContextVar)
        claim = Claim(intent='eta_update', po_number='2724', line=None, sku_hint=None,
                      new_eta='2026-12-13', evidence='PO 2724 will arrive December 13, 2026.', reason=None)

        def fake_post(url, **kwargs):
            return httpx.Response(200, request=httpx.Request('POST', url), json={
                'choices': [{'message': {'content': claim.model_dump_json()}}],
                'usage': {'prompt_tokens': 100, 'completion_tokens': 50, 'total_tokens': 150},
            })

        item = {
            'id': 'case-token-check', 'kind': 'case', 'body': 'PO 2724 will arrive December 13, 2026.',
            'expected_intent': 'eta_update', 'expected_po': '2724', 'expected_eta': '2026-12-13',
            'expected_status': 'transfer_ready', 'expected_draft_qty': 90,
        }
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'test-key', 'EXTRACTION_MODEL': 'gpt-4.1-mini'}), \
             patch('transferdesk.llm.post_json', side_effect=fake_post):
            passed, row = _eval_case_item(store, item)
        self.assertTrue(passed, row)
        self.assertEqual(row['tokens'], 150)
        self.assertIsNotNone(row['cost_usd'])

    def test_failed_provider_calls_are_recorded_in_telemetry(self):
        def unauthorized(url, **kwargs):
            return httpx.Response(401, request=httpx.Request('POST', url), json={'error': {'message': 'expired'}})

        with patch.dict(os.environ, {'OPENAI_API_KEY': 'expired-key', 'LLM_BASE_URL': 'https://api.openai.com/v1'}), \
             patch('transferdesk.llm.post_json', side_effect=unauthorized):
            res = self.client.post('/cases', json={'body': 'PO 2724 will arrive December 13, 2026.'})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()['status'], 'analysis_failed')

        telemetry = self.client.get('/ops/telemetry').json()
        self.assertEqual(telemetry['totals']['calls'], 1)
        self.assertEqual(telemetry['recent_calls'][0]['outcome'], 'provider_error')
        self.assertEqual(telemetry['recent_calls'][0]['task'], 'extraction')

