from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from bills.models import BillRecord, ExpenseCategory
from bills.services.default_categories import initialize_default_categories
from budget.models import Budget
from core.views import previous_month_bounds


class PreviousMonthBoundsTests(TestCase):
    def test_previous_month_bounds_cover_full_month_and_year_boundary(self):
        start, end = previous_month_bounds(datetime(2027, 1, 1))
        self.assertEqual(start, datetime(2026, 12, 1))
        self.assertEqual(end, datetime(2026, 12, 31, 23, 59, 59))

    def test_previous_month_bounds_cover_february_from_month_end(self):
        start, end = previous_month_bounds(datetime(2026, 3, 1))
        self.assertEqual(start, datetime(2026, 2, 1))
        self.assertEqual(end, datetime(2026, 2, 28, 23, 59, 59))


class B13DashboardLastMonthTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('b13-dashboard')
        self.client.force_login(self.user)

    def bill(self, when, amount, bill_type='expense', **fields):
        values = dict(
            user=self.user,
            record_type='manual',
            source_platform='manual',
            trade_time=when,
            bill_type=bill_type,
            amount=Decimal(amount),
            category='salary' if bill_type == 'income' else 'food',
            status='交易成功',
        )
        values.update(fields)
        return BillRecord.objects.create(**values)

    def dashboard(self, now):
        with patch('core.views.timezone.now', return_value=now):
            self.client.force_login(self.user)
            response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        return response

    def test_midmonth_income_counts_for_health_and_monthly_change(self):
        self.bill(datetime(2026, 11, 15, 12), '100', bill_type='income')
        page = self.dashboard(datetime(2026, 12, 22, 12))
        self.assertEqual(page.context['health_score_change'], -60)
        self.assertEqual(page.context['monthly_income_change'], -100.0)
        self.assertContains(page, '<i class="fas fa-arrow-down"></i>')
        self.assertContains(page, '较上月下降 60 分')

    def test_midmonth_and_month_end_expenses_both_affect_previous_health(self):
        initialize_default_categories(self.user)
        category = ExpenseCategory.objects.get(user=self.user, code='food')
        Budget.objects.create(
            user=self.user, name='11月餐饮预算', amount=80,
            category=category, period='monthly',
            start_date=datetime(2026, 11, 1).date(),
            end_date=datetime(2026, 11, 30).date(),
        )
        self.bill(datetime(2026, 11, 10, 12), '30')
        self.bill(datetime(2026, 11, 30, 12), '20')
        self.bill(datetime(2026, 11, 5, 12), '100', bill_type='income')
        page = self.dashboard(datetime(2026, 12, 22, 12))
        self.assertEqual(page.context['monthly_expense_change'], -100.0)
        # Full month: savings score 30 plus budget score 5; current month score is 0.
        self.assertEqual(page.context['health_score_change'], -35)

    def test_january_compares_all_december_and_excludes_november_and_january(self):
        self.bill(datetime(2026, 12, 1), '10', bill_type='income')
        self.bill(datetime(2026, 12, 31, 23, 59, 59), '20', bill_type='income')
        self.bill(datetime(2026, 11, 30, 23, 59, 59), '30', bill_type='income')
        self.bill(datetime(2027, 1, 1), '40', bill_type='income')
        page = self.dashboard(datetime(2027, 1, 15, 12))
        # Current January is 40 and complete December is 30; November is excluded.
        self.assertEqual(page.context['monthly_income'], 40.0)
        self.assertEqual(page.context['monthly_income_change'], Decimal('33.3'))
        self.assertEqual(page.context['health_score_change'], 0)

    def test_february_boundaries_are_complete_and_month_start_is_current_month(self):
        self.bill(datetime(2026, 2, 1), '10', bill_type='income')
        self.bill(datetime(2026, 2, 28, 23, 59, 59), '20', bill_type='income')
        page = self.dashboard(datetime(2026, 3, 31, 12))
        self.assertEqual(page.context['monthly_income'], 0.0)
        self.assertEqual(page.context['monthly_income_change'], -100.0)
        self.assertEqual(page.context['health_score_change'], -60)


class B14DashboardDataApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('b14-dashboard-api')
        self.client.force_login(self.user)

    def bill(self, when, amount, bill_type):
        return BillRecord.objects.create(
            user=self.user,
            record_type='manual',
            source_platform='manual',
            trade_time=when,
            bill_type=bill_type,
            amount=Decimal(amount),
            category='salary' if bill_type == 'income' else 'food',
            status='交易成功',
        )

    def api(self, now):
        with patch('core.views.timezone.now', return_value=now):
            self.client.force_login(self.user)
            response = self.client.get(reverse('dashboard_data'))
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_api_returns_existing_fields_with_naive_datetime_month_bounds(self):
        self.bill(datetime(2026, 11, 15), '100', 'income')
        data = self.api(datetime(2026, 12, 22))
        self.assertEqual(set(data), {
            'balance', 'balance_change', 'income', 'expense', 'month_income',
            'month_expense', 'total_income', 'total_expense',
        })
        self.assertEqual(data['balance_change'], '0.00')
        self.assertEqual(data['month_income'], 0)
        self.assertEqual(data['month_expense'], 0)
        self.assertEqual(data['total_income'], '100.00')

    def test_api_balance_change_uses_full_previous_month_and_current_month_only(self):
        self.bill(datetime(2026, 10, 15), '30', 'income')
        self.bill(datetime(2026, 11, 15), '100', 'income')
        self.bill(datetime(2026, 11, 10), '30', 'expense')
        data = self.api(datetime(2026, 12, 22))
        # Lifetime balance is 100; November balance is 70; December fields stay empty.
        self.assertEqual(data['balance'], '100.00')
        self.assertEqual(data['balance_change'], '30.00')
        self.assertEqual(data['month_income'], 0)
        self.assertEqual(data['month_expense'], 0)

    def test_api_january_balance_delta_includes_all_of_december(self):
        self.bill(datetime(2026, 12, 1), '10', 'income')
        self.bill(datetime(2026, 12, 31, 23, 59, 59), '20', 'income')
        self.bill(datetime(2027, 1, 1), '40', 'income')
        data = self.api(datetime(2027, 1, 15))
        self.assertEqual(data['balance'], '70.00')
        self.assertEqual(data['balance_change'], '40.00')
        self.assertEqual(data['month_income'], '40.00')
        self.assertEqual(data['month_expense'], 0)
