import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from contextlib import contextmanager
from django.db import connection
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories
from budget.models import Budget, BudgetAdjustment, SavingsGoal
from budget.services import budget_state
from ai_assistant.hooks import budget_recalculation_requested
from ai_assistant.services.query_tools import budget_check, savings_progress


class T12BudgetTests(TestCase):
    @contextmanager
    def captureOnCommitCallbacks(self, execute=False):
        # Django 3.1: collect callbacks queued inside the test transaction.
        start = len(connection.run_on_commit)
        yield
        if execute:
            for _, callback in connection.run_on_commit[start:]: callback()

    def setUp(self):
        self.user = User.objects.create_user('budget12')
        initialize_default_categories(self.user)
        self.category = self.user.expense_categories.get(code='food')
        self.today = date.today()
        self.start = self.today.replace(day=1)
        self.end = (self.start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        self.client.force_login(self.user)
        self.budget = Budget.objects.create(user=self.user, name='餐饮预算', amount=800,
            category=self.category, period='monthly', start_date=self.start, end_date=self.end)

    def bill(self, amount, **extra):
        values = dict(user=self.user, amount=Decimal(amount), category='food', bill_type='expense',
            trade_time=datetime.combine(self.today, datetime.min.time()), counterparty=str(BillRecord.objects.count()))
        values.update(extra)
        return BillRecord.objects.create(**values)

    def test_ac_06_1_zero_and_negative_invalid_overlap_and_new_valid_budget(self):
        self.budget.delete()
        data = dict(name='餐饮', category=self.category.pk, period='monthly',
                    start_date=str(self.start), end_date=str(self.end))
        for invalid in ('0', '-1', 'NaN', '12.345'):
            self.client.post(reverse('budget:budget_create'), {**data,'amount':invalid})
            self.assertEqual(Budget.objects.count(), 0)
        self.client.post(reverse('budget:budget_create'), {**data,'amount':'800'})
        budget=Budget.objects.get(user=self.user)
        self.assertEqual(budget.actual_amount, 0)
        self.assertEqual(budget.usage_percentage, 0)
        self.client.post(reverse('budget:budget_create'), {**data,'amount':'900'})
        self.assertEqual(Budget.objects.count(), 1)

    def test_ac_06_2_sc09_four_boundaries_on_budget_and_reports(self):
        bill = self.bill('639.20')
        for amount, color, warning, label in [('639.20','#05CD99',False,''),
             ('640','#FFB547',True,'橙色预警'), ('800','#EE5D50',True,'红色预警：已达预算上限'),
             ('800.80','#EE5D50',True,'红色超支标记')]:
            bill.amount=Decimal(amount); bill.save()
            current=Budget.objects.get(pk=self.budget.pk, user=self.user)
            state=budget_state(current)
            self.assertEqual((state['color'],state['warning']), (color,warning))
            for url in (reverse('budget:budget_detail',args=[current.pk]), reverse('analytics:dashboard'),reverse('analytics:overview')):
                response=self.client.get(url)
                self.assertContains(response,color)
                if warning: self.assertContains(response,label)
            if amount=='800.80': self.assertContains(response, '超支 0.80 元')
        self.assertEqual(BillRecord.objects.count(),1)  # no automatic action

    def test_ac_06_3_hook_after_write_edit_delete_and_no_stale_next_request(self):
        with patch('budget.signals.recalculate_user', wraps=__import__('budget.services', fromlist=['recalculate_user']).recalculate_user) as recalc:
            with self.captureOnCommitCallbacks(execute=True): bill=self.bill('640')
            self.assertTrue(recalc.called)
            with self.captureOnCommitCallbacks(execute=True):
                bill.amount=Decimal('540'); bill.save()
            self.assertEqual(recalc.call_count,2)
            result=budget_recalculation_requested.send(sender=self.__class__, user_id=self.user.pk,bill_id=bill.pk)
            self.assertEqual(result[0][1][0]['actual'],540)
            with self.captureOnCommitCallbacks(execute=True):
                bill.is_deleted=True; bill.save()
            response=self.client.get(reverse('budget:budget_detail',args=[self.budget.pk]))
            self.assertEqual(response.context['actual_expenses'],0)
            self.assertEqual(list(response.context['recent_expenses']),[])
        self.assertEqual(BudgetAdjustment.objects.count(),0)

    def test_ac_06_4_reason_required_atomic_adjustment_and_user_time(self):
        url=reverse('budget:budget_adjust',args=[self.budget.pk])
        for reason in ('','   '):
            self.client.post(url, {'adjust_amount':'200','reason':reason})
        self.budget.refresh_from_db(); self.assertEqual(self.budget.amount,800)
        self.assertEqual(BudgetAdjustment.objects.count(),0)
        self.client.post(url, {'adjust_amount':'200','reason':'聚餐增多'})
        self.budget.refresh_from_db();self.assertEqual(self.budget.amount,1000)
        adjustment=BudgetAdjustment.objects.get(budget=self.budget)
        self.assertEqual((adjustment.adjust_amount,adjustment.adjust_type,adjustment.reason,adjustment.adjusted_by),
                         (200,'increase','聚餐增多',self.user))
        self.assertIsNotNone(adjustment.adjusted_at)

    def test_ac_06_5_budget_ask_equals_page_and_tool(self):
        self.bill('801'); self.bill('1500',bill_type='neutral'); self.bill('100',is_deleted=True)
        facts=budget_check(self.user,'本月')['facts']
        with patch('ai_assistant.services.intent.llm_client.chat_json',side_effect=[
                {'intent':'budget_check','params':{'period':'本月'}},{'explanation':'结果依据当前有效账单计算。'}]):
            body=self.client.post(reverse('ai_assistant:ask'),json.dumps({'question':'这月预算超支了吗'}),content_type='application/json').json()
        self.assertEqual(Decimal(body['facts']['items'][0]['actual']),facts['items'][0]['actual'])
        self.assertEqual(facts['items'][0]['actual'],801)
        self.assertIn('801.00',body['answer_text'])

    def test_edit_cannot_bypass_adjustment_reason(self):
        url=reverse('budget:budget_edit',args=[self.budget.pk])
        data=dict(name='餐饮',amount='1000',category=self.category.pk,period='monthly',
                  start_date=str(self.start),end_date=str(self.end),is_active='on')
        self.client.post(url,data)
        self.budget.refresh_from_db();self.assertEqual(self.budget.amount,800)
        self.client.post(url,{**data,'reason':'聚餐增多'})
        self.budget.refresh_from_db();self.assertEqual(self.budget.amount,1000)
        self.assertEqual(BudgetAdjustment.objects.get(budget=self.budget).adjust_amount,200)

    def test_ac_06_6_savings_page_ask_same_decimal_40_percent_get_read_only(self):
        goal=SavingsGoal.objects.create(user=self.user,name='模拟储蓄',target_amount=3000,current_amount=1200,
            disposable_amount=0,period='monthly',start_date=self.start,end_date=self.end)
        facts=savings_progress(self.user,goal.pk)['facts']
        response=self.client.get(reverse('budget:savings_goal_detail',args=[goal.pk]))
        self.assertEqual(response.context['projection'],facts)
        self.assertContains(response,'40.00%')
        self.client.get(reverse('budget:budget_tracking'))
        goal.refresh_from_db();self.assertEqual(goal.current_amount,1200)
        with patch('ai_assistant.services.intent.llm_client.chat_json',side_effect=[
                {'intent':'savings_progress','params':{'goal_id':goal.pk}},{'explanation':'结果依据当前有效账单计算。'}]):
            body=self.client.post(reverse('ai_assistant:ask'),json.dumps({'question':'储蓄完成多少'}),content_type='application/json').json()
        self.assertEqual(Decimal(body['facts']['forecast']),facts['forecast'])
        self.assertIn('40.00%',body['answer_text'])

    def test_ac_06_7_expired_status_no_repeated_warning_and_missing_category(self):
        self.budget.end_date=self.today-timedelta(days=1);self.budget.start_date=self.today-timedelta(days=30);self.budget.save()
        self.bill('801',trade_time=datetime.combine(self.today-timedelta(days=2),datetime.min.time()))
        response=self.client.get(reverse('budget:budget_detail',args=[self.budget.pk]))
        self.assertContains(response,'周期：已结束')
        self.assertContains(response,'额度：已超支')
        self.assertNotContains(response,'红色超支标记')
        self.budget.category=None;self.budget.save()
        response=self.client.get(reverse('budget:budget_detail',args=[self.budget.pk]))
        self.assertContains(response,'重新绑定分类')
