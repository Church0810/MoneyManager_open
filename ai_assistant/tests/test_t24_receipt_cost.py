import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from ai_assistant.services.receipt import PROMPT, SCHEMA, receipt_image
from ai_assistant.services.receipt_cost import ReceiptCost


@override_settings(LLM_VISION_MODEL='qwen3-vl-plus', LLM_BASE_URL='https://dashscope.aliyuncs.com/compatible-mode/v1')
class ReceiptCostTests(SimpleTestCase):
    def request(self, image='data:image/jpeg;base64,AAAA'):
        return dict(model='qwen3-vl-plus', max_tokens=350, messages=[{'role': 'user', 'content': [
            {'type': 'text', 'text': '合成票据'}, {'type': 'image_url', 'image_url': {'url': image}}]}])

    def test_budget_reserves_each_attempt_and_caps_twenty_including_retries(self):
        guard = ReceiptCost()
        for _ in range(20):
            reserved = guard.reserve(self.request(), image_size=(200, 180))
            self.assertIsNotNone(reserved)
            guard.observe(reserved, SimpleNamespace(prompt_tokens=1000, completion_tokens=100))
        self.assertIsNone(guard.reserve(self.request(), image_size=(200, 180)))
        self.assertEqual(guard.snapshot()['sdk_calls'], 20)

    def test_missing_usage_retains_reservation_and_refuses_before_one_yuan(self):
        guard = ReceiptCost()
        reserved = guard.reserve(self.request(), image_size=(200, 180))
        guard.observe(reserved, None)
        self.assertEqual(guard.snapshot()['unobserved_reservations'], 1)
        guard.observe(reserved, SimpleNamespace(prompt_tokens=993_000, completion_tokens=500))
        self.assertFalse(guard.refused)
        self.assertIsNone(guard.reserve(self.request(), image_size=(1280, 1280)))
        self.assertTrue(guard.refused)
        self.assertLessEqual(Decimal(guard.snapshot()['estimated_cost']), 1)
        self.assertEqual(guard.calls, 1)

    def test_twenty_fixed_images_reserve_with_no_usage_and_stay_under_one_yuan(self):
        folder = Path(__file__).resolve().parents[2] / 'fixtures/receipts_t24'
        manifest = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
        guard = ReceiptCost()
        for case in manifest['cases']:
            upload = SimpleUploadedFile(case['image'], (folder / case['image']).read_bytes())
            _, url, size = receipt_image(upload)
            request = self.request(url)
            request['messages'][0]['content'][0]['text'] = PROMPT
            request['messages'].insert(0, {'role': 'system', 'content': json.dumps(SCHEMA, ensure_ascii=False)})
            self.assertIsNotNone(guard.reserve(request, image_size=size))
        self.assertEqual(guard.snapshot()['sdk_calls'], 20)
        self.assertEqual(guard.snapshot()['unobserved_reservations'], 20)
        self.assertFalse(guard.refused)
        self.assertLessEqual(Decimal(guard.snapshot()['estimated_cost']), 1)
        self.assertEqual((guard.snapshot()['input_cny_per_million'], guard.snapshot()['output_cny_per_million']), ('1', '10'))

    def test_pixel_and_utf8_rounding_use_only_message_text_and_cap_image_tokens(self):
        request = self.request()
        request['messages'][0]['content'][0]['text'] = chr(0x5976) + 'ab'
        request['messages'].append({'role': 'system', 'content': 'cdef'})
        self.assertEqual(ReceiptCost().reserve(request, image_size=(29, 28)), (2 + 3 + 256, 350))
        self.assertEqual(ReceiptCost().reserve(request, image_size=(4096, 4096)), (4096 + 3 + 256, 350))

    def test_unknown_model_and_foreign_host_fail_closed(self):
        with override_settings(LLM_VISION_MODEL='unknown'):
            self.assertIsNone(ReceiptCost().reserve(self.request(), image_size=(200, 180)))
        with override_settings(LLM_BASE_URL='https://example.invalid'):
            self.assertIsNone(ReceiptCost().reserve(self.request(), image_size=(200, 180)))

    def test_base64_not_counted_as_text_and_invalid_usage_retains_reserve(self):
        a, b = ReceiptCost(), ReceiptCost()
        reserve = a.reserve(self.request(), image_size=(200, 180))
        self.assertEqual(reserve, b.reserve(self.request('data:image/jpeg;base64,'+'A'*100000), image_size=(200, 180)))
        a.observe(reserve, SimpleNamespace(prompt_tokens=-1, completion_tokens=10))
        self.assertEqual(a.snapshot()['observed_calls'], 0)
        self.assertEqual(a.snapshot()['unobserved_reservations'], 1)
