import io
import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from analytics.views import _calculate_dashboard_totals
from bills.models import BillRecord, ExpenseCategory, IncomeCategory, NeutralCategory
from bills.selectors import expense_qs, income_qs, visible_bills


class T01AcceptanceTests(TestCase):
    start = datetime(2026, 12, 1)
    end = datetime(2027, 1, 1)
    period = {'start_date': '2026-12-01', 'end_date': '2026-12-31'}

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user('account_a', password='test-password')
        cls.other = User.objects.create_user('account_b', password='test-password')
        for category in (ExpenseCategory, IncomeCategory):
            category.initialize_default_categories(cls.user)
        NeutralCategory.objects.create(user=cls.user, code='internal_transfer', name='内部转账')
        cls.income = cls.bill('income', '2000.10', 'salary', payment_method='bank_card')
        cls.food = cls.bill('expense', '38.20', 'food', payment_method='alipay', source_platform='alipay')
        cls.transport = cls.bill('expense', '26.30', 'transport', payment_method='cash', source_platform='manual')
        cls.neutral = cls.bill('neutral', '1500.00', 'credit_card_repayment', description='NEUTRAL_VISIBLE')
        cls.deleted = cls.bill('expense', '100.00', 'food', is_deleted=True, description='DELETED_SECRET')
        cls.deleted_income = cls.bill('income', '3000.00', 'salary', is_deleted=True)
        cls.deleted_neutral = cls.bill('neutral', '300.00', 'internal_transfer', is_deleted=True)
        cls.foreign = cls.bill('expense', '99999.99', 'food', user=cls.other, description='OTHER_USER_SECRET')
        cls.outside = cls.bill('expense', '77.00', 'food', trade_time=datetime(2026, 11, 30, 23, 59, 59))

    @classmethod
    def bill(cls, bill_type, amount, category, **kwargs):
        cls._sequence = getattr(cls, '_sequence', 0) + 1
        values = dict(user=cls.user, bill_type=bill_type, amount=Decimal(amount),
                      category=category, trade_time=datetime(2026, 12, 15, 12),
                      record_type='manual', source_platform='manual',
                      counterparty='test-%s' % cls._sequence, status='交易成功')
        values.update(kwargs)
        return BillRecord.objects.create(**values)

    def setUp(self):
        self.client.force_login(self.user)

    def dashboard(self, **params):
        query = dict(self.period, **params)
        response = self.client.get(reverse('analytics:dashboard'), query)
        self.assertEqual(response.status_code, 200)
        return response

    def overview(self, **params):
        query = {'custom_start_date': self.period['start_date'],
                 'custom_end_date': self.period['end_date']}
        query.update(params)
        response = self.client.get(reverse('analytics:overview'), query)
        self.assertEqual(response.status_code, 200)
        return response

    def sql_totals(self, user=None, start=None, end=None):
        # Independent parameterized SQL oracle; production code uses ORM selectors.
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT bill_type, SUM(amount) FROM bills_billrecord '
                'WHERE user_id = %s AND is_deleted = %s '
                'AND trade_time >= %s AND trade_time < %s '
                'AND bill_type IN (%s, %s) GROUP BY bill_type',
                [(user or self.user).pk, False, start or self.start,
                 end or self.end, 'income', 'expense'])
            totals = dict(cursor.fetchall())
        income = totals.get('income', Decimal('0.00'))
        expense = totals.get('expense', Decimal('0.00'))
        return income, expense, income - expense

    def test_ac_05_1_report_totals_match_independent_sql(self):
        income, expense, balance = self.sql_totals()
        dashboard = self.dashboard().context
        overview = self.overview().context
        for actual, expected in [
            (dashboard['month_income'], income), (dashboard['month_expense'], expense),
            (dashboard['balance_change'], balance), (dashboard['total_expense'], expense),
            (overview['total_income'], income), (overview['total_expense'], expense),
            (overview['balance'], balance),
        ]:
            self.assertEqual(Decimal(str(actual)), expected)

    def test_ac_05_2_neutral_independent_and_excluded_from_shares_and_balance(self):
        before_dashboard = self.dashboard().context
        before_overview = self.overview().context
        new_neutral = self.bill('neutral', '8888.88', 'internal_transfer', description='SECOND_NEUTRAL')
        dashboard_response = self.dashboard()
        overview_response = self.overview()
        after_dashboard = dashboard_response.context
        after_overview = overview_response.context
        self.assertContains(dashboard_response, 'NEUTRAL_VISIBLE')
        self.assertContains(overview_response, 'NEUTRAL_VISIBLE')
        self.assertContains(dashboard_response, 'SECOND_NEUTRAL')
        for context in (after_dashboard, after_overview):
            self.assertEqual(set(context['neutral_bills'].values_list('id', flat=True)),
                             {self.neutral.pk, new_neutral.pk})
        # Both assertions are mandatory: neutral cannot enter shares OR balance.
        for key in ('all_category_values', 'expense_category_values', 'total_expense',
                    'month_expense', 'balance_change'):
            self.assertEqual(before_dashboard[key], after_dashboard[key], key)
        self.assertEqual(sum(json.loads(after_dashboard['all_category_values'])), 64.5)
        self.assertNotIn('收益', json.loads(after_dashboard['all_category_labels']))
        for key in ('expense_category_values', 'balance', 'total_expense'):
            self.assertEqual(before_overview[key], after_overview[key], key)
        self.assertEqual(after_overview['balance'], 1935.6)
        self.assertEqual(sum(after_overview['expense_category_values']), 64.5)

    def test_ac_05_3_date_filter_updates_cards_shares_and_trends(self):
        self.bill('income', '50.00', 'bonus', trade_time=datetime(2026, 12, 16, 23, 59, 59, 999999))
        self.bill('expense', '12.00', 'food', trade_time=datetime(2026, 12, 16, 0, 0))
        for day, income, expense in [('2026-12-15', 2000.1, 64.5), ('2026-12-16', 50, 12)]:
            with self.subTest(day=day):
                c = self.dashboard(start_date=day, end_date=day).context
                self.assertEqual((c['month_income'], c['month_expense']), (income, expense))
                self.assertAlmostEqual(sum(json.loads(c['all_category_values'])), expense)
                daily = json.loads(c['income_expense_data'])
                self.assertEqual(sum(daily['income_values']), income)
                self.assertEqual(sum(daily['expense_values']), expense)
                category_trend = json.loads(c['category_trend_data'])
                self.assertAlmostEqual(sum(sum(d['data']) for d in category_trend['datasets']), expense)
                o = self.overview(custom_start_date=day, custom_end_date=day).context
                self.assertEqual((o['total_income'], o['total_expense']), (income, expense))
                self.assertAlmostEqual(sum(o['expense_category_values']), expense)
                self.assertEqual(sum(o['income_expense_data']['expense']), expense)

    def test_ac_05_4_exact_scope_label_on_both_reports(self):
        for response in (self.dashboard(), self.overview()):
            self.assertContains(response, '支出占比仅含支出类目；不含中性交易与已删除记录')
            self.assertContains(response, '中性交易（不计入收支与结余）')

    def test_ac_04_3_query_layer_excludes_neutral(self):
        user = User.objects.create_user('neutral_sample')
        self.bill('expense', '800.00', 'food', user=user)
        self.bill('neutral', '1500.00', 'credit_card_repayment', user=user)
        self.assertEqual(expense_qs(user).aggregate(total=Sum('amount'))['total'], Decimal('800.00'))

    def test_ac_04_4_query_layer_excludes_soft_deleted(self):
        user = User.objects.create_user('deleted_sample')
        deleted = self.bill('expense', '100.00', 'food', user=user, is_deleted=True)
        self.bill('expense', '700.00', 'food', user=user)
        self.assertEqual(expense_qs(user).aggregate(total=Sum('amount'))['total'], Decimal('700.00'))
        self.assertFalse(visible_bills(user).filter(pk=deleted.pk).exists())

    def test_ac_02_7_combined_filters_match_parameterized_sql(self):
        self.bill('expense', '15.00', 'food', source_platform='wechat')
        self.bill('expense', '16.00', 'shopping', source_platform='alipay')
        self.bill('income', '17.00', 'food', source_platform='alipay')
        self.bill('expense', '18.00', 'food', source_platform='alipay', is_deleted=True)
        self.bill('expense', '19.00', 'food', source_platform='alipay', trade_time=datetime(2026, 11, 30))
        params = dict(self.period, category='food', bill_type='expense', source='alipay')
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT id FROM bills_billrecord WHERE user_id=%s AND is_deleted=%s '
                'AND trade_time >= %s AND trade_time < %s AND category=%s '
                'AND bill_type=%s AND source_platform=%s ORDER BY trade_time DESC',
                [self.user.pk, False, self.start, self.end, 'food', 'expense', 'alipay'])
            expected = [row[0] for row in cursor.fetchall()]
        listing = self.client.get(reverse('analytics:imported_bills'), params)
        self.assertEqual(listing.status_code, 200)
        self.assertEqual([b.pk for b in listing.context['page_obj']], expected)
        self.assertEqual([b.pk for b in self.dashboard(**params).context['recent_imports_data']], expected)
        api = self.client.get(reverse('analytics:api_transactions'), params)
        self.assertEqual(api.status_code, 200)
        self.assertEqual([b['id'] for b in api.json()['transactions']], expected)

    def test_r1_r7_selectors_bind_user_and_filter_deleted(self):
        ids = set(visible_bills(self.user).values_list('id', flat=True))
        self.assertIn(self.neutral.pk, ids)
        self.assertNotIn(self.foreign.pk, ids)
        self.assertNotIn(self.deleted.pk, ids)
        self.assertEqual(set(income_qs(self.user).values_list('id', flat=True)), {self.income.pk})
        self.assertEqual(set(expense_qs(self.user).values_list('id', flat=True)),
                         {self.food.pk, self.transport.pk, self.outside.pk})
        with self.assertRaises(TypeError):
            visible_bills()

    def test_d3_unauthenticated_requests_redirect_without_business_data(self):
        self.client.logout()
        for route in ('analytics:dashboard', 'analytics:overview', 'analytics:imported_bills',
                      'analytics:api_transactions', 'bills:import_bill'):
            with self.subTest(route=route):
                response = self.client.get(reverse(route), self.period)
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse('login'), response.url)
                self.assertNotIn(b'NEUTRAL_VISIBLE', response.content)

    def test_d3_cross_user_and_deleted_id_access_return_404(self):
        for bill in (self.foreign, self.deleted, self.deleted_neutral):
            with self.subTest(bill=bill.pk):
                response = self.client.get(reverse('analytics:api_transactions'), {'id': bill.pk})
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json()['message'], '未找到该记录')
                for route in ('analytics:api_update_status', 'analytics:api_edit_transaction'):
                    response = self.client.post(reverse(route), json.dumps({
                        'id': bill.pk, 'status': '交易成功', 'amount': '1.00'
                    }), content_type='application/json')
                    self.assertEqual(response.status_code, 404)
                    self.assertEqual(response.json()['message'], '账单不存在')
        self.foreign.refresh_from_db()
        self.assertEqual(self.foreign.amount, Decimal('99999.99'))

    def test_lists_and_reports_do_not_leak_other_user_or_deleted_records(self):
        for route in ('analytics:dashboard', 'analytics:overview', 'analytics:imported_bills'):
            response = self.client.get(reverse(route), self.period)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, 'OTHER_USER_SECRET')
            self.assertNotContains(response, 'DELETED_SECRET')
        response = self.client.get(reverse('bills:import_bill'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_bill_count'], visible_bills(self.user).count())

    def test_query_injection_input_does_not_change_scope(self):
        response = self.client.get(reverse('analytics:api_transactions'), dict(
            self.period, category="food' OR 1=1 --"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['transactions'], [])
        response = self.client.get(reverse('analytics:api_transactions'), {'id': '1 OR 1=1'})
        # Invalid numeric identifiers should have an explicit validation response.
        self.assertEqual(response.status_code, 400)

    def test_dashboard_regression_payment_filters_and_navigation(self):
        online = self.dashboard(payment_type='online').context
        offline = self.dashboard(payment_type='offline').context
        self.assertEqual([b.pk for b in online['recent_imports_data']], [self.food.pk])
        self.assertEqual(set(b.pk for b in offline['recent_imports_data']),
                         {self.income.pk, self.transport.pk})
        self.assertEqual(online['online_payment_total'], -38.2)
        self.assertEqual(online['offline_payment_total'], 1973.8)
        self.assertEqual(online['financial_status'], '极佳')
        self.assertEqual([item['key'] for item in online['virtual_category_totals']],
                         ['income', 'shopping', 'entertainment', 'education', 'food', 'services', 'transfer', 'other'])
        transfer = self.dashboard(category='transfer').context
        self.assertIn(self.neutral, transfer['recent_imports_data'])
        self.assertNotIn('category=', transfer['clear_filter_url'])
        api = self.client.get(reverse('analytics:api_transactions'), dict(self.period, payment_type='online'))
        self.assertEqual([t['id'] for t in api.json()['transactions']], [self.food.pk])

    def test_dashboard_regression_quick_ranges_and_bill_date_override(self):
        with patch('analytics.views.datetime') as clock:
            clock.now.return_value = datetime(2026, 12, 15, 12)
            clock.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)
            clock.strptime = datetime.strptime
            clock.combine = datetime.combine
            clock.min = datetime.min
            clock.max = datetime.max
            for quick in ('today', 'yesterday', 'this_week', 'last_week', 'this_month',
                          'last_month', 'this_year', 'last_3_months', 'last_6_months', 'last_year'):
                with self.subTest(quick=quick):
                    response = self.dashboard(quick_range=quick)
                    api = self.client.get(reverse('analytics:api_transactions'), {'quick_range': quick})
                    self.assertEqual(api.status_code, 200)
                    expected = [b.pk for b in response.context['recent_imports_data']][:50]
                    self.assertEqual([b['id'] for b in api.json()['transactions']], expected)
        response = self.dashboard(bill_start_date='2026-11-30', bill_end_date='2026-11-30')
        self.assertEqual([b.pk for b in response.context['recent_imports_data']], [self.outside.pk])

    def test_dashboard_regression_failed_status_and_status_update(self):
        failed = self.bill('expense', '30.00', 'food', status='交易失败', payment_method='wechat')
        before = self.dashboard().context
        self.assertEqual(before['month_expense'], 64.5)
        self.assertEqual(sum(json.loads(before['all_category_values'])), 64.5)
        self.assertIn(failed, before['recent_imports_data'])
        response = self.client.post(reverse('analytics:api_update_status'), json.dumps({
            'id': failed.pk, 'version': failed.version, 'status': '交易成功', **self.period
        }), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['totals']['total_expense'], 94.5)
        self.assertEqual(self.dashboard().context['month_expense'], 94.5)

    def test_dashboard_regression_excel_export_sheets_totals_and_details(self):
        response = self.dashboard(action='export')
        self.assertIn('spreadsheetml', response['Content-Type'])
        workbook = load_workbook(io.BytesIO(response.content), data_only=True)
        self.assertEqual(workbook.sheetnames, ['财务分析概览', '收支分类统计', '明细账单数据'])
        summary = dict(workbook['财务分析概览'].values)
        self.assertEqual(summary['总收入'], 2000.1)
        self.assertEqual(summary['总支出'], 64.5)
        self.assertAlmostEqual(summary['净收支 (结余)'], 1935.6)
        rows = list(workbook['收支分类统计'].values)[1:]
        self.assertAlmostEqual(sum(r[2] for r in rows if r[1] == '支出'), 64.5)
        details = list(workbook['明细账单数据'].values)
        self.assertEqual(len(details) - 1, 4)
        self.assertFalse(any('DELETED_SECRET' in str(r) or 'OTHER_USER_SECRET' in str(r) for r in details))
        workbook.close()

    def test_dashboard_regression_default_order_detail_and_edit(self):
        later = self.bill('expense', '5.00', 'food', trade_time=datetime(2026, 12, 16))
        self.assertEqual(self.dashboard().context['recent_imports_data'][0].pk, later.pk)
        detail = self.client.get(reverse('analytics:api_transactions'), {'id': later.pk})
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()['transactions'][0]['amount'], 5)
        response = self.client.post(reverse('analytics:api_edit_transaction'), json.dumps({
            'id': later.pk, 'version': detail.json()['transactions'][0]['version'], 'description': 'edited'
        }), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        later.refresh_from_db()
        self.assertEqual(later.description, 'edited')

    def test_empty_data_and_invalid_date_fallback_have_visible_results(self):
        response = self.dashboard(start_date='2020-01-01', end_date='2020-01-31')
        self.assertEqual(response.context['month_expense'], 0)
        self.assertEqual(response.context['balance_change'], 0)
        self.assertContains(response, '该时间段暂无中性交易记录')
        self.assertEqual(self.dashboard(start_date='invalid', end_date='invalid').status_code, 200)

    def test_reports_render_without_llm_calls(self):
        with patch('ai_assistant.services.llm_client.OpenAI') as sdk:
            self.dashboard()
            self.overview()
            sdk.assert_not_called()

    def test_ac_05_1_cent_balance_and_all_default_expense_categories(self):
        user = User.objects.create_user('cent_sample')
        self.bill('income', '0.30', 'salary', user=user)
        self.bill('expense', '0.10', 'food', user=user)
        self.client.force_login(user)
        self.assertEqual(self.dashboard().context['balance_change'], 0.2)
        self.assertEqual(self.overview().context['balance'], 0.2)
        self.client.force_login(self.user)
        # All default expense codes must enter both distribution and trend once.
        for index, category in enumerate(ExpenseCategory.objects.filter(user=self.user)):
            self.bill('expense', '1.00', category.code,
                      trade_time=datetime(2026, 12, 20, 12, index))
        c = self.dashboard().context
        expense = self.sql_totals()[1]
        self.assertAlmostEqual(sum(json.loads(c['all_category_values'])), float(expense))
        trend = json.loads(c['category_trend_data'])
        self.assertAlmostEqual(sum(sum(d['data']) for d in trend['datasets']), float(expense))

    def test_overview_dimensions_and_limited_ranges_remain_consistent(self):
        for dimension in ('day', 'week', 'month'):
            with self.subTest(dimension=dimension):
                response = self.overview(time_dimension=dimension, custom_start_date='2020-01-01')
                c = response.context
                self.assertTrue(c['data_limited'])
                self.assertEqual(sum(c['income_expense_data']['expense']), c['total_expense'])
                self.assertEqual(sum(c['expense_category_values']), c['total_expense'])

    def test_d3_p0_eval_fixture_schema_and_deterministic_regression(self):
        samples = json.loads((Path(settings.BASE_DIR) / 'fixtures/eval_samples_p0.json').read_text(encoding='utf-8'))
        required = {'question', 'expected_intent', 'expected_fields', 'expected_answer_type',
                    'sample_type', 'pass_status', 'notes'}
        self.assertGreaterEqual(len(samples), 4)
        for index, sample in enumerate(samples):
            with self.subTest(sample=index):
                self.assertEqual(sample['model'], 'ai_assistant.qaevalsample')
                fields = sample['fields']
                self.assertEqual(set(fields), required)
                expected = fields['expected_fields']
                user = User.objects.create_user('fixture_%s' % index)
                for bill in expected['bills']:
                    self.bill(user=user, **bill)
                for name, qs in [('income', income_qs(user)), ('expense', expense_qs(user))]:
                    actual = qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
                    self.assertEqual(actual, Decimal(expected[name]))
                income, expense, balance = self.sql_totals(user)
                self.assertEqual(balance, Decimal(expected['balance']))
                self.client.force_login(user)
                c = self.dashboard().context
                self.assertEqual(Decimal(str(c['month_income'])), income)
                self.assertEqual(Decimal(str(c['month_expense'])), expense)
                self.assertEqual(Decimal(str(c['balance_change'])), balance)
