import json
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
from transferdesk.evals import run_suite
from transferdesk.extraction import Claim


class EvalsAndOpsTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(temporary) / 'ops.sqlite3'
        self.enterContext(patch.dict(os.environ, {'OPENAI_API_KEY': ''}))
        self.client = self.enterContext(TestClient(create_app(self.db_path)))

    def test_model_router_defaults_and_task_overrides(self):
        self.assertEqual(llm.model_for(), 'local rules')
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'test-key'}):
            self.assertEqual(llm.model_for(), 'gpt-6-luna')
            self.assertEqual(llm.model_for('extraction'), 'gpt-6-luna')
            self.assertEqual(llm.model_for('agent'), 'gpt-6-luna')
        with patch.dict(os.environ, {
            'OPENAI_API_KEY': 'test-key',
            'LLM_BASE_URL': 'https://openrouter.ai/api/v1',
            'EXTRACTION_MODEL': 'gpt-4.1-mini',
            'AGENT_MODEL': 'gpt-6-luna',
        }):
            summary = llm.routing_summary()
            self.assertEqual(summary['provider'], 'openrouter')
            self.assertEqual(summary['extraction_model'], 'gpt-4.1-mini')
            self.assertEqual(summary['agent_model'], 'gpt-6-luna')
            self.assertFalse(llm.is_openai_url())

    def test_telemetry_captures_tokens_latency_and_feedback_export(self):
        claim = Claim(intent='eta_update', po_number='2724', line=None, sku_hint=None,
                      new_eta='2026-12-13', evidence='PO 2724 will arrive December 13, 2026.', reason=None)
        captured_payloads = []

        def fake_post(url, **kwargs):
            captured_payloads.append((url, kwargs['json']))
            if 'response_format' in kwargs['json']:
                msg = {'content': claim.model_dump_json()}
            else:
                tools = kwargs['json']['tools']
                tool_name = tools[0]['function']['name']
                schema = tools[0]['function']['parameters']
                args = {k: v['enum'][0] for k, v in schema['properties'].items()}
                msg = {'content': None, 'tool_calls': [{'type': 'function', 'id': 'call-1',
                                                        'function': {'name': tool_name, 'arguments': json.dumps(args)}}]}
            return httpx.Response(200, request=httpx.Request('POST', url), json={
                'choices': [{'message': msg}],
                'usage': {'prompt_tokens': 120, 'completion_tokens': 30, 'total_tokens': 150},
            })

        with patch.dict(os.environ, {'OPENAI_API_KEY': 'test-key', 'LLM_BASE_URL': 'https://openrouter.ai/api/v1'}), \
             patch('transferdesk.extraction.httpx.post', side_effect=fake_post):
            res = self.client.post('/cases', json={'body': 'PO 2724 will arrive December 13, 2026.'})
            self.assertEqual(res.status_code, 200, res.text)
            case = res.json()

        # Non-OpenAI base URL should omit OpenAI-only store=False
        self.assertTrue(captured_payloads[0][0].startswith('https://openrouter.ai/api/v1/'))
        self.assertNotIn('store', captured_payloads[0][1])

        telemetry = self.client.get('/ops/telemetry').json()
        self.assertEqual(telemetry['totals']['calls'], 4)
        self.assertEqual(telemetry['totals']['total_tokens'], 600)
        self.assertEqual(telemetry['by_model'][0]['model'], 'gpt-6-luna')

        fb = self.client.post('/ops/feedback', json={
            'ref_type': 'case', 'ref_id': case['id'], 'verdict': 'good', 'notes': 'Verified in test',
        })
        self.assertEqual(fb.status_code, 200, fb.text)

        exported = self.client.get('/ops/feedback.jsonl')
        self.assertEqual(exported.status_code, 200)
        lines = [json.loads(line) for line in exported.text.strip().splitlines()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]['verdict'], 'good')
        self.assertEqual(lines[0]['snapshot']['claim']['po_number'], '2724')

        ops_page = self.client.get('/ops')
        self.assertEqual(ops_page.status_code, 200)
        self.assertIn('AI telemetry', ops_page.text)

    def test_gpt6_openai_tool_calls_set_reasoning_effort_none(self):
        captured = []

        def fake_post(url, **kwargs):
            captured.append(kwargs['json'])
            return httpx.Response(200, request=httpx.Request('POST', url), json={
                'choices': [{'message': {'content': 'ok', 'tool_calls': []}}],
                'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15},
            })

        with patch.dict(os.environ, {'OPENAI_API_KEY': 'test-key', 'LLM_MODEL': 'gpt-6-luna'}), \
             patch('transferdesk.extraction.httpx.post', side_effect=fake_post):
            from transferdesk.extraction import chat_message
            chat_message([{'role': 'user', 'content': 'hi'}], tools=[{'type': 'function', 'function': {'name': 'x'}}])
        self.assertEqual(captured[0]['reasoning_effort'], 'none')
        self.assertFalse(captured[0]['store'])

    def test_local_eval_suite_passes_with_zero_false_positives(self):
        summary = run_suite('local')
        self.assertEqual(summary['passed'], summary['total'], summary['results'])
        self.assertEqual(summary['false_positive_proposals'], 0)
        self.assertGreaterEqual(summary['total'], 24)
