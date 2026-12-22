from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories
from budget.models import Budget, SavingsGoal


class BudgetAndLedgerJourneyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user('journey_budget')
        cls.other = get_user_model().objects.create_user('journey_other')
        initialize_default_categories(cls.user)
        cls.budget = Budget.objects.create(
            user=cls.user, name='本期餐饮预算', amount=130, period='monthly',
            category=cls.user.expense_categories.get(code='food'),
            start_date=date(2026, 12, 1), end_date=date(2026, 12, 31),
        )

    def setUp(self):
        self.client.force_login(self.user)

    def bill(self, day, amount, **overrides):
        return BillRecord.objects.create(**{
            'user': self.user, 'trade_time': datetime.combine(day, time(12)),
            'amount': Decimal(amount), 'category': 'food', 'bill_type': 'expense',
            'record_type': 'manual', **overrides,
        })

    def test_budget_comparison_only_sums_dates_inside_both_windows(self):
        self.bill(date(2026, 11, 30), '150')
        self.bill(date(2026, 12, 1), '27')
        self.bill(date(2026, 12, 31), '60')
        self.bill(date(2027, 1, 1), '200')
        for i, overrides in enumerate(({'bill_type': 'neutral'}, {'is_deleted': True},
                                       {'need_review': True}, {'user': self.other})):
            self.bill(date(2026, 12, 1), '500', product_desc=f'排除样本 {i}', **overrides)

        url = reverse('budget:budget_comparison')
        for dates, expected in (
            ({}, '87'),
            ({'start_date': '2026-11-30', 'end_date': '2027-01-01'}, '87'),
            ({'start_date': '2026/11/30'}, '87'),
            ({'end_date': '2027-01-01'}, '87'),
            ({'start_date': '2026-12-02'}, '60'),
            ({'end_date': '2026-12-01'}, '27'),
        ):
            with self.subTest(dates=dates):
                rows = self.client.get(url, dates).context['comparison_data']
                self.assertEqual(rows[0]['actual_expenses'], Decimal(expected))
        self.assertEqual(self.client.get(url, {'end_date': '2026-11-30'})
                         .context['comparison_data'], [])

    def test_invalid_calendar_date_has_error_and_reset(self):
        for view in ('budget:budget_list', 'budget:budget_tracking', 'analytics:imported_bills'):
            with self.subTest(view=view):
                url = reverse(view)
                response = self.client.get(url, {'start_date': '2026-02-30'})
                self.assertContains(response, '请输入有效的开始日期')
                self.assertContains(response, f'<a href="{url}">重置日期筛选</a>')
                self.assertNotContains(response, '没有找到匹配的账单记录')
                self.assertNotContains(response, '暂无储蓄目标')
                self.assertNotContains(response, '开启你的第一笔预算')

    def test_reversed_dates_report_validation_error_instead_of_empty_state(self):
        for view in ('budget:budget_list', 'budget:budget_tracking', 'budget:budget_comparison',
                     'analytics:imported_bills'):
            with self.subTest(view=view):
                response = self.client.get(reverse(view), {
                    'start_date': '2026-12-02', 'end_date': '2026-12-01',
                })
                self.assertContains(response, '结束日期不能早于开始日期')
                self.assertNotContains(response, '没有找到匹配的账单记录')
                self.assertNotContains(response, '暂无储蓄目标')
                self.assertNotContains(response, '开启你的第一笔预算')

    def test_valid_date_filter_can_return_an_ordinary_empty_ledger(self):
        response = self.client.get(reverse('analytics:imported_bills'), {
            'start_date': '2026-12-01', 'end_date': '2026-12-02',
        })
        self.assertContains(response, '没有找到匹配的账单记录')
        self.assertNotContains(response, '请更正日期筛选')

    def test_date_filters_retain_budget_start_and_savings_end_semantics(self):
        self.goal('100', end=date(2026, 12, 15))
        params = {'start_date': '2026-12-10', 'end_date': '2026-12-20'}
        self.assertFalse(self.client.get(reverse('budget:budget_list'), params).context['budgets'])
        tracking = self.client.get(reverse('budget:budget_tracking'), params)
        self.assertEqual(len(tracking.context['savings_goals']), 1)
        self.assertContains(tracking, 'value="2026-12-10"')

    def test_deleted_filtered_bill_is_excluded_and_empty_state_rendered(self):
        bill = self.bill(date(2026, 12, 2), '10')
        other_bill = self.bill(date(2026, 12, 3), '11')
        url = reverse('analytics:imported_bills')
        filters = {'bill_id': bill.pk, 'bill_type': 'expense'}
        self.assertContains(self.client.get(url, filters), '1 条记录')
        reply = self.client.post(reverse('bills:delete_bill', args=[bill.pk]))
        self.assertTrue(reply.json()['success'])
        response = self.client.get(url, filters)
        self.assertContains(response, '0 条记录')
        self.assertContains(response, '没有找到匹配的账单记录')
        self.assertNotContains(response, f'bill-row-{other_bill.pk}')
        bill.refresh_from_db()
        self.assertTrue(bill.is_deleted)

    def test_page_index_falls_back_when_its_last_bill_is_deleted(self):
        newest = self.bill(date(2026, 12, 3), '11')
        oldest = self.bill(date(2026, 12, 2), '10')
        url = reverse('analytics:imported_bills')
        filters = {'page': 2, 'page_size': 1, 'bill_type': 'expense'}
        self.assertContains(self.client.get(url, filters), f'bill-row-{oldest.pk}')
        self.assertTrue(self.client.post(reverse('bills:delete_bill', args=[oldest.pk])).json()['success'])
        response = self.client.get(url, filters)
        self.assertEqual(response.context['page_obj'].number, 1)
        self.assertContains(response, f'bill-row-{newest.pk}')
        self.assertContains(response, '1 条记录')

    def goal(self, current, *, end=None):
        today = timezone.localdate() if timezone.is_aware(timezone.now()) else timezone.now().date()
        return SavingsGoal.objects.create(
            user=self.user, name='储蓄进度测试', target_amount=Decimal('300'),
            current_amount=Decimal(current), disposable_amount=Decimal('5000'),
            period='monthly', start_date=today - timedelta(days=1),
            end_date=end or today + timedelta(days=15),
        )

    def test_savings_target_met_has_zero_remaining_without_closing_cycle(self):
        for current, remaining in (('299.99', '0.01'), ('300.00', '0.00'), ('310.00', '0.00')):
            with self.subTest(current=current):
                goal = self.goal(current)
                detail = self.client.get(reverse('budget:savings_goal_detail', args=[goal.pk]))
                self.assertEqual(detail.context['remaining'], Decimal(remaining))
                self.assertEqual(detail.context['status'], 'ongoing')
                tracking = self.client.get(reverse('budget:budget_tracking'))
                row = next(item for item in tracking.context['savings_goals'] if item['goal'].pk == goal.pk)
                self.assertEqual(row['remaining'], Decimal(remaining))
                if current == '299.99':
                    self.assertNotContains(detail, '已达到储蓄金额目标')
                    self.assertNotContains(tracking, '已达到储蓄金额目标')
                else:
                    self.assertContains(detail, '已达到储蓄金额目标')
                    self.assertContains(tracking, '已达到储蓄金额目标')
                self.assertNotContains(detail, '¥-10.00')
                self.assertNotContains(tracking, '¥-10.00')
