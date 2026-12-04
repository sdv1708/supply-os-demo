import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from transferdesk.app import create_app


class Workspace(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.client = self.enterContext(TestClient(create_app(Path(temporary) / 'workspace.sqlite3')))
        self.thread = uuid4().hex
        self.enterContext(patch.dict('os.environ', {'OPENAI_API_KEY': ''}))
        self.enterContext(patch('transferdesk.chat.extractor_mode', return_value='stub-model'))

    def chat(self, message, tools, thread=None, view_sku=None):
        def response(messages, **settings):
            self.assertFalse(settings['parallel_tool_calls'])
            if not steps:
                return {'content': 'I checked the workspace.', 'tool_calls': []}
            name, args = steps.pop(0)
            if callable(args):
                args = args(json.loads(messages[-1]['content']))
            return {'content': None, 'tool_calls': [{'type': 'function', 'id': f'call-{len(steps)}',
                    'function': {'name': name, 'arguments': json.dumps(args)}}]}

        steps = list(tools)
        with patch('transferdesk.chat.chat_message', side_effect=response):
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
