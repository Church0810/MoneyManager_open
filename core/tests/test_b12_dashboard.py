from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from bills.models import BillRecord, ExpenseCategory
from bills.services.default_categories import initialize_default_categories
from budget.models import Budget


class B12DashboardTests(TestCase):
    now = datetime(2026, 12, 20, 12)

    def setUp(self):
        self.user = User.objects.create_user('b12-user')
        self.client.force_login(self.user)

    def bill(self, when=None, amount='10', **fields):
        values = dict(user=self.user, record_type='manual', source_platform='manual',
                      category='food', bill_type='expense', amount=Decimal(amount),
                      trade_time=when or self.now, status='交易成功')
        values.update(fields)
        return BillRecord.objects.create(**values)

    def dashboard(self):
        with patch('core.views.timezone.now', return_value=self.now):
            response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        return response

    def test_new_dashboard_has_only_honest_reminder_and_goal_empty_states(self):
        page = self.dashboard()
        self.assertEqual(page.context['reminders'], [])
        self.assertEqual(page.context['financial_goals'], [])
        self.assertContains(page, '暂无提醒，财务状况良好！')
        self.assertContains(page, '财务目标功能暂未开放')
        for text in ('105%', '新功能上线通知', '本月收入已达标', '本月收入达标',
                     '紧急备用金', '旅游基金', '学习提升', '35000', '50000', '设置目标'):
            self.assertNotContains(page, text)
        achievements = page.context['financial_achievements']
        self.assertEqual(achievements['unlocked_count'], 0)
        self.assertEqual(achievements['total'], 4)
        self.assertIn('坚持记录', [item['name'] for item in achievements['locked']])
        self.assertNotContains(page, '目标达成者')

    def test_only_real_budget_warning_renders_without_empty_timestamp(self):
        initialize_default_categories(self.user)
        Budget.objects.create(user=self.user, name='合成餐饮预算', amount=100,
                              category=ExpenseCategory.objects.get(user=self.user, code='food'),
                              period='monthly', start_date=self.now.date().replace(day=1),
                              end_date=self.now.date())
        self.bill(amount='85')
        page = self.dashboard()
        reminders = page.context['reminders']
        self.assertEqual(len(reminders), 1)
        self.assertIn('合成餐饮预算', reminders[0]['title'])
        self.assertContains(page, '已用 ¥85.00 / ¥100.00（85.0%）')
        self.assertNotContains(page, 'class="reminder-time"')
        self.assertNotContains(page, '暂无提醒，财务状况良好！')

    def test_achievement_requires_seven_distinct_consecutive_days_in_history(self):
        start = datetime(2026, 8, 28, 23, 55)
        for day in range(6):
            self.bill(start + timedelta(days=day))
        self.bill(start.replace(hour=8))  # Still six distinct days.
        streak = 'consistent_recorder'

        def achievement_ids(page, group):
            return {item['id'] for item in page.context['financial_achievements'][group]}

        self.assertIn(streak, achievement_ids(self.dashboard(), 'locked'))
        self.bill(start + timedelta(days=8))  # A gap cannot complete the streak.
        self.assertIn(streak, achievement_ids(self.dashboard(), 'locked'))
        self.bill(start + timedelta(days=6))  # Seventh day crosses into September.
        page = self.dashboard()
        self.assertIn(streak, achievement_ids(page, 'unlocked'))
        self.assertNotIn(streak, achievement_ids(page, 'locked'))
        self.assertNotContains(page, '解锁于')

    def test_unconfirmed_deleted_and_other_users_bills_do_not_unlock_achievements(self):
        other = User.objects.create_user('b12-other')
        start = self.now - timedelta(days=12)
        self.bill(start, need_review=True)
        self.bill(start, is_deleted=True, amount='11')
        self.bill(start, user=other)
        self.assertEqual(self.dashboard().context['financial_achievements']['unlocked_count'], 0)
        for day in range(1, 7):
            self.bill(start + timedelta(days=day))
        stats = self.dashboard().context['financial_achievements']
        self.assertEqual({item['id'] for item in stats['unlocked']}, {'first_bill'})
        self.assertIn('consistent_recorder', {item['id'] for item in stats['locked']})

    def test_personality_uses_large_expenses_without_investment_data(self):
        self.bill(amount='2000')
        self.bill(amount='700')
        self.bill(amount='600')
        for income in (None, '5000', '8000'):
            with self.subTest(income=income):
                if income is not None:
                    BillRecord.objects.filter(user=self.user, bill_type='income').delete()
                    self.bill(amount=income, category='salary', bill_type='income')
                page = self.dashboard()
                expected = '储蓄达人' if income == '8000' else '享乐主义者'
                self.assertEqual(page.context['financial_personality']['name'], expected)
                self.assertNotContains(page, '投资爱好者')

    def test_large_expense_ratio_exactly_point_four_is_not_hedonist(self):
        self.bill(amount='1200')
        self.bill(amount='900')
        self.bill(self.now - timedelta(days=1), amount='900')
        self.assertEqual(self.dashboard().context['financial_personality']['name'], '节俭型')

    def test_savings_suggestions_without_income_use_only_applicable_rules(self):
        self.bill(amount='2000')
        self.bill(amount='1000', category='transport')
        self.bill(amount='1000', category='entertainment')
        for day in range(21):
            self.bill(self.now - timedelta(days=day), amount='10', category='shopping')
        self.bill(self.now - timedelta(days=91), amount='5000', category='salary', bill_type='income')
        titles = {item['title'] for item in self.dashboard().context['smart_savings_suggestions']}
        self.assertTrue({'减少餐饮支出', '优化交通方式', '优化娱乐支出'}.isdisjoint(titles))
        self.assertTrue({'优化储蓄结构', '减少冲动购物'}.issubset(titles))

    def test_savings_suggestions_still_use_positive_confirmed_income(self):
        self.bill(amount='6000', category='salary', bill_type='income')
        self.bill(amount='2000')
        self.bill(amount='400', category='transport')
        self.bill(amount='400', category='entertainment')
        titles = {item['title'] for item in self.dashboard().context['smart_savings_suggestions']}
        self.assertTrue({'减少餐饮支出', '优化交通方式', '优化娱乐支出'}.issubset(titles))

    def test_health_change_renders_drop_rise_and_tie(self):
        previous_month = self.now.replace(day=1) - timedelta(days=1)
        last_income = self.bill(previous_month, amount='1000', category='salary', bill_type='income')
        lower = self.dashboard()
        self.assertEqual(lower.context['health_score_change'], -60)
        self.assertContains(lower, '<i class="fas fa-arrow-down"></i>')
        self.assertContains(lower, '较上月下降 60 分')
        self.assertNotContains(lower, '较上月提升')
        self.bill(amount='1000', category='salary', bill_type='income')
        same = self.dashboard()
        self.assertEqual(same.context['health_score_change'], 0)
        self.assertContains(same, '与上月持平')
        self.assertNotContains(same, '较上月下降')
        self.assertNotContains(same, '较上月提升')
        last_income.delete()
        higher = self.dashboard()
        self.assertEqual(higher.context['health_score_change'], 60)
        self.assertContains(higher, '<i class="fas fa-arrow-up"></i>')
        self.assertContains(higher, '较上月提升 60 分')
        self.assertNotContains(higher, '较上月下降')
