import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from transferdesk.app import create_app
from transferdesk.extraction import Claim
from transferdesk.store import Store


class TransferFlow(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db_path = Path(temporary.name) / 'test.sqlite3'
        credential = patch.dict(os.environ, {'OPENAI_API_KEY': ''})
        credential.start()
        self.addCleanup(credential.stop)
        self.client = self.enterContext(TestClient(create_app(self.db_path)))

    def submit(self, body, source_id=None):
        response = self.client.post('/cases', json={'body': body, 'source_id': source_id})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def approve(self, case):
        return self.client.post(f"/proposals/{case['proposal_id']}/approve", json={'revision': case['revision']})

    def test_unseen_email_approval_and_second_email(self):
        message = 'We need to revise the inbound booking. Purchase order 2724 will land on 13 December 2026.'
        case = self.submit(message, 'source-1')
        self.assertEqual(case['claim']['evidence'], message.split('booking. ')[1])
        self.assertEqual(case['status'], 'transfer_ready')
        self.assertEqual(case['result']['delayed_shortage'], 90)
        self.assertEqual(case['result']['units_avoided'], 90)
        self.assertEqual(case['draft']['cost_cents'], 18000)
        self.assertEqual(case['draft']['donor_headroom'], 30)
        self.assertEqual(self.submit(message, 'source-1')['id'], case['id'])
        self.assertEqual(self.client.get('/desk').json()['transfers'], [])
        approved = self.approve(case)
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(self.approve(case).json()['id'], approved.json()['id'])
        desk = self.client.get('/desk').json()
        self.assertEqual(len(desk['transfers']), 1)
        self.assertEqual(desk['orders'][0]['eta'], '2026-12-06')

        followup = self.submit('Confirming the ETA for PO 2724 is 2026-12-13.', 'source-2')
        self.assertEqual(followup['status'], 'already_covered')
        self.assertEqual(followup['result']['delayed_shortage'], 0)
        self.assertEqual(followup['result']['existing_transfers'][0]['id'], approved.json()['id'])

    def test_ambiguity_unrelated_and_unmatched_do_not_propose(self):
        examples = [
            ('Our shipment may be delayed until next Friday.', 'needs_review'),
            ('PO 2724 will arrive Dec 11 or Dec 13.', 'needs_review'),
            ('Can you forward a copy of the invoice?', 'unrelated'),
            ('PO 9999 will arrive December 13.', 'needs_review'),
            ('PO 2724 will arrive December 13. PO 9074 will arrive December 14.', 'needs_review'),
        ]
        for body, status in examples:
            with self.subTest(body=body):
                case = self.submit(body)
                self.assertEqual(case['status'], status)
                self.assertIsNone(case['proposal_id'])

    def test_shorter_eta_has_no_impact_and_horizon_is_explicit(self):
        early = self.submit('PO 2724 will now arrive on December 9, 2026.')
        late = self.submit('PO 2724 will now arrive on December 20, 2026.')
        self.assertEqual(early['status'], 'no_impact')
        self.assertEqual(late['status'], 'outside_horizon')

    def test_proposal_becomes_stale_after_other_approval(self):
        first = self.submit('PO 2724 will arrive December 13.')
        second = self.submit('Please schedule delivery for Dec 14, 2026 for PO 2724.')
        self.assertEqual(self.approve(first).status_code, 200)
        self.assertEqual(self.approve(second).status_code, 409)
        response = self.client.get(f"/cases/{second['id']}")
        self.assertEqual(response.json()['status'], 'stale')

    def test_partial_transfer_and_late_lane(self):
        store = Store(self.db_path)
        with store.connect() as db:
            db.execute("UPDATE warehouses SET opening = 90 WHERE id = 'RNO'")
        partial = self.submit('Shipment update: PO 2724 will arrive December 13.')
        self.assertEqual(partial['draft']['quantity'], 30)
        self.assertEqual(partial['result']['remaining_shortage'], 60)
        with store.connect() as db:
            db.execute('UPDATE lanes SET lead_days = 10')
        late = self.submit('Revised ETA for PO 2724 is December 13.')
        self.assertEqual(late['status'], 'no_feasible_transfer')

    def test_unverified_model_date_stops_at_review(self):
        import httpx

        text = 'PO 2724 will arrive December 13, 2026.'
        claim = Claim(intent='eta_update', po_number='2724', line=None, sku_hint=None,
                      new_eta='2026-12-14', evidence=text, reason=None)
        payload = {'choices': [{'message': {'content': claim.model_dump_json()}}]}
        response = httpx.Response(200, request=httpx.Request('POST', 'https://example.invalid'), json=payload)
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'test-only'}), patch('transferdesk.extraction.httpx.post', return_value=response):
            case = self.submit(text)
        self.assertEqual(case['status'], 'needs_review')
        self.assertIsNone(case['proposal_id'])

    def run_with_live_protocol(self, body, decisions, overrides=None):
        import httpx

        claim = Claim(intent='eta_update', po_number='2724', line=None, sku_hint=None,
                      new_eta='2026-12-13', evidence=body, reason=None)
        turns = iter(decisions)
        requests = []

        def reply(_url, **kwargs):
            request = kwargs['json']
            requests.append(json.loads(json.dumps(request)))
            if 'response_format' in request:
                message = {'content': claim.model_dump_json()}
            else:
                name = next(turns)
                schema = next(tool['function']['parameters'] for tool in request['tools'] if tool['function']['name'] == name)
                arguments = {key: field['enum'][0] for key, field in schema['properties'].items()}
                arguments.update((overrides or {}).get(name, {}))
                message = {'content': None, 'tool_calls': [{'type': 'function', 'id': f'call-{len(requests)}',
                            'function': {'name': name, 'arguments': json.dumps(arguments)}}]}
            return httpx.Response(200, request=httpx.Request('POST', 'https://example.invalid'),
                                  json={'choices': [{'message': message}]})

        with patch.dict(os.environ, {'OPENAI_API_KEY': 'test-only'}), patch('transferdesk.extraction.httpx.post', side_effect=reply):
            return self.submit(body), requests

    def test_live_protocol_calls_tools_and_compares_options_before_approval(self):
        case, requests = self.run_with_live_protocol(
            'Update for purchase order 2724: delivery is scheduled for December 13, 2026.',
            ['match_purchase_order', 'simulate_delay', 'draft_transfer'],
        )
        self.assertEqual(case['status'], 'transfer_ready')
        self.assertEqual(case['result']['selected_option'], 'ship_now')
        self.assertEqual([item['remaining_shortage'] for item in case['result']['options']], [0, 60])
        self.assertEqual([item['draft']['cost_cents'] for item in case['result']['options']], [18000, 6000])
        model_calls = [entry for entry in case['trace'] if entry.get('actor') == 'model']
        self.assertEqual([entry['step'] for entry in model_calls], ['match_purchase_order', 'simulate_delay', 'draft_transfer'])
        self.assertEqual([entry['call_id'] for entry in model_calls], ['call-2', 'call-3', 'call-4'])
        self.assertEqual(json.loads(requests[2]['messages'][-1]['content'])['po_line'], '2724-1')
        self.assertEqual(json.loads(requests[3]['messages'][-1]['content'])['keep_plan']['unmet_units'], 90)
        self.assertEqual(self.client.get('/desk').json()['transfers'], [])
        self.assertEqual(self.approve(case).status_code, 200)
        followup, _ = self.run_with_live_protocol('Confirmed arrival for PO 2724 is now December 13, 2026.',
                                                  ['match_purchase_order', 'simulate_delay', 'keep_current_plan'])
        self.assertEqual(followup['status'], 'already_covered')
        self.assertEqual(followup['trace'][-1]['step'], 'keep_current_plan')
        self.assertIsNone(followup['proposal_id'])

    def test_model_can_pause_and_cannot_supply_another_case_id(self):
        case, _ = self.run_with_live_protocol('PO 2724 will arrive on December 13.', ['request_review'])
        self.assertEqual(case['status'], 'needs_review')
        self.assertIsNone(case['proposal_id'])

        case, _ = self.run_with_live_protocol('PO 2724 will be delivered on December 13.', ['match_purchase_order'],
                                              {'match_purchase_order': {'notice_id': 'different-case'}})
        self.assertEqual(case['status'], 'analysis_failed')
        self.assertIsNone(case['proposal_id'])

    def test_model_cannot_draft_against_the_configured_service_priority(self):
        case, _ = self.run_with_live_protocol('We confirm PO 2724 will arrive December 13.',
                                              ['match_purchase_order', 'simulate_delay', 'draft_transfer'],
                                              {'draft_transfer': {'option_id': 'ship_at_first_shortage'}})
        self.assertEqual(case['status'], 'needs_review')
        self.assertIsNone(case['proposal_id'])
        self.assertEqual(case['trace'][-1]['outcome'], 'policy_review')
