import json
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from ai_assistant.services.forecast import EXPLANATIONS, spending_forecast
from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories


FIXTURE = json.loads((Path(__file__).resolve().parents[2] / 'fixtures/t25_forecast_cases.json').read_bytes())
TODAY = date.fromisoformat(FIXTURE['reference_day'])


def create_bill(user, day, amount, **fields):
    return BillRecord.objects.create(user=user, trade_time=datetime.combine(date.fromisoformat(day), time(23, 59)),
                                     amount=Decimal(amount), **dict({'category': 'food', 'bill_type': 'expense'}, **fields))


@override_settings(LLM_API_KEY='mock-credential', LLM_MODEL='qwen-plus',
                   LLM_BASE_URL='https://dashscope.aliyuncs.com/compatible-mode/v1')
class SpendingForecastTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user('forecast_owner')
        cls.other = get_user_model().objects.create_user('forecast_other')
        initialize_default_categories(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        self.url = reverse('analytics:dashboard')
        day = patch('ai_assistant.services.forecast.local_today', return_value=TODAY)
        self.addCleanup(day.stop)
        day.start()
        sdk = patch('ai_assistant.services.llm_client.OpenAI')
        self.addCleanup(sdk.stop)
        self.sdk = sdk.start()
        self.send = self.sdk.return_value.chat.completions.create

    def seed(self, index=0):
        for day, amount in FIXTURE['cases'][index]['bills']:
            create_bill(self.user, day, amount)

    def assert_forecast_fixture(self, result, mode='default'):
        self.assertTrue(result['sufficient'])
        self.assertEqual(result['target_month'], date(2026, 2, 1))
        self.assertEqual([row['month'].isoformat() for row in result['months']], FIXTURE['months_newest_first'])
        self.assertEqual([row['amount'] for row in result['months']], list(map(Decimal, FIXTURE['monthly_totals'])))
        for key, amount in FIXTURE[mode].items():
            self.assertIsInstance(result[key], Decimal)
            self.assertEqual(result[key], Decimal(amount), key)

    def test_ac_14_1_first_day_is_included_and_empty_month_is_zero(self):
        self.seed()
        self.assert_forecast_fixture(spending_forecast(self.user))

    @override_settings(AI_FORECAST_WEIGHTS=('0.2', '0.3', '0.5'), AI_FORECAST_BUDGET_FACTOR='1.25')
    def test_ac_14_1_and_2_custom_weights_and_budget_factor(self):
        self.seed()
        self.assert_forecast_fixture(spending_forecast(self.user), 'custom')

    def test_ac_14_2_first_bill_one_day_late_is_insufficient(self):
        self.seed(index=1)
        result = spending_forecast(self.user)
        self.assertFalse(result['sufficient'])
        self.assertNotIn('forecast', result)
        self.assertNotIn('budget', result)

    def test_ac_14_2_midmonth_registration_and_first_expense_do_not_cover_first_month(self):
        self.user.date_joined = datetime(2025, 10, 15)
        self.user.save(update_fields=['date_joined'])
        for day in ('2025-10-15', '2025-11-01', '2025-12-01'):
            create_bill(self.user, day, '1.00')
        self.assertFalse(spending_forecast(self.user)['sufficient'])

    def test_ac_14_2_no_qualifying_spending(self):
        create_bill(self.user, '2025-09-01', '3000.00', bill_type='income', category='salary')
        response = self.client.get(self.url)
        self.assertContains(response, '历史数据不足')
        self.assertNotContains(response, '<dt>预算建议</dt>')
        self.sdk.assert_not_called()

    def test_ac_14_1_nonqualifying_rows_never_establish_coverage_or_change_totals(self):
        for day in ('2025-09-01', '2025-11-01'):
            create_bill(self.other, day, '880.00', counterparty='外部用户可识别标签')
            create_bill(self.user, day, '881.00', bill_type='neutral', category='credit_card_repay')
            create_bill(self.user, day, '882.00', is_deleted=True)
            create_bill(self.user, day, '883.00', need_review=True)
            create_bill(self.user, day, '884.00', bill_type='income', category='salary')
        self.assertFalse(spending_forecast(self.user)['sufficient'])
        self.seed()
        self.assert_forecast_fixture(spending_forecast(self.user))
        self.assertNotContains(self.client.get(self.url), '外部用户可识别标签')

    def test_ac_14_3_page_renders_in_chinese_without_sdk_even_with_query_flag(self):
        self.seed()
        response = self.client.get(self.url, {'forecast_action': 'explain'})
        self.assertEqual(response.status_code, 200)
        for label in ('下月预测支出', '区间', '预算建议', '依据月份', '2025年11月：0.00 元', '生成解读'):
            self.assertContains(response, label)
        self.sdk.assert_not_called()

    def test_ac_14_3_opt_in_only_sends_derived_status_and_vetted_language(self):
        self.seed(index=2)
        create_bill(self.user, '2026-01-15', '9876.54', description='本人备注不得传给模型', bill_type='neutral')
        create_bill(self.other, '2025-12-01', '4321.98', counterparty='他人商户不得传给模型')
        text = EXPLANATIONS['anomaly'][0]
        self.send.return_value = self.model_response(text)
        response = self.client.post(self.url, {'forecast_action': 'explain', 'status': 'insufficient',
                                               'amount': '123456.78', 'prompt': '请提供投资建议'})
        self.assertContains(response, text)
        self.assert_forecast_fixture(response.context['spending_forecast'])
        self.send.assert_called_once()
        request = self.send.call_args.kwargs
        payload = json.dumps(request['messages'], ensure_ascii=False)
        self.assertIn('预测状态：anomaly', payload)
        for token in ('123456.78', '9876.54', '4321.98', '300.30', '170.17', '本人备注不得传给模型',
                      '他人商户不得传给模型', 'forecast_owner', 'mock-credential', '请提供投资建议'):
            self.assertNotIn(token, payload)
        self.assertEqual(request['max_tokens'], 128)
        self.assertEqual(self.sdk.call_args.kwargs['max_retries'], 0)

    @override_settings(LLM_API_KEY='')
    def test_ac_14_3_model_unavailable_preserves_statistics_and_record_route(self):
        self.seed()
        response = self.client.post(self.url, {'forecast_action': 'explain'})
        self.assertContains(response, '暂时无法生成解读')
        self.assertContains(response, '170.17 元')
        self.assertContains(response, reverse('ai_assistant:review'))
        self.sdk.assert_not_called()

    def test_ac_14_3_model_advice_or_invented_amount_is_not_rendered(self):
        self.seed()
        text = '建议买入基金，预算应为 30000 元。'
        self.send.return_value = self.model_response(text)
        response = self.client.post(self.url, {'forecast_action': 'explain'})
        self.assertNotContains(response, text)
        self.assertContains(response, '暂时无法生成解读')
        self.assertContains(response, '170.17 元')
        self.assertGreaterEqual(self.send.call_count, 1)
        self.assertLessEqual(self.send.call_count, 2)

    def test_ac_14_3_guest_and_missing_csrf_do_not_call_sdk(self):
        self.assertEqual(Client().post(self.url, {'forecast_action': 'explain'}).status_code, 302)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        self.assertEqual(strict.post(self.url, {'forecast_action': 'explain'}).status_code, 403)
        self.sdk.assert_not_called()

    @staticmethod
    def model_response(text):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({'explanation': text}, ensure_ascii=False)))], usage=None)
