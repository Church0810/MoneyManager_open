from datetime import date, datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from bills.models import BillRecord, ExpenseCategory
from budget.models import Budget


class T05BudgetTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('budget_a')
        self.other = User.objects.create_user('budget_b')
        self.category = ExpenseCategory.objects.create(user=self.user, code='food', name='餐饮美食')
        self.budget = Budget.objects.create(user=self.user, name='餐饮', amount=Decimal('800.00'),
            category=self.category, period='monthly', start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
        self.client.force_login(self.user)

    def bill(self, amount, **extra):
        values = dict(user=self.user, category='food', amount=Decimal(amount), bill_type='expense',
            trade_time=datetime(2026, 12, 15), record_type='manual', source_platform='manual',
            counterparty=str(BillRecord.objects.count()))
        values.update(extra)
        return BillRecord.objects.create(**values)

    def fresh(self):
        return Budget.objects.get(user=self.user, pk=self.budget.pk)

    def test_ac_06_3_delete_100_recomputes_640_to_540_next_request(self):
        self.bill('540')
        deleted = self.bill('100')
        response = self.client.get(reverse('budget:budget_detail', args=[self.budget.pk]))
        self.assertEqual(response.context['budget'].actual_amount, Decimal('640.00'))
        self.assertEqual(response.context['budget'].status_color, '#FFB547')
        deleted.is_deleted = True
        deleted.save()
        response = self.client.get(reverse('budget:budget_detail', args=[self.budget.pk]))
        current = response.context['budget']
        self.assertEqual(current.actual_amount, Decimal('540.00'))
        self.assertEqual(current.status_color, '#05CD99')
        self.assertEqual(current.remaining_amount, Decimal('260.00'))
        self.assertEqual(current.usage_percentage, 67.5)
        with connection.cursor() as cursor:
            cursor.execute('SELECT SUM(amount) FROM bills_billrecord WHERE user_id=%s '
                'AND is_deleted=0 AND bill_type=%s AND category=%s '
                'AND trade_time >= %s AND trade_time < %s',
                [self.user.pk, 'expense', 'food', datetime(2026, 12, 1), datetime(2027, 1, 1)])
            self.assertEqual(cursor.fetchone()[0], current.actual_amount)

    def test_ac_06_2_boundary_calculation_and_existing_colors(self):
        for amount, percent, color, over in [
            ('639.20', 79.9, '#05CD99', False), ('640', 80, '#FFB547', False),
            ('800', 100, '#EE5D50', False), ('800.80', 100, '#EE5D50', True),
        ]:
            with self.subTest(actual=amount):
                BillRecord.objects.filter(user=self.user).delete()
                self.bill(amount)
                current = self.fresh()
                self.assertEqual(current.actual_amount / current.amount * 100,
                                 Decimal(amount) / Decimal('8'))
                self.assertEqual(current.usage_percentage, percent)  # existing display caps at 100
                self.assertEqual(current.status_color, color)
                self.assertEqual(current.is_over_budget, over)
                self.assertIn('超支' if over else '正常', current.get_status_display())

    def test_scope_neutral_deleted_income_other_user_category_and_dates_excluded(self):
        self.bill('12.34')
        for extra in [dict(is_deleted=True), dict(bill_type='neutral'), dict(bill_type='income'),
                      dict(user=self.other), dict(category='shopping'),
                      dict(trade_time=datetime(2026, 11, 30)), dict(trade_time=datetime(2027, 1, 1))]:
            self.bill('999.00', **extra)
        self.assertEqual(self.fresh().actual_amount, Decimal('12.34'))
        self.assertIn('正常', self.fresh().get_status_display())

    def test_status_display_also_excludes_deleted_overage_and_handles_empty_category(self):
        self.bill('801', is_deleted=True)
        self.assertEqual(self.fresh().actual_amount, 0)
        self.assertIn('正常', self.fresh().get_status_display())
        self.budget.category = None
        self.assertEqual(self.budget.actual_amount, 0)
        self.assertEqual(self.budget.usage_percentage, 0)
        self.assertIn('正常', self.budget.get_status_display())

    def test_ac_06_3_cache_lives_only_on_model_instance_not_next_request(self):
        bill = self.bill('640')
        cached = self.fresh()
        self.assertEqual(cached.actual_amount, 640)
        bill.is_deleted = True
        bill.save()
        self.assertEqual(cached.actual_amount, 640)
        self.assertEqual(self.fresh().actual_amount, 0)
        self.client.logout()
        response = self.client.get(reverse('budget:budget_detail', args=[self.budget.pk]))
        self.assertEqual(response.status_code, 302)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse('budget:budget_detail', args=[self.budget.pk])).status_code, 404)
