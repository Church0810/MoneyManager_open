import json
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories


@override_settings(LLM_API_KEY='review-test-credential')
class MonthlyReviewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('review-owner')
        initialize_default_categories(self.user)
        self.client.force_login(self.user)
        self.url = reverse('ai_assistant:review')
        clock = patch('ai_assistant.services.review.local_today', return_value=datetime(2026, 1, 17).date())
        clock.start()
        self.addCleanup(clock.stop)
        sdk = patch('ai_assistant.services.llm_client.OpenAI')
        self.sdk = sdk.start()
        self.addCleanup(sdk.stop)
        self.complete = self.sdk.return_value.chat.completions.create

    def bill(self, amount, *, month=1, category='food', kind='expense', user=None, **fields):
        year = 2026 if month == 1 else 2025
        return BillRecord.objects.create(user=user or self.user, amount=Decimal(amount),
                                         trade_time=datetime(year, month, 11), category=category,
                                         bill_type=kind, record_type='manual', **fields)

    def history(self, amount='100', category='food'):
        for month in (10, 11, 12):
            self.bill(amount, month=month, category=category)

    def set_reply(self, explanation):
        self.complete.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({'explanation': explanation}, ensure_ascii=False)))])

    def records_url(self, category='food', month='2026-01'):
        return reverse('ai_assistant:review_records', args=[month, category])

    def test_totals_shares_and_month_on_month_are_decimal_without_sdk(self):
        self.bill('90.25')
        self.bill('9.75', category='shopping')
        self.bill('80', month=12)
        self.bill('200.50', category='salary', kind='income')
        self.bill('100', month=12, category='salary', kind='income')
        response = self.client.get(self.url)
        self.assertContains(response, '100.50 元')
        self.assertEqual(response.context['balance'], Decimal('100.50'))
        self.assertEqual(response.context['income']['mom'], Decimal('100.50'))
        self.assertEqual(response.context['expense']['mom'], Decimal('25'))
        food = response.context['expense']['categories'][0]
        self.assertEqual((food['share'], food['previous']), (Decimal('90.25'), Decimal('80')))
        self.sdk.assert_not_called()

    def test_scope_and_records_exclude_other_users_neutral_deleted_and_pending(self):
        other = get_user_model().objects.create_user('review-other')
        own = self.bill('150', product_desc='本人可见账单')
        self.bill('1111', product_desc='中性标记', kind='neutral')
        self.bill('2222', product_desc='软删除标记', is_deleted=True)
        self.bill('3333', product_desc='其他用户标记', user=other)
        self.bill('4444', product_desc='待复核标记', need_review=True)
        self.bill('5555', product_desc='不同月份标记', month=12)
        self.bill('6666', product_desc='仅其他用户拥有', user=other, category='shopping')
        review = self.client.get(self.url)
        self.assertEqual(review.context['expense']['current'], Decimal('150'))
        self.assertEqual(review.context['income']['current'], Decimal('0'))
        linked = self.client.get(self.records_url())
        self.assertEqual([bill.pk for bill in linked.context['records']], [own.pk])
        self.assertContains(linked, '本人可见账单')
        self.assertEqual(self.client.get(self.records_url(category='shopping')).status_code, 404)
        self.assertEqual(self.client.get(self.records_url(month='本月')).status_code, 404)
        self.assertEqual(self.client.get(self.records_url(category="food'--")).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.assertEqual(self.client.get(self.records_url()).status_code, 302)

    def test_boundary_and_evidence_link(self):
        self.history()
        self.history(category='shopping')
        self.bill('149')
        self.bill('150', category='shopping', product_desc='边界关联账单')
        response = self.client.get(self.url)
        anomalies = response.context['anomalies']
        self.assertEqual([(row['code'], row['average'], row['amount'], row['multiple']) for row in anomalies],
                         [('shopping', Decimal('100'), Decimal('150'), Decimal('1.50'))])
        for label, value in (('近三月均值', '100.00 元'), ('本月值', '150.00 元'), ('倍数', '1.50 倍')):
            self.assertContains(response, f'<dt>{label}</dt>')
            self.assertContains(response, f'<dd>{value}</dd>')
        self.assertContains(response, self.records_url(category='shopping'))
        self.assertContains(self.client.get(self.records_url(category='shopping')), '边界关联账单')

    @override_settings(AI_REVIEW_ANOMALY_MULTIPLIER='1.6')
    def test_threshold_can_be_configured(self):
        self.history()
        self.bill('150')
        response = self.client.get(self.url)
        self.assertEqual(response.context['threshold'], Decimal('1.6'))
        self.assertContains(response, '本月无异常支出')

    def test_suggestion_has_backend_count_amount_and_link_even_without_model(self):
        self.history()
        self.bill('80', product_desc='聚餐')
        self.bill('70', product_desc='早餐')
        response = self.client.get(self.url)
        name = response.context['anomalies'][0]['name']
        self.assertContains(response, f'本月{name}共 2 笔，合计 150.00 元。')
        self.assertContains(response, self.records_url(), count=2)
        self.sdk.assert_not_called()

    def test_no_anomaly_only_prints_true_status_and_no_suggestion(self):
        self.history()
        self.bill('149')
        self.set_reply('可比较的支出类目均低于异常阈值。')
        response = self.client.post(self.url)
        self.assertContains(response, '本月无异常支出')
        self.assertContains(response, '可比较的支出类目均低于异常阈值。')
        self.assertNotContains(response, '复盘建议')
        self.complete.assert_called_once()

    def test_no_history_and_zero_baseline_say_insufficient(self):
        empty = self.client.post(self.url)
        self.assertContains(empty, '历史数据不足')
        self.assertNotContains(empty, '本月无异常支出')
        self.sdk.assert_not_called()
        self.bill('89.75', product_desc='隐私标记', counterparty='仅本地商户')
        explanation = '缺少可比较的历史支出，积累更多账单后可再比较。'
        self.set_reply(explanation)
        response = self.client.post(self.url)
        self.assertContains(response, '历史数据不足')
        self.assertContains(response, explanation)
        self.assertNotContains(response, '复盘建议')
        self.assertIsNone(response.context['expense']['categories'][0]['multiple'])
        request = json.dumps(self.complete.call_args.kwargs['messages'], ensure_ascii=False)
        for private in ('隐私标记', '仅本地商户', 'review-owner', '89.75'):
            self.assertNotIn(private, request)

    def test_model_investment_or_fabricated_numbers_rejected(self):
        self.history()
        self.bill('160')
        self.set_reply('建议投资股票，金额 123456.78 元。')
        response = self.client.post(self.url, {'question': '推荐股票'})
        self.assertContains(response, 'AI 解读暂不可用')
        self.assertContains(response, '160.00 元')
        self.assertNotContains(response, '123456.78')
        self.assertNotContains(response, '建议投资股票')
        self.assertEqual(self.complete.call_count, 2)
        self.complete.reset_mock()
        denied = self.client.post(reverse('ai_assistant:ask'),
                                  {'question': '推荐股票作为投资建议'}, content_type='application/json')
        self.assertTrue(denied.json()['refused'])
        self.complete.assert_not_called()

    def test_provider_failure_keeps_stats_and_context(self):
        self.history()
        self.bill('185')
        self.complete.side_effect = RuntimeError('provider-private-detail')
        response = self.client.post(self.url)
        self.assertContains(response, 'AI 解读暂不可用')
        self.assertContains(response, '185.00 元')
        self.assertContains(response, self.records_url())
        self.assertNotContains(response, 'provider-private-detail')
