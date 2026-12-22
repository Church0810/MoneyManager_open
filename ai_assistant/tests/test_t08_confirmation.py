import json
import copy
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import transaction, close_old_connections
from django.test import TestCase, Client, TransactionTestCase
from django.urls import reverse

from ai_assistant.models import FeedbackSample
from ai_assistant.services.confirmation import confirm
from ai_assistant.services.extractor import extract
from bills.models import BillRecord
from bills.selectors import expense_qs
from bills.services.default_categories import initialize_default_categories


class T08ConfirmationTests(TestCase):
    def setUp(self):
        self.a = User.objects.create_user('confirm_a')
        self.b = User.objects.create_user('confirm_b')
        initialize_default_categories(self.a)
        initialize_default_categories(self.b)
        self.client.force_login(self.a)
        self.date_patch = patch('ai_assistant.services.extractor.local_today', return_value=date(2026, 12, 16))
        self.date_patch.start(); self.addCleanup(self.date_patch.stop)
        self.confirm_date = patch('ai_assistant.services.confirmation.local_today', return_value=date(2026, 12, 16))
        self.confirm_date.start(); self.addCleanup(self.confirm_date.stop)
        self.card_id = self.make_card()

    def make_card(self, text='吃饭38', rows=None):
        session = self.client.session
        data = {'relevant': True, 'split_error': False, 'records': rows or [dict(
            amount='38', category_name='餐饮美食', relative_time='今天', note='和同事吃饭',
            bill_type='expense', confidence=.9)]}
        with patch('ai_assistant.services.extractor.llm_client.chat_json', return_value=data):
            result = extract(self.a, text, session)
        session.save()
        return result['card_id']

    def post(self, endpoint='confirm', **data):
        return self.client.post(reverse('ai_assistant:' + endpoint), json.dumps(data), content_type='application/json')

    def test_ac_03_2_confirm_writes_exact_fields_visible_and_sc07_confirmed(self):
        self.assertEqual(BillRecord.objects.count(), 0)
        response = self.post(card_id=self.card_id, client_token='confirm-token', modifications={})
        self.assertEqual(response.status_code, 200)
        bill = BillRecord.objects.get(user=self.a, pk=response.json()['bill_id'], is_deleted=False)
        self.assertEqual((bill.amount, bill.category, bill.record_type, bill.bill_type),
                         (Decimal('38.00'), 'food', 'ai', 'expense'))
        self.assertTrue(bill.ai_category_confirmed)
        self.assertEqual(bill.ai_confidence, Decimal('.90'))
        self.assertEqual(bill.description, '和同事吃饭')
        self.assertEqual(bill.trade_time.isoformat(), '2026-12-16T00:00:00')
        listing = self.client.get(reverse('analytics:api_transactions'), {'id': bill.pk})
        self.assertEqual(listing.json()['transactions'][0]['amount'], 38)
        self.assertEqual(FeedbackSample.objects.count(), 0)
        receipts = self.client.session['ai_confirmations']
        self.assertEqual(receipts['confirm-token']['bill_id'], bill.pk)
        self.assertFalse(BillRecord.objects.filter(record_type='ai', ai_category_confirmed=False).exists())

    def test_ac_03_3_modified_category_feedback_contains_both_results(self):
        response = self.post(card_id=self.card_id, client_token='modified', modifications={'category_code': 'shopping'})
        bill = BillRecord.objects.get(pk=response.json()['bill_id'], user=self.a, is_deleted=False)
        self.assertEqual(bill.category, 'shopping')
        sample = FeedbackSample.objects.get(user=self.a, bill=bill)
        self.assertEqual(sample.extracted_result['category_code'], 'food')
        self.assertEqual(sample.final_result['category_code'], 'shopping')
        self.assertEqual(sample.input_text, '吃饭38')
        self.assertEqual(sample.sample_type, '抽取')
        self.assertIsNotNone(sample.created_at)

    def test_ec10_duplicate_token_and_card_never_duplicate_bill_or_feedback_or_hook(self):
        with patch('ai_assistant.services.confirmation.transaction.on_commit') as hook:
            first = self.post(card_id=self.card_id, client_token='stable', modifications={'note': '修改备注'})
            for _ in range(3):
                again = self.post(card_id=self.card_id, client_token='stable', modifications={'amount': '999'})
                self.assertEqual(first.json(), again.json())
            self.assertEqual(BillRecord.objects.count(), 1)
            self.assertEqual(FeedbackSample.objects.count(), 1)
            self.assertEqual(hook.call_count, 1)
            other_token = self.post(card_id=self.card_id, client_token='new-token', modifications={})
            self.assertEqual(first.json(), other_token.json())
        second_card = self.make_card()
        self.assertEqual(self.post(card_id=second_card, client_token='stable').status_code, 422)

    def test_ec10_database_unique_token_survives_lost_session_receipt(self):
        first = self.post(card_id=self.card_id, client_token='durable')
        session = self.client.session
        session.pop('ai_confirmations')
        cards = dict(session['ai_cards']); cards[self.card_id].pop('bill_id')
        session['ai_cards'] = cards; session.save()
        self.assertEqual(self.post(card_id=self.card_id, client_token='durable').json(), first.json())
        self.assertEqual(BillRecord.objects.count(), 1)

    def test_ac_03_9_cancel_no_bill_and_following_input_continues(self):
        response = self.post('cancel', card_id=self.card_id)
        self.assertEqual(response.json(), {'ok': True})
        self.assertEqual(self.post(card_id=self.card_id, client_token='cancelled').status_code, 404)
        self.assertEqual(BillRecord.objects.count(), 0)
        next_card = self.make_card()
        self.assertEqual(self.post(card_id=next_card, client_token='next').status_code, 200)
        self.assertEqual(self.post('cancel', card_id=next_card).status_code, 422)

    def test_ac_03_5_confirm_neutral_does_not_change_expense_total(self):
        self.post(card_id=self.card_id, client_token='expense')
        before = sum(expense_qs(self.a).values_list('amount', flat=True))
        neutral = self.make_card('还了信用卡1500', [dict(amount='1500', category_name='餐饮美食',
            relative_time='今天', note='还信用卡', bill_type='expense', confidence=.8)])
        self.post(card_id=neutral, client_token='neutral')
        self.assertEqual(sum(expense_qs(self.a).values_list('amount', flat=True)), before)
        self.assertEqual(BillRecord.objects.get(user=self.a, bill_type='neutral').category, 'credit_card_repayment')

    def test_invalid_modifications_card_scope_and_deleted_retry_zero_new_writes(self):
        for modifications in ({'amount': '-1'}, {'amount': '1.123'}, {'category_code': 'salary'},
                              {'trade_time': '2099-01-01'}, {'user_id': self.b.pk}):
            self.assertEqual(self.post(card_id=self.card_id, client_token='bad', modifications=modifications).status_code, 422)
        self.assertEqual(BillRecord.objects.count(), 0)
        other = Client(); other.force_login(self.b)
        self.assertEqual(other.post(reverse('ai_assistant:confirm'), json.dumps({
            'card_id': self.card_id, 'client_token': 'foreign'}), content_type='application/json').status_code, 404)
        self.post(card_id=self.card_id, client_token='delete')
        BillRecord.objects.filter(user=self.a).update(is_deleted=True)
        self.assertEqual(self.post(card_id=self.card_id, client_token='delete').status_code, 422)
        self.assertEqual(BillRecord.objects.count(), 1)

    def test_feedback_failure_rolls_back_bill_and_receipt_and_hook(self):
        session = self.client.session
        with patch('ai_assistant.services.confirmation.FeedbackSample.objects.create', side_effect=RuntimeError('test')):
            with self.assertRaises(RuntimeError):
                confirm(self.a, session, self.card_id, 'rollback', {'note': '修改备注'})
        self.assertEqual(BillRecord.objects.count(), 0)
        self.assertNotIn('ai_confirmations', session)

    def test_budget_recompute_hook_is_after_commit_and_contains_only_ids(self):
        with patch('ai_assistant.services.confirmation.transaction.on_commit') as after:
            self.post(card_id=self.card_id, client_token='hook')
            callback = after.call_args.args[0]
        with patch('ai_assistant.services.confirmation.budget_recalculation_requested.send') as signal:
            callback()
            self.assertEqual(signal.call_args.kwargs['user_id'], self.a.pk)
            self.assertEqual(signal.call_args.kwargs['bill_id'], BillRecord.objects.get(user=self.a).pk)

    def test_page_and_csrf_auth_and_forged_card_denied(self):
        page = self.client.get(reverse('ai_assistant:page'))
        self.assertContains(page, '账单描述')
        self.assertContains(page, 'confirmation.js')
        self.assertEqual(self.post(card_id='forged', client_token='x').status_code, 404)
        csrf = Client(enforce_csrf_checks=True); csrf.force_login(self.a)
        for endpoint in ('confirm', 'cancel'):
            self.assertEqual(csrf.post(reverse('ai_assistant:' + endpoint), '{}', content_type='application/json').status_code, 403)
        self.client.logout()
        self.assertEqual(self.post(card_id=self.card_id, client_token='x').status_code, 302)


class T08ConcurrentConfirmationTests(TransactionTestCase):
    def test_ec10_two_concurrent_confirmations_create_exactly_one_bill(self):
        user = User.objects.create_user('concurrent_confirm')
        initialize_default_categories(user)
        fields = dict(amount='38.00', category_code='food', category_name='餐饮美食',
                      trade_time='2026-01-01T00:00:00', note='测试', bill_type='expense', confidence=.9)
        session = {'ai_cards': {'concurrent-card': {'user_id': user.pk, 'input_text': '吃饭38',
                                                   'card': {'fields': fields}}}}
        barrier = threading.Barrier(2)
        def worker():
            close_old_connections()
            try:
                actor = User.objects.get(pk=user.pk)
                barrier.wait(timeout=10)
                return confirm(actor, copy.deepcopy(session), 'concurrent-card', 'same-token', {})
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: worker(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(BillRecord.objects.filter(user=user).count(), 1)
