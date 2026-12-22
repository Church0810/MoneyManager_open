from datetime import date, datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bills.models import BillRecord, ExpenseCategory, PrivacyDeletionAudit
from budget.models import Budget
from notes.models import Note


class SystemQAFixTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('qa-fix-owner')
        cls.other = users.create_user('qa-fix-other')
        for user in (cls.owner, cls.other):
            category = ExpenseCategory.objects.create(user=user, name='餐饮', code='food')
            Budget.objects.create(
                user=user, name=f'{user.username} 的预算', category=category,
                amount='200.00', period='monthly', start_date=date(2026, 1, 1), end_date=date(2026, 1, 31),
            )
            Note.objects.create(user=user, title='小记', content='合成数据')
            BillRecord.objects.create(
                user=user, trade_time=datetime(2026, 1, 15, 12),
                bill_type='expense', record_type='manual', category='food', amount='38.50',
            )
        BillRecord.objects.create(
            user=cls.owner, trade_time=datetime(2026, 1, 20, 12),
            bill_type='expense', record_type='manual', category='food', amount='100.00', is_deleted=True,
        )

    def setUp(self):
        self.client.force_login(self.owner)
        self.comparison = reverse('budget:budget_comparison')

    def test_retired_profile_actions_preserve_both_users_data(self):
        profile = reverse('profile')
        models = (BillRecord, Note, Budget, PrivacyDeletionAudit)
        before = [list(model.objects.order_by('pk').values_list('pk', flat=True)) for model in models]
        for action in ('clear_all_data', 'clear_selected_data'):
            with self.subTest(action=action):
                response = self.client.post(profile, {
                    'action': action, 'data_types': ['all', 'bills', 'notes', 'budgets'],
                })
                self.assertRedirects(response, profile + '#v-pills-data', fetch_redirect_response=False)
                self.assertEqual(
                    [list(model.objects.order_by('pk').values_list('pk', flat=True)) for model in models], before,
                )
        response = self.client.get(profile)
        self.assertContains(response, '旧的清除入口已停用')
        self.assertNotContains(response, 'clearDataForm')
        self.assertContains(response, 'id="privacy-prepare"', count=1)
        self.assertContains(response, '预算、储蓄目标')

    def test_valid_slash_and_iso_dates_keep_owner_only_expense_totals(self):
        for start, end in [('2026/01/01', '2026/01/16'), ('2026-01-01', '2026-01-16')]:
            with self.subTest(start=start):
                response = self.client.get(self.comparison, {'start_date': start, 'end_date': end})
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, self.other.username)
                self.assertEqual(len(response.context['comparison_data']), 1)
                self.assertEqual(response.context['comparison_data'][0]['actual_expenses'], Decimal('38.50'))
        response = self.client.get(self.comparison, {'start_date': '2026/01/16'})
        self.assertEqual(response.context['comparison_data'][0]['actual_expenses'], Decimal('0.00'))

    def test_invalid_and_reversed_ranges_show_chinese_error_instead_of_results(self):
        for params, error in (
            ({'start_date': '2026/02/30'}, '请输入有效的开始日期'),
            ({'end_date': '明天'}, '请输入有效的结束日期'),
            ({'start_date': '2026/01/20', 'end_date': '2026-01-01'}, '结束日期不能早于开始日期'),
        ):
            with self.subTest(params=params):
                response = self.client.get(self.comparison, params)
                self.assertContains(response, error)
                self.assertEqual(response.context['comparison_data'], [])
                self.assertNotContains(response, '暂无预算数据')

    def test_reset_link_clears_both_inputs_and_restores_results(self):
        filtered = self.client.get(self.comparison, {'start_date': '2026/01/16', 'end_date': '2026/01/31'})
        self.assertContains(filtered, f'href="{self.comparison}"')
        reset = self.client.get(self.comparison)
        for name in ('start_date', 'end_date'):
            self.assertContains(reset, f'<input type="text" id="{name}" name="{name}"')
            self.assertIsNone(reset.context['date_filter'][name].value())
        self.assertContains(reset, 'value="" placeholder="YYYY/MM/DD"', count=2)
        self.assertNotContains(reset, 'value="None"')
        self.assertEqual(reset.context['comparison_data'][0]['actual_expenses'], Decimal('38.50'))
