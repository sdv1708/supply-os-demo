import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from transferdesk.app import create_app


class UIRegressionTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(temporary) / 'ui-regression.sqlite3'
        self.enterContext(patch.dict(os.environ, {'OPENAI_API_KEY': ''}))
        self.client = self.enterContext(TestClient(create_app(self.db_path)))

    def test_inventory_projection_exposes_daily_demand_and_supply_buckets(self):
        data = self.client.get('/inventory?sku=WHEY-VAN').json()
        by_wh = {w['id']: w for w in data['warehouses']}
        self.assertEqual(by_wh['EWR']['daily_demand'], 30)
        self.assertEqual(by_wh['RNO']['daily_demand'], 0)

        ewr_days = {row['date']: row for row in data['projection']['warehouses']['EWR']}
        self.assertEqual(ewr_days['2026-12-06']['po_supply'], 300)
        self.assertEqual(ewr_days['2026-12-06']['supply'], 300)
        self.assertEqual(ewr_days['2026-12-06']['demand'], 30)
        self.assertEqual(ewr_days['2026-12-04']['po_supply'], 0)

        # Unapproved delay email must NOT overwrite the main projection; it exposes a preview instead
        case = self.client.post('/cases', json={'body': 'PO 2724 will now arrive on December 13, 2026.'}).json()
        before_approval = self.client.get('/inventory?sku=WHEY-VAN').json()
        self.assertEqual(before_approval['projection']['eta'], '2026-12-06')
        self.assertFalse(before_approval['projection']['revised'])
        self.assertIsNotNone(before_approval['projection']['preview'])
        self.assertEqual(before_approval['projection']['preview']['eta'], '2026-12-13')
        self.assertEqual(sum(r['unmet'] for r in before_approval['projection']['warehouses']['EWR']), 0)
        self.assertEqual(sum(r['unmet'] for r in before_approval['projection']['preview']['warehouses']['EWR']), 90)

        # Approving a transfer commits the revised ETA + TO into the main projection and clears preview
        self.assertEqual(self.client.post(f"/proposals/{case['proposal_id']}/approve", json={'revision': 1}).status_code, 200)
        after = self.client.get('/inventory?sku=WHEY-VAN').json()
        self.assertIsNone(after['projection']['preview'])
        self.assertTrue(after['projection']['revised'])
        self.assertEqual(after['projection']['eta'], '2026-12-13')
        ewr_after = {row['date']: row for row in after['projection']['warehouses']['EWR']}
        self.assertEqual(ewr_after['2026-12-06']['to_supply'], 90)
        self.assertEqual(ewr_after['2026-12-13']['po_supply'], 300)

    def test_workspace_html_and_js_keep_spherecast_structure_and_unified_nav(self):
        for route in ('/', '/review', '/ops'):
            page = self.client.get(route).text
            self.assertIn('Supply OS', page)
            self.assertNotIn('Transfer Desk', page)
            self.assertNotIn('>Agnes<', page)
            self.assertIn('href="/"', page)
            self.assertIn('href="/review"', page)
            self.assertIn('href="/ops"', page)

        html = self.client.get('/').text
        for required in (
            'id="product-heading"',
            'data-view="supply"',
            'data-view="warehousing"',
            'data-view="orders"',
            'id="inventory"',
            'id="threshold-rail"',
            'id="forecast"',
            'id="bucket-table"',
            'id="supply-orders"',
            'id="agent-popup"',
            'id="inbox-dialog"',
        ):
            self.assertIn(required, html)
        # Keep technical trace tables off the operator workspace
        self.assertNotIn('id="ops-calls"', html)

        js = self.client.get('/static/workspace.js').text
        for required in ('area-grad-0', 'chart-threshold', 'bucket-table', 'ships ', 'still short through', 'recent-transfer', '/review?mail=', "get('sku')"):
            self.assertIn(required, js)

    def test_review_split_screen_html_and_js_contracts(self):
        html = self.client.get('/review').text
        for required in (
            'Original mail',
            'Extracted Data',
            'ETA Update',
            'id="decision-header-action"',
            'id="evidence-panel"',
            'id="load-sample"',
        ):
            self.assertIn(required, html)

        js = self.client.get('/static/app.js').text
        for required in ('kv-list', 'rev-grad', 'mit-grad', 'id="approve"', '/review?case=', '/?sku=', "get('mail')"):
            self.assertIn(required, js)
