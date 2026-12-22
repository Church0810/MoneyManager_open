import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from ai_assistant.services.batch_cost import BatchCost
from ai_assistant.services.llm_client import LLMClient, LLMUnavailable
from ai_assistant.services.receipt_cost import ReceiptCost
from scripts.t24d_receipt_gate import ENDPOINT, ROOT, RoundCost, approved_cases, run_round

SDK = 'ai_assistant.services.llm_client.OpenAI'
HTTP_CLIENT = 'ai_assistant.services.llm_client.DefaultHttpxClient'


@override_settings(LLM_VISION_MODEL='qwen3-vl-plus', LLM_API_KEY='test-credential', LLM_BASE_URL=ENDPOINT)
class T24dVisionTests(SimpleTestCase):
    folder = ROOT / 'fixtures/receipts_t24'

    def test_retired_ids_rejected_by_both_reservation_and_unmetered_vision(self):
        for model in ('qwen-vl-plus', 'qwen-vl-max', 'qwen-vl-plus-latest', 'qwen-vl-max-2024-10-30'):
            with self.subTest(model=model), override_settings(LLM_VISION_MODEL=model, LLM_MODEL=model), patch(SDK) as sdk:
                cost = ReceiptCost()
                self.assertIsNone(cost.reserve({'model': model}, image_size=(200, 180)))
                self.assertEqual(cost.calls, 0)
                self.assertIsNone(BatchCost().reserve({'model': model}))
                with self.assertRaises(LLMUnavailable) as error:
                    LLMClient().vision_json('receipt', 'data:image/jpeg;base64,AAAA', {}, image_size=(200, 180))
                self.assertEqual(error.exception.error_class, 'budget_refused')
                sdk.assert_not_called()

    def test_text_pricing_is_unchanged(self):
        for model, prices in (('qwen-plus', ('10', '30')), ('qwen-flash', ('0.15', '1.5'))):
            with self.subTest(model=model), override_settings(LLM_MODEL=model):
                cost = BatchCost()
                self.assertEqual(cost.token_cost(1_000_000, 1_000_000), sum(map(Decimal, prices)))
                self.assertIsNotNone(cost.reserve({'model': model, 'messages': [], 'max_tokens': 350}))
                got = cost.snapshot(include_pricing=True)
                self.assertEqual((got['input_cny_per_million'], got['output_cny_per_million']), prices)

    def test_probe_schema_failure_does_not_start_the_gate(self):
        cases = approved_cases(self.folder / 'manifest.json')
        output, attempts, cost = {'rows': []}, [], RoundCost()
        with patch(SDK) as sdk, patch(HTTP_CLIENT), patch('scripts.t24d_receipt_gate.user_receipt_prompt') as prompt:
            prompt.return_value = 'synthetic'
            create = sdk.return_value.chat.completions.with_raw_response.create
            create.return_value.status_code = 200
            create.return_value.parse.return_value = SimpleNamespace(choices=[])
            run_round(cases, None, self.folder, cost, output, attempts)
            create.assert_called_once()
        self.assertEqual(cost.calls, 1)
        self.assertEqual(output['rows'], [])
        self.assertEqual((output['probe']['http_status'], output['probe']['error_class']), (200, 'schema'))
        self.assertIn('halt_reason', output)

    def test_probe_and_all_twenty_share_the_same_call_and_cost_caps(self):
        cases = approved_cases(self.folder / 'manifest.json')
        first = cases[0]['expected']
        payload = dict(amount=first['amount'], merchant=first['merchant'], date=first['date'],
                       bill_type=first['bill_type'], category_name='餐饮美食')
        card = dict(fields=dict(amount=first['amount'], trade_time=first['date'], bill_type=first['bill_type'],
                                category_code=first['category_code']), merchant=first['merchant'])
        output, attempts, cost = {'rows': []}, [], RoundCost()
        with patch(SDK) as sdk, patch(HTTP_CLIENT), patch('scripts.t24d_receipt_gate.user_receipt_prompt') as prompt, \
                patch('scripts.t24d_receipt_gate.normalize_receipt', return_value=card), patch('builtins.print'):
            prompt.return_value = 'synthetic'
            create = sdk.return_value.chat.completions.with_raw_response.create
            create.return_value.status_code = 200
            create.return_value.parse.return_value = SimpleNamespace(usage=None, choices=[SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(payload)))])
            run_round(cases, None, self.folder, cost, output, attempts)
            self.assertEqual(create.call_count, 21)
            for call in create.call_args_list:
                self.assertEqual(call.kwargs['extra_body'], {'enable_thinking': False})
                self.assertNotIn('response_format', call.kwargs)
        self.assertEqual((cost.calls, len(output['rows']), len(attempts)), (21, 20, 21))
        self.assertEqual(output['probe']['http_status'], 200)
        self.assertTrue(output['rows'][0]['passed'])
        self.assertLessEqual(Decimal(cost.snapshot()['estimated_cost']), 1)
        self.assertIsNone(cost.reserve({'model': 'qwen3-vl-plus'}, image_size=(200, 180)))
