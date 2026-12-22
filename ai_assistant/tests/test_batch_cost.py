from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from ai_assistant.services.batch_cost import BatchCost


@override_settings(LLM_BASE_URL='https://dashscope.aliyuncs.com/compatible-mode/v1')
class BatchCostTests(SimpleTestCase):
    def request(self, model):
        return {'model': model, 'messages': [{'role': 'user', 'content': 'test'}], 'max_tokens': 40}

    def test_flash_reserves_and_charges_usage_at_its_own_rates(self):
        with override_settings(LLM_MODEL='qwen-flash'):
            budget = BatchCost()
            reserved = budget.reserve(self.request('qwen-flash'))
        self.assertIsNotNone(reserved)
        budget.observe(reserved, SimpleNamespace(prompt_tokens=1000, completion_tokens=200))
        self.assertEqual(budget.estimate, Decimal('0.00045'))
        self.assertEqual(budget.snapshot(include_pricing=True)['input_cny_per_million'], '0.15')
        self.assertEqual(budget.snapshot()['sdk_calls'], 1)

    @override_settings(LLM_MODEL='qwen-plus')
    def test_plus_keeps_conservative_rates_and_job_snapshot(self):
        budget = BatchCost()
        reserved = budget.reserve(self.request('qwen-plus'))
        self.assertIsNotNone(reserved)
        budget.observe(reserved, SimpleNamespace(prompt_tokens=1000, completion_tokens=200))
        self.assertEqual(budget.snapshot(), dict(sdk_calls=1, input_tokens=1000, output_tokens=200,
                                                estimated_cost=Decimal('0.016')))

    def test_both_models_halt_before_overspending(self):
        for model in ('qwen-plus', 'qwen-flash'):
            with self.subTest(model=model), override_settings(LLM_MODEL=model):
                budget = BatchCost()
                self.assertIsNone(budget.reserve({**self.request(model), 'max_tokens': 1_000_000}))
                self.assertTrue(budget.refused)
                self.assertEqual(budget.calls, 0)
                self.assertIsNone(budget.reserve(self.request(model)))

    @override_settings(LLM_MODEL='unpriced-model')
    def test_unknown_model_is_rejected(self):
        budget = BatchCost()
        self.assertIsNone(budget.reserve(self.request('unpriced-model')))
        self.assertTrue(budget.refused)
        self.assertEqual(budget.calls, 0)

    @override_settings(LLM_MODEL='qwen-flash', LLM_BASE_URL='https://example.invalid')
    def test_other_hosts_are_rejected(self):
        budget = BatchCost()
        self.assertIsNone(budget.reserve(self.request('qwen-flash')))
        self.assertTrue(budget.refused)
