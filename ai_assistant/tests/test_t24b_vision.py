import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from django.test import SimpleTestCase, override_settings
from openai import APIStatusError, APITimeoutError

from ai_assistant.services.llm_client import LLMClient, LLMUnavailable
from ai_assistant.services.receipt import SCHEMA
from ai_assistant.services.receipt_cost import ReceiptCost
from scripts.t24_receipt_measure import receipt_row, report, score_receipt

SDK = 'ai_assistant.services.llm_client.OpenAI'
MARKER = 'synthetic-sensitive-provider-marker'
CASE = dict(id=1, image='synthetic.png', sha256='synthetic', expected={
    'amount': '38.50', 'merchant': 'Synthetic Shop', 'date': '2026-01-10',
    'bill_type': 'expense', 'category_code': 'food',
})


@override_settings(LLM_API_KEY=MARKER, LLM_VISION_MODEL='qwen3-vl-plus',
                   LLM_BASE_URL='https://dashscope.aliyuncs.com/compatible-mode/v1')
class VisionFailureTests(SimpleTestCase):
    def vision(self, **kwargs):
        return LLMClient().vision_json('synthetic', 'data:image/jpeg;base64,AAAA', SCHEMA,
                                       image_size=(200, 180), **kwargs)

    def test_sdk_status_timeout_and_transport_are_classified_without_retries(self):
        request = httpx.Request('POST', 'https://example.invalid')
        for status, expected, permanent in ((400, 'http_4xx', False), (404, 'http_4xx', True),
                                             (429, 'http_4xx', False), (500, 'http_5xx', False),
                                             (None, 'timeout', False), (0, 'transport', False)):
            with self.subTest(status=status), patch(SDK) as sdk:
                if status is None:
                    error = APITimeoutError(request)
                elif status == 0:
                    error = OSError(MARKER)
                else:
                    error = APIStatusError(MARKER, response=httpx.Response(status, request=request),
                                           body={'unsafe': MARKER})
                sdk.return_value.chat.completions.create.side_effect = error
                with self.assertRaises(LLMUnavailable) as caught:
                    self.vision()
                self.assertEqual(caught.exception.error_class, expected)
                self.assertEqual(caught.exception.permanent_http, permanent)
                self.assertIsNone(caught.exception.__context__)
                self.assertNotIn(MARKER, str(caught.exception))
                sdk.return_value.chat.completions.create.assert_called_once()

    def test_schema_gets_one_retry_and_budget_refusal_does_not_call_sdk(self):
        with patch(SDK) as sdk:
            sdk.return_value.chat.completions.create.return_value = SimpleNamespace(choices=[])
            with self.assertRaises(LLMUnavailable) as caught:
                self.vision()
            self.assertEqual(caught.exception.error_class, 'schema')
            self.assertEqual(sdk.return_value.chat.completions.create.call_count, 2)
        with patch(SDK) as sdk, patch.object(ReceiptCost, 'LIMIT', 0):
            with self.assertRaises(LLMUnavailable) as caught:
                self.vision(accounting=ReceiptCost())
            self.assertEqual(caught.exception.error_class, 'budget_refused')
            sdk.return_value.chat.completions.create.assert_not_called()

    def test_error_body_and_untrusted_extracted_values_do_not_enter_logs_or_reports(self):
        request = httpx.Request('POST', 'https://example.invalid')
        def fail(**kwargs):
            logging.getLogger('httpx.t24b_private_child_new').error('response: %s', MARKER)
            raise APIStatusError(MARKER, response=httpx.Response(404, request=request), body=MARKER)

        failed = receipt_row(CASE)
        with self.assertLogs('httpx', level='ERROR') as logs, patch(SDK) as sdk, patch(
                'scripts.t24_receipt_measure.prepare_receipt_card', side_effect=lambda *args: self.vision()):
            sdk.return_value.chat.completions.create.side_effect = fail
            self.assertTrue(score_receipt(failed, None, None))
        self.assertEqual(failed['error_class'], 'http_4xx')
        self.assertNotIn(MARKER, '\n'.join(logs.output))

        mismatch = receipt_row(CASE)
        fields = dict(CASE['expected'], trade_time='2026-01-10T00:00:00')
        result = {'cards': [{'merchant': MARKER, 'fields': fields}]}
        with patch('scripts.t24_receipt_measure.prepare_receipt_card', return_value=result):
            self.assertFalse(score_receipt(mismatch, None, None))
        self.assertEqual(mismatch['mismatches'], ['merchant'])
        self.assertFalse(mismatch['passed'])

        with TemporaryDirectory() as temporary:
            stem = Path(temporary) / 'test'
            report(dict(code_commit='test', model='qwen3-vl-plus', passed=0, accuracy_pct=0,
                        gate_met=False, before={'counts': []}, backup={'bytes': 1, 'sha256': 'test'},
                        manifest_sha256='test', rows=[failed, mismatch], cost=ReceiptCost().snapshot()), stem)
            for ext in ('.json', '.md'):
                self.assertNotIn(MARKER, stem.with_suffix(ext).read_text(encoding='utf-8'))
            artifact = json.loads(stem.with_suffix('.json').read_text(encoding='utf-8'))
            self.assertEqual(artifact['rows'][0]['error_class'], 'http_4xx')
