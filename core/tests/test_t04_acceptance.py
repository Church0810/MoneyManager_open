import io
import json
import logging
import re
import sys
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User, AnonymousUser
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, RequestFactory, override_settings
from django.urls import reverse
from django.views.debug import SafeExceptionReporterFilter, ExceptionReporter

from bills.models import BillRecord, ExpenseCategory, IncomeCategory, NeutralCategory
from bills.services.default_categories import (
    CATEGORY_MODELS, initialize_default_categories, inventory_all_users, repair_all_users,
)
from budget.models import Budget, SavingsGoal
from core.views import register_view, forget_password_step2, profile_view
from smart_suggestions.models import Conversation, Suggestion, SuggestionFeedback


# Independent §8.2 oracle: do not derive expected codes from production defaults.
SPEC_CODES = {
    'expense': set('shopping food transport utilities hotel_travel entertainment medical '
                   'education finance_insurance transfer_repayment scan_payment other'.split()),
    'income': set('transfer salary bonus investment_income red_packet refund other_income'.split()),
    'neutral': set('internal_transfer credit_card_repayment loan_repayment investment_allocation '
                   'reimbursement_advance other_neutral'.split()),
}


class T04AccountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a = User.objects.create_user('t04_account_a', password='old-password')
        cls.b = User.objects.create_user('t04_account_b', password='old-password')
        cls.b.profile.security_question = '测试问题'
        cls.b.profile.security_answer = 'PRIVATE_ANSWER_04'
        cls.b.profile.save()
        cls.bill = BillRecord.objects.create(
            user=cls.b, record_type='manual', source_platform='manual',
            trade_time=datetime(2026, 12, 1), bill_type='expense',
            amount=Decimal('19.73'), category='food', description='PRIVATE_BILL_04')
        cls.deleted = BillRecord.objects.create(
            user=cls.a, record_type='manual', source_platform='manual',
            trade_time=datetime(2026, 12, 2), bill_type='expense', is_deleted=True,
            amount=Decimal('20.83'), category='food', description='PRIVATE_DELETED_04')
        cls.budget = Budget.objects.create(
            user=cls.b, name='PRIVATE_BUDGET_04', amount=Decimal('170.00'),
            period='monthly', start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
        cls.goal = SavingsGoal.objects.create(
            user=cls.b, name='PRIVATE_GOAL_04', target_amount=Decimal('300.00'),
            period='monthly', start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
        cls.conv = Conversation.objects.create(user=cls.b, title='PRIVATE_CONV_04')
        cls.suggestion = Suggestion.objects.create(
            user=cls.b, conversation=cls.conv, suggestion_type='other',
            content='PRIVATE_SUGGESTION_04', user_query='PRIVATE_QUERY_04')

    def requests_for_id(self, bill_id, budget_id, conv_id, suggestion_id, goal_id):
        return [
            ('get', 'analytics:api_transactions', [], {'id': bill_id}),
            ('post', 'analytics:api_edit_transaction', [], {'id': bill_id, 'description': 'ATTACK'}),
            ('post', 'analytics:api_update_status', [], {'id': bill_id, 'status': 'ATTACK'}),
            ('post', 'bills:delete_bill', [bill_id], {}),
            *[('get', 'budget:' + name, [budget_id], {}) for name in
              ('budget_detail', 'budget_edit', 'budget_adjust', 'budget_copy')],
            *[('post', 'budget:' + name, [budget_id], {}) for name in
              ('budget_edit', 'budget_adjust', 'budget_copy', 'budget_delete')],
            *[('get', 'budget:' + name, [goal_id], {}) for name in
              ('savings_goal_detail', 'savings_goal_edit')],
            *[('post', 'budget:' + name, [goal_id], {}) for name in
              ('savings_goal_edit', 'savings_goal_delete')],
            ('get', 'smart_suggestions:get_suggestions', [], {'conversation_id': conv_id}),
            ('post', 'smart_suggestions:conversation_manage', [conv_id], {'action': 'edit', 'title': 'ATTACK'}),
            ('post', 'smart_suggestions:conversation_manage', [conv_id], {'action': 'delete'}),
            ('get', 'smart_suggestions:history_detail', [suggestion_id], {}),
            ('post', 'smart_suggestions:mark_as_read', [suggestion_id], {}),
            ('post', 'smart_suggestions:submit_feedback', [], {'suggestion_id': suggestion_id, 'feedback_type': 'useful'}),
        ]

    def request_case(self, method, name, args, data):
        url = reverse(name, args=args)
        if method == 'get':
            return self.client.get(url, data)
        return self.client.post(url, json.dumps(data), content_type='application/json')

    def test_ac_01_1_anonymous_business_pages_redirect_without_data(self):
        names = ['analytics:dashboard', 'analytics:overview', 'analytics:imported_bills',
                 'bills:manual_entry', 'budget:budget_list', 'budget:budget_tracking',
                 'smart_suggestions:suggestion_list', 'smart_suggestions:history_list']
        cases = [('get', name, [], {}) for name in names]
        cases += self.requests_for_id(self.bill.pk, self.budget.pk, self.conv.pk,
                                      self.suggestion.pk, self.goal.pk)
        for case in cases:
            with self.subTest(case=case[:3]):
                response = self.request_case(*case)
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse('login'), response.url)
                self.assertIn('next=', response.url)
                self.assertEqual(response.content, b'')

    @override_settings(DEBUG=False)
    def test_ac_01_2_cross_user_and_absent_ids_deny_without_read_or_write_leak(self):
        self.client.force_login(self.a)
        for ids in [(self.bill.pk, self.budget.pk, self.conv.pk, self.suggestion.pk, self.goal.pk),
                    (999991, 999992, 999993, 999994, 999995)]:
            for case in self.requests_for_id(*ids):
                with self.subTest(case=case[:3]):
                    response = self.request_case(*case)
                    self.assertIn(response.status_code, (403, 404))
                    for private in ('PRIVATE_', self.b.username, '19.73', '170.00', '300.00'):
                        self.assertNotIn(private, response.content.decode())
        self.bill.refresh_from_db()
        self.budget.refresh_from_db()
        self.goal.refresh_from_db()
        self.conv.refresh_from_db()
        self.suggestion.refresh_from_db()
        self.assertEqual(self.bill.description, 'PRIVATE_BILL_04')
        self.assertEqual(self.bill.status, '交易成功')
        self.assertEqual(self.budget.name, 'PRIVATE_BUDGET_04')
        self.assertEqual(self.goal.name, 'PRIVATE_GOAL_04')
        self.assertEqual(self.conv.title, 'PRIVATE_CONV_04')
        self.assertFalse(self.suggestion.is_read)
        self.assertEqual(SuggestionFeedback.objects.count(), 0)

    def test_ac_01_2_deleted_bill_id_is_denied_and_retained(self):
        self.client.force_login(self.a)
        cases = self.requests_for_id(self.deleted.pk, 0, 0, 0, 0)[:4]
        for case in cases:
            with self.subTest(case=case[:3]):
                response = self.request_case(*case)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn('PRIVATE_DELETED_04', response.content.decode())
        self.deleted.refresh_from_db()
        self.assertTrue(self.deleted.is_deleted)

    def test_owner_can_still_read_history_and_delete_own_visible_bill(self):
        self.client.force_login(self.b)
        response = self.client.get(reverse('smart_suggestions:history_detail', args=[self.suggestion.pk]))
        self.assertContains(response, 'PRIVATE_SUGGESTION_04')
        self.suggestion.refresh_from_db()
        self.assertTrue(self.suggestion.is_read)
        response = self.client.post(reverse('bills:delete_bill', args=[self.bill.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.assertTrue(BillRecord.objects.get(user=self.b, pk=self.bill.pk).is_deleted)
        from bills.selectors import visible_bills
        self.assertFalse(visible_bills(self.b).filter(pk=self.bill.pk).exists())

    def test_ac_01_3_registration_and_first_entry_offer_all_default_codes(self):
        response = self.client.post(reverse('register'), {
            'username': 't04_new_account', 'email': 't04@example.test',
            'password1': 'new-password', 'password2': 'new-password',
            'security_question': '测试问题', 'security_answer': 'TEST_ANSWER',
        })
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(username='t04_new_account')
        self.assertTrue(user.check_password('new-password'))
        self.assertNotEqual(user.password, 'new-password')
        for model, count in ((ExpenseCategory, 12), (IncomeCategory, 7), (NeutralCategory, 6)):
            self.assertEqual(model.objects.filter(user=user).count(), count)
        response = self.client.get(reverse('bills:manual_entry'))
        self.assertEqual(response.status_code, 200)
        categories = json.loads(re.search(
            r'<script id="categories-data" type="application/json">(.*?)</script>',
            response.content.decode(), re.S).group(1))
        for key, model in [('expense_categories', ExpenseCategory), ('income_categories', IncomeCategory),
                           ('neutral_categories', NeutralCategory)]:
            kind = key.removesuffix('_categories')
            self.assertEqual(set(response.context[key].values_list('code', flat=True)),
                             SPEC_CODES[kind])
            self.assertEqual({item['code'] for item in categories[kind]},
                             SPEC_CODES[kind])

    def test_ac_01_3_partial_old_account_entry_is_idempotently_completed(self):
        NeutralCategory.objects.create(user=self.a, code='internal_transfer', name='内部转账')
        self.client.force_login(self.a)
        for _ in range(2):
            self.assertEqual(self.client.get(reverse('bills:manual_entry')).status_code, 200)
        self.assertEqual(ExpenseCategory.objects.filter(user=self.a).count(), 12)
        self.assertEqual(IncomeCategory.objects.filter(user=self.a).count(), 7)
        self.assertEqual(NeutralCategory.objects.filter(user=self.a).count(), 6)

    def test_ac_01_4_recovery_wrong_answer_denied_then_new_password_only(self):
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            with redirect_stdout(output), redirect_stderr(output), patch(
                    'ai_assistant.services.llm_client.OpenAI') as sdk:
                self.client.post(reverse('forget_password'), {'username': self.b.username})
                denied = self.client.post(reverse('forget_password_step2'),
                                          {'new_password1': 'attacker-password', 'new_password2': 'attacker-password'})
                self.assertEqual(denied.status_code, 302)
                self.b.refresh_from_db()
                self.assertTrue(self.b.check_password('old-password'))
                self.client.post(reverse('forget_password'), {'username': self.b.username})
                wrong = self.client.post(reverse('forget_password_step2'), {'security_answer': 'WRONG_PRIVATE_04'})
                self.assertContains(wrong, '安全答案错误')
                self.assertFalse(self.client.session.get('verified', False))
                correct = self.client.post(reverse('forget_password_step2'), {'security_answer': ' private_answer_04 '})
                self.assertContains(correct, '安全验证通过')
                self.assertTrue(self.client.session['verified'])
                reset = self.client.post(reverse('forget_password_step2'),
                                         {'new_password1': 'fresh-password', 'new_password2': 'fresh-password'})
                self.assertRedirects(reset, reverse('login'))
                self.assertNotIn('verified', self.client.session)
                self.assertNotIn('reset_username', self.client.session)
                self.assertFalse(self.client.login(username=self.b.username, password='old-password'))
                login = self.client.post(reverse('login'), {'username': self.b.username, 'password': 'fresh-password'})
                self.assertEqual(login.status_code, 302)
                self.assertEqual(int(self.client.session['_auth_user_id']), self.b.pk)
                sdk.assert_not_called()
        finally:
            root.removeHandler(handler)
        for secret in ('PRIVATE_ANSWER_04', 'private_answer_04', 'WRONG_PRIVATE_04', 'fresh-password'):
            self.assertNotIn(secret, output.getvalue())

    @override_settings(DEBUG=False)
    def test_ac_01_4_production_exception_report_filters_answer_and_password_fields(self):
        for view, name, data in [
            (register_view, 'register', {'security_answer': 'REPORT_SECRET', 'password1': 'REPORT_PASSWORD'}),
            (forget_password_step2, 'forget_password_step2', {'security_answer': 'REPORT_SECRET', 'new_password1': 'REPORT_PASSWORD'}),
            (profile_view, 'profile', {'security_answer': 'REPORT_SECRET', 'new_password1': 'REPORT_PASSWORD', 'action': 'change_password'}),
        ]:
            request = RequestFactory().post(reverse(name), data)
            request.session = {}
            request.user = self.b
            # Stop before handling the request; the outer privacy decorator has run.
            with patch(view.__module__ + '.messages.error', side_effect=RuntimeError('synthetic failure')):
                with self.assertRaises(RuntimeError):
                    view(request)
            filtered = SafeExceptionReporterFilter().get_post_parameters(request)
            self.assertNotIn('REPORT_SECRET', str(filtered))
            self.assertNotIn('REPORT_PASSWORD', str(filtered))

    @override_settings(DEBUG=False)
    def test_ac_01_4_exception_traceback_redacts_sensitive_local_variables(self):
        for view, name, data, session, target in [
            (register_view, 'register', {
                'username': 't04_crash_account', 'email': 'crash@example.test',
                'password1': 'LOCAL_PRIVATE_PASSWORD', 'password2': 'LOCAL_PRIVATE_PASSWORD',
                'security_question': '测试问题', 'security_answer': 'LOCAL_PRIVATE_ANSWER'},
             {}, 'bills.services.default_categories.initialize_default_categories'),
            (forget_password_step2, 'forget_password_step2', {'security_answer': 'LOCAL_PRIVATE_ANSWER'},
             {'reset_username': self.b.username}, 'core.views.User.objects.get'),
        ]:
            request = RequestFactory().post(reverse(name), data)
            request.session = session
            request.user = AnonymousUser()
            with patch(target, side_effect=RuntimeError('synthetic failure')):
                try:
                    view(request)
                except RuntimeError:
                    report = ExceptionReporter(request, *sys.exc_info()).get_traceback_text()
                else:
                    self.fail('Expected synthetic failure')
            self.assertNotIn('LOCAL_PRIVATE_ANSWER', report)
            self.assertNotIn('LOCAL_PRIVATE_PASSWORD', report)


class T04RepairTests(TestCase):
    def setUp(self):
        self.users = [User.objects.create_user('repair_a'), User.objects.create_user('repair_b')]

    def bill(self, user, category, deleted=False, kind='neutral'):
        return BillRecord.objects.create(user=user, record_type='manual', source_platform='manual',
            trade_time=datetime(2026, 12, 1), bill_type=kind, amount=Decimal('12.34'),
            category=category, is_deleted=deleted, counterparty=category + str(deleted))

    def test_ac_01_3_d4_all_users_six_complete_neutral_codes_and_idempotence(self):
        long_codes = ['credit_card_repayment', 'investment_allocation', 'reimbursement_advance']
        snapshots = {}
        for user in self.users:
            NeutralCategory.objects.create(user=user, name='内部转账', code='internal_transfer')
            for code in long_codes:
                NeutralCategory.objects.create(user=user, name='旧名称', code=code[:20])
                for deleted in (False, True):
                    bill = self.bill(user, code[:20], deleted)
                    snapshots[bill.pk] = (bill.amount, bill.data_hash, bill.is_deleted)
            self.bill(user, 'food', kind='expense')  # category row missing, code recoverable
        result = repair_all_users()
        self.assertEqual(result['changes']['category_codes'], 6)
        self.assertEqual(result['changes']['bill_codes'], 12)
        for user in self.users:
            codes = set(NeutralCategory.objects.filter(user=user).values_list('code', flat=True))
            self.assertEqual(len(codes), 6)
            self.assertEqual(codes, SPEC_CODES['neutral'])
            for code in long_codes:
                self.assertEqual(len(code), 21)
                self.assertIn(code, codes)
                self.assertNotIn(code[:20], codes)
                self.assertEqual(BillRecord.objects.filter(user=user, category=code).count(), 2)
        for pk, original in snapshots.items():
            bill = BillRecord.objects.get(pk=pk)
            self.assertEqual((bill.amount, bill.data_hash, bill.is_deleted), original)
        again = repair_all_users()
        self.assertEqual(again['changes'], {'category_codes': 0, 'categories_added': 0, 'bill_codes': 0})
        self.assertEqual(result['after'], again['before'])
        self.assertEqual(again['before'], again['after'])

    def test_d4_missing_defaults_added_for_every_user_and_custom_category_preserved(self):
        custom = ExpenseCategory.objects.create(user=self.users[0], code='custom', name='自定义')
        repair_all_users()
        custom.refresh_from_db()
        self.assertEqual(custom.name, '自定义')
        for user in self.users:
            self.assertEqual(NeutralCategory.objects.filter(user=user).count(), 6)
            self.assertEqual(IncomeCategory.objects.filter(user=user).count(), 7)
        self.assertEqual(ExpenseCategory.objects.filter(user=self.users[0]).count(), 13)
        self.assertEqual(ExpenseCategory.objects.filter(user=self.users[1]).count(), 12)

    def test_d4_empty_bill_code_blocks_and_rolls_back_all_users(self):
        self.bill(self.users[1], '')
        before = inventory_all_users()
        with self.assertRaisesMessage(ValueError, '无法确定'):
            repair_all_users()
        self.assertEqual(inventory_all_users(), before)

    def test_d4_empty_category_and_unknown_bill_code_block_without_guessing(self):
        empty = NeutralCategory.objects.create(user=self.users[1], code='', name='未知')
        before = inventory_all_users()
        with self.assertRaisesMessage(ValueError, '空 code'):
            repair_all_users()
        self.assertEqual(inventory_all_users(), before)
        empty.delete()
        self.bill(self.users[1], 'unresolved_legacy_code')
        before = inventory_all_users()
        with self.assertRaisesMessage(ValueError, '无法确定'):
            repair_all_users()
        self.assertEqual(inventory_all_users(), before)

    def test_d4_category_unique_conflict_blocks_without_deleting_or_merging(self):
        for code in ('credit_card_repayment', 'credit_card_repaymen'):
            NeutralCategory.objects.create(user=self.users[1], code=code, name='保留')
        before = inventory_all_users()
        with self.assertRaisesMessage(ValueError, '冲突'):
            repair_all_users()
        self.assertEqual(inventory_all_users(), before)

    def test_d4_command_default_is_read_only_apply_repairs_and_reports(self):
        out = io.StringIO()
        call_command('repair_default_categories', stdout=out)
        self.assertEqual(len(json.loads(out.getvalue())['inventory']), 2)
        self.assertEqual(NeutralCategory.objects.count(), 0)
        out = io.StringIO()
        call_command('repair_default_categories', apply=True, stdout=out)
        report = json.loads(out.getvalue())
        self.assertEqual(report['changes']['categories_added'], 50)
        self.assertTrue(all(row['categories']['neutral']['count'] == 6 for row in report['after']))
        self.bill(self.users[1], '')
        with self.assertRaisesMessage(CommandError, '已回滚'):
            call_command('repair_default_categories', apply=True, stdout=io.StringIO())
