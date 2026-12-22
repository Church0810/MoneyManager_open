from datetime import datetime, date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User, AnonymousUser
from django.db import connection
from django.test import TestCase

from ai_assistant.services.query_tools import run_tool, parse_period, TOOLS
from bills.models import BillRecord, ExpenseCategory
from bills.services.default_categories import initialize_default_categories
from budget.models import Budget, SavingsGoal


class T09QueryToolTests(TestCase):
    def setUp(self):
        self.a = User.objects.create_user('tools_a')
        self.b = User.objects.create_user('tools_b')
        initialize_default_categories(self.a); initialize_default_categories(self.b)
        self.today = patch('ai_assistant.services.query_tools.local_today', return_value=date(2026, 12, 16))
        self.today.start(); self.addCleanup(self.today.stop)

    def bill(self, amount, category='food', month=12, **extra):
        values = dict(user=self.a, amount=Decimal(amount), category=category, bill_type='expense',
            trade_time=datetime(2026, month, 15), source_platform='manual', record_type='manual',
            counterparty=str(BillRecord.objects.count()))
        values.update(extra)
        return BillRecord.objects.create(**values)

    def test_ac_04_1_sum_150_matches_independent_parameterized_sql_and_ids(self):
        bills = [self.bill(value, month=11) for value in ('38', '52', '60')]
        self.bill('999', month=11, user=self.b)
        result = run_tool(self.a, 'sum_by_category', {'period': '上个月', 'category_code': 'food'})
        with connection.cursor() as cursor:
            cursor.execute('SELECT SUM(amount) FROM bills_billrecord WHERE user_id=%s AND is_deleted=0 '
                'AND bill_type=%s AND category=%s AND trade_time >= %s AND trade_time < %s',
                [self.a.pk, 'expense', 'food', datetime(2026, 11, 1), datetime(2026, 12, 1)])
            self.assertEqual(result['facts']['total'], cursor.fetchone()[0])
        self.assertEqual(result['facts']['total'], Decimal('150.00'))
        self.assertEqual(result['bill_ids'], sorted(bill.pk for bill in bills))
        self.assertEqual(result['query_snapshot']['user_id'], self.a.pk)

    def test_ac_04_2_compare_difference_50_and_two_periods(self):
        self.bill('200', category='transport'); self.bill('150', category='transport', month=11)
        result = run_tool(self.a, 'category_compare', {'category_code': 'transport', 'period_a': '本月', 'period_b': '上月'})
        self.assertEqual(result['facts'], {'a': Decimal('200'), 'b': Decimal('150'), 'diff': Decimal('50')})
        self.assertEqual(len(result['bill_ids']), 2)

    def test_ac_04_3_summary_excludes_neutral_in_expense_and_balance(self):
        self.bill('800'); self.bill('1500', category='credit_card_repayment', bill_type='neutral')
        self.bill('2000', category='salary', bill_type='income')
        result = run_tool(self.a, 'income_expense_summary', {'period': '这月'})
        self.assertEqual(result['facts'], {'income': Decimal('2000'), 'expense': Decimal('800'), 'balance': Decimal('1200')})
        self.assertEqual(len(result['bill_ids']), 2)
        self.assertIn('不含中性交易', result['query_snapshot']['scope'])

    def test_ac_04_4_ec11_deleted_100_excluded_from_700_and_provenance(self):
        kept = self.bill('700'); deleted = self.bill('100', is_deleted=True)
        result = run_tool(self.a, 'income_expense_summary', {'period': '本月'})
        self.assertEqual(result['facts']['expense'], Decimal('700'))
        self.assertEqual(result['bill_ids'], [kept.pk])
        self.assertNotIn(deleted.pk, result['query_snapshot']['bill_ids'])

    def test_ac_04_9_ec04_injected_unknown_tools_metrics_categories_and_user_params_refused(self):
        self.bill('10')
        for name, params in [
            ('delete', {}), ('sum_by_category', {'period': '本月', 'category_code': "food' OR 1=1 --"}),
            ('income_expense_summary', {'period': '本月', 'user_id': self.b.pk}),
            ('income_expense_summary', {'period': '本月', 'metric': 'password'}),
            ('sum_by_category', {'period': '本月', 'category_code': 'credit_card_repayment'}),
            ('income_expense_summary', {'period': "2026-12'; DROP TABLE bills_billrecord;--"}),
            ('trend', {'months': 3, 'bill_type': 'neutral'}),
        ]:
            with self.subTest(name=name, params=params), self.assertRaises(ValueError):
                run_tool(self.a, name, params)
        self.assertEqual(BillRecord.objects.count(), 1)
        self.assertEqual(set(TOOLS), {'sum_by_category','income_expense_summary','category_compare','trend','budget_check','savings_progress'})

    def test_ec05_future_period_returns_zero_and_no_ids(self):
        self.bill('100')
        result = run_tool(self.a, 'sum_by_category', {'period': '下月', 'category_code': 'food'})
        self.assertEqual(result['facts']['total'], 0)
        self.assertEqual(result['bill_ids'], [])

    def test_period_backend_week_year_range_validation(self):
        self.assertEqual(parse_period('这周'), (date(2026,12,14), date(2026,12,21)))
        self.assertEqual(parse_period('上周'), (date(2026,12,7), date(2026,12,14)))
        self.assertEqual(parse_period('今年'), (date(2026,1,1), date(2027,1,1)))
        self.assertEqual(parse_period({'start':'2026-12-01','end':'2026-12-31'}), (date(2026,12,1),date(2027,1,1)))
        self.assertEqual(parse_period('周期：本月的记录'), (date(2026, 12, 1), date(2027, 1, 1)))
        self.assertEqual(parse_period('查询月份为 2026-11'), (date(2026, 11, 1), date(2026, 12, 1)))
        self.assertEqual(parse_period('查询明天的记录'), (date(2026, 12, 17), date(2026, 12, 18)))
        for value in ('2026-13', '查询日期 2026-12-16', '上月到本月',
                      {'start':'2026-12-02','end':'2026-12-01'}, [], None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_period(value)

    def test_trend_orm_aggregate_zero_fill_and_scope(self):
        self.bill('38', month=11); self.bill('52'); self.bill('999', is_deleted=True)
        result = run_tool(self.a, 'trend', {'months':3,'bill_type':'expense'})
        self.assertEqual([row['total'] for row in result['facts']['series']], [0,38,52])
        self.assertEqual(len(result['bill_ids']), 2)

    def test_budget_and_savings_six_tool_results_are_backend_scoped(self):
        category = ExpenseCategory.objects.get(user=self.a, code='food')
        Budget.objects.create(user=self.a, name='餐饮', amount=800, category=category, period='monthly',
                              start_date=date(2026,12,1), end_date=date(2026,12,31))
        self.bill('640'); self.bill('999', is_deleted=True); self.bill('999', user=self.b)
        result = run_tool(self.a, 'budget_check', {'period':'本月'})
        self.assertEqual(result['facts']['items'][0]['actual'], Decimal('640'))
        self.assertEqual(result['facts']['items'][0]['usage'], Decimal('80'))
        self.assertEqual(result['facts']['items'][0]['diff'], Decimal('160'))
        goal = SavingsGoal.objects.create(user=self.a, name='储蓄', target_amount=3000, current_amount=1200,
            period='monthly', start_date=date(2026,12,1),end_date=date(2026,12,31))
        facts = run_tool(self.a, 'savings_progress', {'goal_id':goal.pk})['facts']
        self.assertEqual(facts['pct'], Decimal('40'))
        self.assertEqual(facts['forecast'], Decimal('2325.00'))
        with self.assertRaises(ValueError): run_tool(self.b,'savings_progress',{'goal_id':goal.pk})
        with self.assertRaises(ValueError): run_tool(AnonymousUser(),'income_expense_summary',{'period':'本月'})
