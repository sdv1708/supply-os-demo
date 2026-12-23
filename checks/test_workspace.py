import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from transferdesk.app import create_app
from transferdesk.llm import LLMResponse
from transferdesk.store import Store


class Workspace(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(temporary) / 'workspace.sqlite3'
        self.client = self.enterContext(TestClient(create_app(self.db_path)))
        self.thread = uuid4().hex
        self.enterContext(patch.dict('os.environ', {'OPENAI_API_KEY': ''}))

    def chat(self, message, tools, thread=None, view_sku=None):
        def response(messages, **settings):
            self.assertFalse(settings['parallel_tool_calls'])
            if not steps:
                return LLMResponse(message={'content': 'I checked the workspace.', 'tool_calls': []}, meta=None)
            name, args = steps.pop(0)
            if callable(args):
                args = args(json.loads(messages[-1]['content']))
            return LLMResponse(
                message={'content': None, 'tool_calls': [{'type': 'function', 'id': f'call-{len(steps)}',
                         'function': {'name': name, 'arguments': json.dumps(args)}}]},
                meta=None,
            )

        steps = list(tools)
        with patch('transferdesk.llm.model_for', side_effect=lambda task='default': 'stub-model' if task == 'agent' else 'local rules'), \
             patch('transferdesk.llm.complete', side_effect=response):
            response = self.client.post(f'/chat/{thread or self.thread}/turns',
                                        json={'turn_id': uuid4().hex, 'message': message, 'view_sku': view_sku})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(steps)
        return response.json()

    def draft_dispatch(self):
        return self.chat('Find the ETA update and prepare a dispatch.', [
            ('search_inbox', {'query': '2724'}),
            ('read_email', lambda emails: {'message_id': emails[0]['id']}),
            ('analyze_delay', lambda email: {'message_id': email['id']}),
            ('draft_dispatch', lambda result: {'reference': result['case_id']}),
        ])

    def test_chat_retrieves_evidence_and_dispatch_updates_inventory_only_after_approval(self):
        view = self.draft_dispatch()
        self.assertEqual(view['turns'][0]['sources'][0]['id'], 'mail-2724-delay')
        self.assertNotIn('activity', view['turns'][0])
        action = view['actions'][0]
        self.assertEqual(action['status'], 'pending')
        self.assertEqual(action['payload']['quantity'], 90)
        inventory = self.client.get('/inventory').json()
        self.assertEqual(inventory['transfers'], [])
        approval = f"/chat/{self.thread}/actions/{action['id']}/approve"
        self.assertEqual(self.client.post(f"/chat/{uuid4().hex}/actions/{action['id']}/approve").status_code, 404)
        receipt = self.client.post(approval).json()['receipt']
        self.assertEqual(receipt['status'], 'in_transit')
        self.assertEqual(self.client.post(approval).json()['receipt'], receipt)
        inventory = self.client.get('/inventory').json()
        locations = {row['id']: row for row in inventory['warehouses']}
        self.assertEqual(locations['RNO']['on_hand'], 90)
        self.assertEqual(locations['EWR']['on_hand'], 180)
        self.assertEqual(locations['EWR']['in_transit'], 90)
        self.assertEqual(locations['RNO']['reserved'], 0)
        self.assertEqual(len(inventory['transfers']), 1)
        self.assertEqual(len(self.client.get(f'/chat/{self.thread}/activity').json()['turns'][0]['activity']), 4)

    def test_followup_reuses_mail_reference_and_send_approval_creates_one_outbox_message(self):
        self.chat('Find the delay email.', [('search_inbox', {'query': '2724'}),
                                         ('read_email', lambda emails: {'message_id': emails[0]['id']})])
        state = self.chat('Confirm we got that email.', [('draft_supplier_reply', {
            'message_id': 'mail-2724-delay', 'subject': 'Re: PO 2724', 'body': 'Thanks, we received the new ETA.'
        })])
        self.assertEqual(len(state['turns']), 2)
        action = state['actions'][0]
        self.assertEqual(action['payload']['recipient'], 'maya@summitnutrition.example')
        self.assertEqual(self.client.get('/mailbox').json()['outbox'], [])
        approval = f"/chat/{self.thread}/actions/{action['id']}/approve"
        first = self.client.post(approval).json()['receipt']
        self.assertEqual(first, self.client.post(approval).json()['receipt'])
        self.assertEqual(first['status'], 'mock_sent')
        self.assertEqual(len(self.client.get('/mailbox').json()['outbox']), 1)

    def test_an_unread_email_cannot_be_used_to_draft_an_action(self):
        state = self.chat('Email the supplier.', [('draft_supplier_reply', {
            'message_id': 'mail-2724-delay', 'subject': 'Update', 'body': 'Hello'
        })])
        self.assertEqual(state['actions'], [])
        activity = self.client.get(f'/chat/{self.thread}/activity').json()['turns'][0]['activity']
        self.assertEqual(activity[0]['outcome'], 'rejected')

    def test_covering_scheduled_transfer_can_be_dispatched_without_creating_a_second_order(self):
        case = self.client.post('/cases', json={'body': 'PO 2724 will arrive on December 13, 2026.'}).json()
        scheduled = self.client.post(f"/proposals/{case['proposal_id']}/approve", json={'revision': 1}).json()
        before = self.client.get('/inventory').json()['warehouses']
        self.assertEqual(sum(row['on_hand'] for row in before), 360)
        self.assertEqual(sum(row['available'] for row in before), 270)
        self.assertEqual(sum(row['reserved'] for row in before), 90)

        def dispatch_existing(result):
            self.assertEqual(result['status'], 'already_covered')
            self.assertEqual(result['related_transfers'][0]['state'], 'scheduled')
            return {'reference': result['related_transfers'][0]['id']}

        view = self.chat('Find the latest supplier update and prepare the covering transfer for dispatch.', [
            ('search_inbox', {'query': '2724'}),
            ('read_email', lambda emails: {'message_id': emails[0]['id']}),
            ('analyze_delay', lambda email: {'message_id': email['id']}),
            ('draft_dispatch', dispatch_existing),
        ])
        receipt = self.client.post(f"/chat/{self.thread}/actions/{view['actions'][0]['id']}/approve").json()['receipt']
        self.assertEqual(receipt['id'], scheduled['id'])
        after = self.client.get('/inventory').json()
        self.assertEqual(len(after['transfers']), 1)
        self.assertEqual(sum(row['available'] for row in after['warehouses']), 270)
        self.assertEqual(sum(row['reserved'] for row in after['warehouses']), 0)
        self.assertEqual(sum(row['in_transit'] for row in after['warehouses']), 90)

    def test_dashboard_forecasts_and_stock_are_scoped_to_the_selected_product(self):
        baseline = self.client.get('/inventory').json()
        chocolate = self.client.get('/inventory?sku=WHEY-CHO').json()
        self.assertEqual(len(baseline['catalog']), 4)
        self.assertEqual(chocolate['plan']['item_name'], 'Chocolate whey protein')
        self.assertEqual(chocolate['warehouses'][0]['on_hand'], 96)
        self.assertEqual(chocolate['projection']['warehouses']['EWR'][0]['stock'], 74)
        self.assertTrue(any(day['unmet'] for day in chocolate['projection']['warehouses']['EWR']))
        self.assertEqual(baseline['projection']['warehouses']['EWR'][0]['stock'], 150)
        self.assertEqual(self.client.get('/inventory?sku=MISSING').status_code, 404)

    def test_named_product_order_lookup_overrides_the_dashboard_selection(self):
        state = self.chat('Do we have any orders for creatine monohydrate?',
                          [('read_supply_orders', {'sku': 'default'})], view_sku='WHEY-VAN')
        turn = state['turns'][0]
        self.assertEqual(turn['status'], 'complete')
        self.assertIn('PO 2736', turn['reply'])
        self.assertIn('180 units', turn['reply'])
        self.assertIn('Dec 14', turn['reply'])
        self.assertNotIn('PO 2724', turn['reply'])
        followup = self.chat('What is the ETA for that order?', [('read_supply_orders', {'sku': 'default'})],
                             view_sku='WHEY-VAN')
        self.assertIn('PO 2736', followup['turns'][-1]['reply'])

    def test_ambiguous_and_unknown_order_products_do_not_fall_back_to_vanilla(self):
        ambiguous = self.chat('Do we have open orders for whey protein?', [], view_sku='WHEY-VAN')
        self.assertIn('Which product', ambiguous['turns'][-1]['reply'])
        unknown = self.chat('Do we have open orders for oat protein?', [], view_sku='WHEY-VAN')
        self.assertIn('catalog name or SKU', unknown['turns'][-1]['reply'])

    def test_reanalyzing_an_old_confirmation_keeps_the_newest_supplier_eta(self):
        self.draft_dispatch()
        self.chat('Analyze the original confirmation.', [
            ('search_inbox', {'query': '2724'}),
            ('read_email', {'message_id': 'mail-2724-confirm'}),
            ('analyze_delay', {'message_id': 'mail-2724-confirm'}),
        ])
        order = self.client.get('/inventory?sku=WHEY-VAN').json()['purchase_orders'][0]
        self.assertEqual(order['eta'], '2026-12-06')
        self.assertEqual(order['expected_eta'], '2026-12-13')
        self.assertEqual(order['eta_source'], 'supplier_update')

    def promotion(self, extra=50, *, draft=False, message=None):
        args = {'sku': 'CREA-UNI', 'destination': 'East Coast', 'source': 'West Coast',
                'start_date': '2026-12-12', 'end_date': '2026-12-14', 'extra_units_per_day': extra}
        tools = [('simulate_scenario', args)]
        if draft:
            tools.append(('draft_scenario_transfer', lambda result: {'scenario_id': result['id']}))
        return self.chat(message or f'Can the East Coast creatine promotion cover {extra} extra units per day?', tools,
                         view_sku='WHEY-VAN')

    def test_promotion_replans_when_uplift_changes_and_only_approval_schedules_a_transfer(self):
        first = self.promotion()
        scenario = first['turns'][-1]['scenarios'][0]
        self.assertEqual(scenario['sku'], 'CREA-UNI')
        self.assertEqual(scenario['baseline']['missed_units'], 0)
        self.assertEqual(scenario['no_action']['promotion_missed_units'], 27)
        self.assertEqual(scenario['no_action']['missed_units'], 108)
        self.assertEqual(scenario['with_transfer']['promotion_missed_units'], 0)
        self.assertEqual(scenario['with_transfer']['missed_units'], 72)
        self.assertEqual(scenario['transfer']['quantity'], 36)
        self.assertEqual(scenario['transfer']['arrival_date'], '2026-12-14')
        self.assertEqual(scenario['transfer']['cost_cents'], 7200)
        self.assertEqual(scenario['transfer']['donor_headroom'], 0)
        self.assertEqual(first['actions'], [])
        lower = self.promotion(10, message='What if it is only 10 extra units per day instead?')
        self.assertEqual(lower['turns'][-1]['scenarios'][0]['status'], 'covered')
        self.assertIsNone(lower['turns'][-1]['scenarios'][0]['transfer'])
        draft_url = f"/chat/{self.thread}/scenarios/{scenario['id']}/draft"
        self.assertEqual(self.client.post(f"/chat/{uuid4().hex}/scenarios/{scenario['id']}/draft").status_code, 404)
        action = self.client.post(draft_url).json()
        self.assertEqual(action['status'], 'pending')
        self.assertEqual(self.client.post(draft_url).json(), action)
        before = self.client.get('/inventory?sku=CREA-UNI').json()
        self.assertEqual(before['transfers'], [])
        approval = f"/chat/{self.thread}/actions/{action['id']}/approve"
        receipt = self.client.post(approval).json()['receipt']
        self.assertEqual(receipt['status'], 'scheduled')
        self.assertEqual(self.client.post(approval).json()['receipt'], receipt)
        after = self.client.get('/inventory?sku=CREA-UNI').json()
        self.assertEqual([row['id'] for row in after['transfers']], [receipt['id']])
        donor = next(row for row in after['warehouses'] if row['id'] == 'RNO')
        self.assertEqual((donor['on_hand'], donor['reserved'], donor['available']), (236, 36, 200))

    def test_stock_change_stales_draft_even_without_a_version_bump(self):
        view = self.promotion(draft=True)
        action = view['actions'][0]
        with Store(self.db_path).connect() as db:
            db.execute("UPDATE sku_stock SET opening = opening - 1 WHERE sku = 'CREA-UNI' AND warehouse = 'RNO'")
        approval = f"/chat/{self.thread}/actions/{action['id']}/approve"
        self.assertEqual(self.client.post(approval).status_code, 409)
        self.assertIn('Rerun the promotion', self.client.post(approval).json()['detail'])
        self.assertEqual(self.client.get(f'/chat/{self.thread}').json()['actions'][0]['status'], 'stale')
        self.assertEqual(self.client.get('/inventory?sku=CREA-UNI').json()['transfers'], [])
        refreshed = self.promotion(message='Rerun that scenario with the latest inventory.')
        self.assertEqual(refreshed['turns'][-1]['scenarios'][0]['transfer']['quantity'], 35)

    def test_promotion_with_late_lane_or_ambiguous_sku_has_no_proposal(self):
        ambiguous = self.chat('Can the East Coast whey protein promotion cover 50 extra units per day?', [],
                              view_sku='WHEY-VAN')
        self.assertIn('Which product', ambiguous['turns'][-1]['reply'])
        self.assertEqual(ambiguous['turns'][-1]['scenarios'], [])
        with Store(self.db_path).connect() as db:
            db.execute('UPDATE lanes SET lead_days = 30')
        view = self.promotion(draft=True)
        self.assertEqual(view['actions'], [])
        self.assertEqual(view['turns'][-1]['scenarios'][0]['status'], 'no_feasible_transfer')
        activity = self.client.get(f'/chat/{self.thread}/activity').json()['turns'][-1]['activity']
        self.assertEqual(activity[-1]['outcome'], 'rejected')
