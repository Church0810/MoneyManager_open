import json
import time
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from io import StringIO

from ai_assistant.models import FeedbackSample
from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories


@override_settings(LLM_API_KEY='unit-test-credential')
class T07ExtractorTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('extract_a')
        initialize_default_categories(self.user)
        call_command('init_knowledge', stdout=StringIO())
        self.client.force_login(self.user)
        self.sdk_patch = patch('ai_assistant.services.llm_client.OpenAI')
        self.sdk = self.sdk_patch.start()
        self.addCleanup(self.sdk_patch.stop)
        self.date_patch = patch('ai_assistant.services.extractor.local_today', return_value=date(2026, 12, 16))
        self.date_patch.start()
        self.addCleanup(self.date_patch.stop)

    def row(self, **extra):
        row = dict(amount='38', category_name='餐饮美食', relative_time='今天',
                   note='和同事吃饭', bill_type='expense', confidence=.9)
        row.update(extra)
        return row

    def response(self, rows=None, **extra):
        body = dict(relevant=True, split_error=False, records=rows or [self.row()])
        body.update(extra)
        self.sdk.return_value.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(body, ensure_ascii=False)))])

    def post(self, text, **extra):
        return self.post_action('extract', {'text': text, **extra})

    def post_action(self, action, body):
        return self.client.post(reverse(f'ai_assistant:{action}'), json.dumps(body), content_type='application/json')

    def assert_pending_cleared(self):
        self.assertNotIn('ai_pending_text', self.client.session)
        self.assertNotIn('ai_pending_row', self.client.session)

    def test_ac_03_1_standard_fields_card_reason_and_zero_bills(self):
        self.response()
        started = time.monotonic()
        response = self.post('中午和同事吃饭花了 38，记餐饮')
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(response.status_code, 200)
        card = response.json()
        self.assertEqual(card['fields']['amount'], '38.00')
        self.assertEqual(card['fields']['category_code'], 'food')
        self.assertEqual(card['fields']['bill_type'], 'expense')
        self.assertEqual(card['fields']['trade_time'], '2026-12-16T00:00:00')
        self.assertEqual(card['fields']['note'], '和同事吃饭')
        self.assertTrue(card['reason'])
        self.assertIn(card['card_id'], self.client.session['ai_cards'])
        self.assertEqual(BillRecord.objects.count(), 0)

    def test_ac_03_4_missing_amount_followup_preserves_yesterday(self):
        self.response([self.row(amount=None, category_name='交通出行', relative_time='昨天')])
        response = self.post('昨天打车去高铁站')
        self.assertIn('金额', response.json()['followup'])
        self.assertNotIn('card_id', response.json())
        self.assertEqual(BillRecord.objects.count(), 0)
        self.response([self.row(amount='26', category_name='交通出行', relative_time='昨天')])
        response = self.post('26 块', followup=True)
        self.assertEqual(response.json()['fields']['amount'], '26.00')
        self.assertEqual(response.json()['fields']['trade_time'], '2026-12-15T00:00:00')
        messages = self.sdk.return_value.chat.completions.create.call_args.kwargs['messages']
        self.assertIn('昨天打车去高铁站', str(messages))

        self.response([self.row(category_name=None, relative_time='昨天')])
        self.assertIn('类目', self.post('昨天午饭38').json()['followup'])
        sdk_calls = self.sdk.return_value.chat.completions.create.call_count
        card = self.post('餐饮美食', followup=True).json()
        self.assertEqual(card['fields']['category_code'], 'food')
        self.assertEqual(card['fields']['amount'], '38.00')
        self.assertEqual(card['fields']['trade_time'], '2026-12-15T00:00:00')
        self.assertEqual(self.sdk.return_value.chat.completions.create.call_count, sdk_calls)
        self.assertNotIn('ai_pending_row', self.client.session)
        self.assertEqual(BillRecord.objects.count(), 0)

    def test_t16h_new_extraction_discards_abandoned_clarification_and_uses_today(self):
        self.response([self.row(amount=None, relative_time='前天')])
        self.assertIn('amount', self.post('前天吃饭').json()['missing_fields'])
        self.assertIn('ai_pending_row', self.client.session)

        # Simulate the exact historical-date hallucination even without stale context.
        self.response([self.row(relative_time='前天', note='奶茶')])
        result = self.post('奶茶38').json()
        self.assertEqual(result['fields']['amount'], '38.00')
        self.assertEqual(result['fields']['trade_time'], '2026-12-16T00:00:00')
        prompt = self.sdk.return_value.chat.completions.create.call_args.kwargs['messages'][0]['content']
        self.assertEqual(prompt.rsplit('用户文本：', 1)[-1], '奶茶38')
        self.assert_pending_cleared()
        self.assertEqual(BillRecord.objects.count(), 0)

    def test_t16h_cancel_clarification_then_extract_fresh(self):
        self.response([self.row(category_name=None)])
        self.assertIn('category_code', self.post('未知事项38').json()['missing_fields'])
        self.assertEqual(self.post_action('cancel', {}).json(), {'ok': True})
        self.assert_pending_cleared()
        self.assertEqual(self.post('餐饮美食', followup=True).status_code, 422)

        self.response([self.row(amount='26', relative_time='昨天', category_name='交通出行', note='打车')])
        fields = self.post('昨天打车26').json()['fields']
        self.assertEqual((fields['amount'], fields['category_code'], fields['trade_time']),
                         ('26.00', 'transport', '2026-12-15T00:00:00'))
        self.assertEqual(BillRecord.objects.count(), 0)

    def test_t16h_explicit_multi_record_clarification_keeps_both_records(self):
        wage = self.row(amount='5000', bill_type='income', category_name='工资收入', note='工资')
        meal = self.row(amount=None, relative_time='前天', note='吃饭')
        self.response([wage, meal])
        initial = self.post('工资5000，前天吃饭').json()['cards']
        self.assertEqual([card['missing_fields'] for card in initial], [[], ['amount']])
        self.assertTrue(all('card_id' not in card for card in initial))
        self.assertNotIn('ai_pending_row', self.client.session)

        self.response([wage, {**meal, 'amount': '38'}])
        cards = self.post('吃饭38元', followup=True).json()['cards']
        self.assertEqual([(card['fields']['amount'], card['fields']['trade_time']) for card in cards],
                         [('5000.00', '2026-12-16T00:00:00'), ('38.00', '2026-12-14T00:00:00')])
        self.assertTrue(all('card_id' in card for card in cards))
        prompt = self.sdk.return_value.chat.completions.create.call_args.kwargs['messages'][0]['content']
        self.assertEqual(prompt.rsplit('用户文本：', 1)[-1], '工资5000，前天吃饭\n补充：吃饭38元')
        self.assert_pending_cleared()
        self.assertEqual(BillRecord.objects.count(), 0)

    def test_t16h_confirm_and_card_cancel_also_discard_pending_clarification(self):
        for action in ('confirm', 'cancel'):
            with self.subTest(action=action):
                self.response()
                card_id = self.post('吃饭38').json()['card_id']
                self.response([self.row(amount=None)])
                self.assertIn('amount', self.post('买了午饭').json()['missing_fields'])
                body = {'card_id': card_id}
                if action == 'confirm':
                    body['client_token'] = 't16h-confirm'
                self.assertEqual(self.post_action(action, body).status_code, 200)
                self.assert_pending_cleared()
        self.assertEqual(BillRecord.objects.filter(user=self.user, record_type='ai').count(), 1)

    def test_t16h_failed_new_extraction_still_discards_pending_clarification(self):
        self.response([self.row(amount=None)])
        self.assertIn('amount', self.post('买了午饭').json()['missing_fields'])
        self.sdk.return_value.chat.completions.create.side_effect = RuntimeError('transport')
        self.assertEqual(self.post('奶茶38').status_code, 503)
        self.assert_pending_cleared()

    def test_ac_03_5_neutral_priority_over_conflicting_model_and_alias_reason(self):
        self.response([self.row(amount='1500', category_name='餐饮美食')])
        response = self.post('还了信用卡 1500')
        self.assertEqual(response.json()['fields']['bill_type'], 'neutral')
        self.assertEqual(response.json()['fields']['category_code'], 'credit_card_repayment')
        self.assertIn('不计入本月支出', response.json()['reason'])
        self.response([self.row(amount='15', category_name='奶茶')])
        response = self.post('喝奶茶 15')
        self.assertEqual(response.json()['fields']['category_code'], 'food')
        self.assertIn('别名规则', response.json()['reason'])

    def test_ac_03_6_multiple_and_ec03_mixed_income_expense(self):
        self.response([self.row(), self.row(amount='26', category_name='交通出行', note='打车')])
        response = self.post('吃饭 38，打车 26')
        self.assertEqual([card['fields']['amount'] for card in response.json()['cards']], ['38.00', '26.00'])
        self.assertEqual(len({card['card_id'] for card in response.json()['cards']}), 2)
        self.response([self.row(amount='5000', category_name='工资', bill_type='income', note='工资'), self.row()])
        response = self.post('工资到账 5000，吃饭 38')
        self.assertEqual([card['fields']['bill_type'] for card in response.json()['cards']], ['income', 'expense'])
        self.response(split_error=True)
        self.assertIn('分笔输入', self.post('复杂多笔').json()['message'])
        self.assertEqual(BillRecord.objects.count(), 0)

    def test_ac_03_8_irrelevant_guard_does_not_call_sdk_or_create_cards(self):
        for text in ('你好', '今天天气如何'):
            self.assertEqual(self.post(text).json()['cards'], [])
        self.sdk.assert_not_called()
        self.assertNotIn('ai_cards', self.client.session)

    def test_ec01_relative_dates_are_backend_and_ambiguous_period_follows_up(self):
        for relative, expected in [('前天', '2026-12-14T00:00:00'), ('昨天', '2026-12-15T00:00:00')]:
            self.response([self.row(relative_time=relative)])
            self.assertEqual(self.post(relative + '吃饭38').json()['fields']['trade_time'], expected)
        for relative in ('明天', '上周', '这周', '2099-01-01'):
            self.response([self.row(relative_time=relative)])
            self.assertIn('trade_time', self.post(relative + '吃饭38').json()['missing_fields'])

    def test_ec02_spoken_amount_decimal_and_invalid_fields_followup(self):
        self.response([self.row(amount='38.50')])
        self.assertEqual(self.post('餐饮三十八块五').json()['fields']['amount'], '38.50')
        for amount in ('abc', '-1', '0', '1.234', 'NaN', '10000000000'):
            self.response([self.row(amount=amount)])
            self.assertIn('amount', self.post('餐饮' + amount).json()['missing_fields'])
        self.response([self.row(category_name='unknown_category')])
        self.assertIn('category_code', self.post('未知事项38').json()['missing_fields'])

    def test_ec09_invalid_json_schema_and_transport_return_503_zero_persistence(self):
        for content in ('bad json', '{}'):
            self.sdk.return_value.chat.completions.create.return_value = SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
            response = self.post('吃饭38')
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()['code'], 'LLM_UNAVAILABLE')
        self.sdk.return_value.chat.completions.create.side_effect = RuntimeError('private transport detail')
        response = self.post('吃饭38')
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('private transport detail', response.content.decode())
        self.assertEqual(BillRecord.objects.count(), 0)
        self.assertEqual(FeedbackSample.objects.count(), 0)
        self.assertNotIn('ai_cards', self.client.session)

    def test_nfr07_actual_sdk_prompt_contains_only_sanitized_task_no_profile(self):
        profile = self.user.profile
        profile.security_answer = 'HIGH_PRIVATE_SECURITY'
        profile.nickname = 'PROFILE_PRIVATE_NICKNAME'
        profile.save()
        self.response()
        self.post('吃饭38，卡号6222 1234 5678 9999，密保答案HIGH_PRIVATE_SECURITY')
        messages = str(self.sdk.return_value.chat.completions.create.call_args.kwargs['messages'])
        for secret in ('HIGH_PRIVATE_SECURITY', '6222 1234 5678 9999', '6222123456789999', 'PROFILE_PRIVATE_NICKNAME'):
            self.assertNotIn(secret, messages)
        self.assertNotIn('user_id', messages)

    def test_login_csrf_method_and_malformed_body(self):
        self.client.logout()
        self.assertEqual(self.post('吃饭38').status_code, 302)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(reverse('ai_assistant:extract'), '{}', content_type='application/json').status_code, 403)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('ai_assistant:extract')).status_code, 405)
        self.assertEqual(self.client.post(reverse('ai_assistant:extract'), '[]', content_type='application/json').status_code, 422)
