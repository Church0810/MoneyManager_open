import io
import json
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from ai_assistant.models import FeedbackSample, QaEvalSample
from ai_assistant.services.evaluation import evaluate, reply
from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories
from smart_suggestions.models import FAILURE_REASON_CHOICES, Suggestion, SuggestionFeedback


class T20FeedbackTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('t20_account')
        self.client.force_login(self.user)
        initialize_default_categories(self.user)

    def post(self, route, **body):
        return self.client.post(reverse(route), body, content_type='application/json')

    @override_settings(LLM_API_KEY='unit-test-credential')
    def corrected_sample(self):
        with patch('ai_assistant.services.llm_client.OpenAI') as sdk, patch(
                'ai_assistant.services.extractor.local_today', return_value=date(2026, 12, 16)), patch(
                'ai_assistant.services.confirmation.local_today', return_value=date(2026, 12, 16)):
            sdk.return_value.chat.completions.create.return_value = reply({
                'relevant': True, 'split_error': False, 'records': [dict(amount='38', category_name='food',
                    relative_time='昨天', note='午餐', bill_type='expense', confidence=.91)],
            })
            extracted = self.post('ai_assistant:extract', text='昨天午餐38').json()
            response = self.post('ai_assistant:confirm', card_id=extracted['card_id'], client_token='t20-test',
                                 modifications={'amount': '39.50', 'category_code': 'shopping', 'note': '已修正'})
            self.assertEqual(response.status_code, 200)
        return FeedbackSample.objects.get(user=self.user, bill_id=response.json()['bill_id'])

    def test_ac_11_1_persists_complete_original_and_final_linked_to_bill(self):
        sample = self.corrected_sample()
        self.assertEqual(sample.input_text, '昨天午餐38')
        self.assertEqual(sample.extracted_result, {
            'amount': '38.00', 'trade_time': '2026-12-15T00:00:00', 'note': '午餐',
            'confidence': .91, 'bill_type': 'expense', 'category_code': 'food', 'category_name': '餐饮美食',
        })
        self.assertEqual(sample.final_result, {**sample.extracted_result,
            'amount': '39.50', 'category_code': 'shopping', 'category_name': '购物消费', 'note': '已修正',
        })
        self.assertEqual((sample.sample_type, sample.failure_reason), ('抽取', '抽取错误'))
        self.assertIsNotNone(sample.created_at)
        bill = BillRecord.objects.get(pk=sample.bill_id, user=self.user, is_deleted=False)
        self.assertEqual((bill.amount, bill.category), (Decimal('39.50'), 'shopping'))

    @override_settings(LLM_API_KEY='unit-test-credential')
    def test_ac_11_2_renders_feedback_controls_and_saves_each_attribution(self):
        with patch('ai_assistant.services.llm_client.OpenAI') as sdk:
            sdk.return_value.chat.completions.create.return_value = reply({
                'intent': 'income_expense_summary', 'params': {'period': '本月'},
            })
            answer = self.post('ai_assistant:ask', question='本月收支 <b> 口径').json()
        html = answer['answer_html']
        self.assertIn('没用', html)
        self.assertIn('name="comment" required', html)
        self.assertIn('&lt;b&gt;', html)
        for reason, label in FAILURE_REASON_CHOICES:
            with self.subTest(reason=reason):
                self.assertIn(label, html)
                response = self.post('smart_suggestions:submit_feedback', suggestion_id=answer['suggestion_id'],
                                     feedback_type='not_useful', comment='口径说明需复核', failure_reason=reason)
                self.assertEqual(response.status_code, 200)
                row = SuggestionFeedback.objects.get(user=self.user, pk=response.json()['feedback_id'])
                self.assertEqual((row.suggestion_id, row.feedback_type, row.comment, row.failure_reason),
                                 (answer['suggestion_id'], 'not_useful', '口径说明需复核', reason))

    def test_invalid_attribution_blank_comment_and_foreign_answer_are_rejected(self):
        other = User.objects.create_user('t20_other')
        own = Suggestion.objects.create(user=self.user, source='ai_assistant', content='回答')
        foreign = Suggestion.objects.create(user=other, source='ai_assistant', content='他人的回答')
        for suggestion_id, reason, comment, status in (
            (own.pk, '不在枚举中', '说明', 400), (own.pk, '口径错误', '  ', 400),
            (foreign.pk, '口径错误', '说明', 404),
        ):
            with self.subTest(reason=reason, suggestion_id=suggestion_id):
                self.assertEqual(self.post('smart_suggestions:submit_feedback', suggestion_id=suggestion_id,
                    feedback_type='not_useful', comment=comment, failure_reason=reason).status_code, status)
        self.assertFalse(SuggestionFeedback.objects.exists())

    def test_feedback_post_requires_csrf(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.user)
        response = browser.post(reverse('smart_suggestions:submit_feedback'), {}, content_type='application/json')
        self.assertEqual(response.status_code, 403)

    def test_convert_twice_retains_the_source_and_final_fields(self):
        sample = self.corrected_sample()
        url = reverse('ai_assistant:feedback_convert', args=[sample.pk])
        page = reverse('ai_assistant:feedback_samples')
        self.assertContains(self.client.get(page), '加入评测')
        for _ in range(2):
            self.assertRedirects(self.client.post(url), page)
        self.assertContains(self.client.get(page), '已加入评测')
        converted = QaEvalSample.objects.get(source_feedback=sample)
        self.assertGreater(converted.pk, 1060)
        self.assertEqual(converted.question, sample.input_text)
        self.assertEqual(converted.expected_fields['expected'], {
            'amount': '39.50', 'category_code': 'shopping', 'bill_type': 'expense',
            'trade_time': '2026-12-15T00:00:00', 'note': '已修正',
        })
        self.assertEqual(QaEvalSample.objects.count(), 1)

    def test_foreign_and_deleted_bills_are_ineligible_for_conversion(self):
        sample = self.corrected_sample()
        url = reverse('ai_assistant:feedback_convert', args=[sample.pk])
        other = User.objects.create_user('t20_other')
        self.client.force_login(other)
        self.assertNotContains(self.client.get(reverse('ai_assistant:feedback_samples')), sample.input_text)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.client.force_login(self.user)
        BillRecord.objects.filter(user=self.user, pk=sample.bill_id, is_deleted=False).update(is_deleted=True)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertFalse(QaEvalSample.objects.exists())

    def test_converted_sample_runs_locally_without_leaking_or_client_calls(self):
        sample = self.corrected_sample()
        self.client.post(reverse('ai_assistant:feedback_convert', args=[sample.pk]))
        converted = QaEvalSample.objects.get(source_feedback=sample)
        with patch('ai_assistant.services.llm_client.OpenAI') as sdk:
            replay = evaluate(converted)
            sdk.assert_not_called()
        self.assertTrue(replay['passed'], replay)
        converted.expected_fields['expected']['amount'] = '500.00'
        self.assertFalse(evaluate(converted)['passed'])
        with tempfile.TemporaryDirectory(dir=settings.BASE_DIR / '.venv') as folder:
            call_command('run_eval', report=folder, name='before', stdout=io.StringIO())
            call_command('run_eval', report=folder, name='after', feedback_user_id=self.user.pk,
                         previous=str(Path(folder) / 'before.json'), stdout=io.StringIO())
            raw = (Path(folder) / 'after.json').read_text(encoding='utf-8')
            report = json.loads(raw)
            self.assertEqual((report['total'], report['passed'], report['previous_rate']), (61, 61, 100))
            self.assertTrue(report['samples'][-1]['passed'])
            self.assertNotIn(sample.input_text, raw)
            self.assertNotIn(sample.final_result['note'], raw)
            with self.assertRaisesMessage(CommandError, '个人反馈仅允许本地模拟评测'):
                call_command('run_eval', mode='real', feedback_user_id=self.user.pk, stdout=io.StringIO())

    @override_settings(LLM_API_KEY='unit-test-credential', LLM_MODEL='qwen-plus',
                       LLM_BASE_URL='https://dashscope.aliyuncs.com/compatible-mode/v1')
    def test_real_cost_limit_halts_before_sdk_and_saves_partial_report(self):
        with tempfile.TemporaryDirectory(dir=settings.BASE_DIR / '.venv') as folder, patch.dict(
                'os.environ', {'LLM_API_KEY': 'unit-test-credential'}), patch(
                'ai_assistant.services.batch_cost.BatchCost.LIMIT', Decimal('0')), patch(
                'ai_assistant.services.llm_client.OpenAI') as sdk:
            with self.assertRaisesMessage(CommandError, '费用预算不足'):
                call_command('run_eval', mode='real', key_rotation_confirmed=True,
                             name='cap', report=folder, stdout=io.StringIO())
            sdk.return_value.chat.completions.create.assert_not_called()
            report = json.loads((Path(folder) / 'cap.json').read_text(encoding='utf-8'))
            self.assertTrue(report['halted'])
            self.assertEqual((report['total'], report['planned_total'], report['cost']['sdk_calls']), (1, 59, 0))
