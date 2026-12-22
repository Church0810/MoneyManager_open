import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from ai_assistant.models import QaEvalSample
from ai_assistant.services.evaluation import evaluate
from ai_assistant.services.extractor import category_for
from ai_assistant.services.query_tools import run_tool
from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories
from smart_suggestions.models import Suggestion


@override_settings(LLM_API_KEY='unit-test-credential')
class T22Regressions(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('t22_user')
        initialize_default_categories(self.user)
        self.client.force_login(self.user)
        sdk = patch('ai_assistant.services.llm_client.OpenAI')
        self.sdk = sdk.start().return_value.chat.completions.create
        self.addCleanup(sdk.stop)
        for module in ('extractor', 'query_tools'):
            clock = patch(f'ai_assistant.services.{module}.local_today', return_value=date(2026, 12, 16))
            clock.start()
            self.addCleanup(clock.stop)

    def post(self, endpoint, **data):
        return self.client.post(reverse(f'ai_assistant:{endpoint}'), json.dumps(data),
                                content_type='application/json')

    @staticmethod
    def reply(data):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(data)))])

    def test_salary_aliases_are_scoped_to_current_user(self):
        for alias in ('工资', '薪资', '工资收入', '薪资收入'):
            with self.subTest(alias=alias):
                self.assertEqual(category_for(self.user, alias, '', 'income')[1], 'salary')
        foreign = User.objects.create_user('t22_without_categories')
        self.assertIsNone(category_for(foreign, '薪资', '', 'income')[1])

    def test_unknown_category_does_not_issue_card_and_missing_id_is_422(self):
        self.sdk.return_value = self.reply({'relevant': True, 'split_error': False, 'records': [{
            'amount': '45', 'category_name': '未知类目', 'relative_time': '今天',
            'note': '测试账单', 'bill_type': 'expense', 'confidence': 0.9,
        }]})
        result = self.post('extract', text='支出了45元').json()
        self.assertIn('类目', result['followup'])
        self.assertTrue(all('card_id' not in card for card in result['cards']))
        self.assertFalse(self.client.session.get('ai_cards'))
        response = self.post('confirm', client_token='invalid')
        self.assertEqual(response.status_code, 422)
        self.assertIn('卡片编号', response.json()['field_errors']['confirmation'])
        self.assertFalse(BillRecord.objects.exists())

    def test_confirm_rejects_legacy_card_missing_category(self):
        session = self.client.session
        session['ai_cards'] = {'invalid': {'user_id': self.user.pk, 'card': {
            'fields': {'amount': '45', 'bill_type': 'expense'}, 'missing_fields': ['category_code'],
        }}}
        session.save()
        response = self.post('confirm', card_id='invalid', client_token='invalid')
        self.assertEqual(response.status_code, 422)
        self.assertIn('缺少类目', response.json()['field_errors']['confirmation'])
        self.assertFalse(BillRecord.objects.exists())

    def test_eval_attributes_incomplete_confirmation_without_attempting_write(self):
        call_command('loaddata', 'fixtures/eval_samples.json', verbosity=0)
        with patch('ai_assistant.services.evaluation.extract', return_value={'missing_fields': ['category_code']}), \
                patch('ai_assistant.services.evaluation.confirm') as confirm:
            result = evaluate(QaEvalSample.objects.get(pk=1051))
        confirm.assert_not_called()
        self.assertFalse(result['passed'])
        self.assertIn('confirmation_ready', result['mismatches'])
        self.assertEqual(result['failure_reason'], '抽取错误')

    def test_malformed_tool_params_return_chinese_error(self):
        for params in ({'period': ['本月']}, {'period': '本月', 'extra': 3},
                       {'period': {'start': ['2026-12-01'], 'end': '2026-12-31'}}):
            with self.subTest(params=params):
                self.sdk.return_value = self.reply({'intent': 'income_expense_summary', 'params': params})
                response = self.post('ask', question='能否解释账单里的收支情况？')
                self.assertEqual(response.status_code, 422)
                self.assertIn('无法识别查询参数', response.json()['field_errors']['question'])
        self.assertFalse(Suggestion.objects.exists())

    def test_explicit_monthly_and_category_questions_use_backend_numbers(self):
        for kind, code, amount in (('expense', 'food', '36.15'), ('expense', 'shopping', '9'),
                                   ('neutral', 'internal_transfer', '100')):
            BillRecord.objects.create(user=self.user, trade_time='2026-12-16T12:00:00',
                                      amount=amount, bill_type=kind, category=code)
        for question, tool, fact, amount in (
                ('这月全部支出', 'income_expense_summary', 'expense', '45.15'),
                ('本月总支出多少', 'income_expense_summary', 'expense', '45.15'),
                ('这个月一共花了多少', 'income_expense_summary', 'expense', '45.15'),
                ('本月餐饮还有多少支出', 'sum_by_category', 'total', '36.15')):
            with self.subTest(question=question):
                self.sdk.side_effect = [self.reply({'intent': 'income_expense_summary', 'params': {'period': ['本月']}}),
                                        self.reply({'explanation': '按账单统计。'})]
                response = self.post('ask', question=question)
                self.assertEqual(response.status_code, 200, response.json())
                result = response.json()
                self.assertEqual(result['query_snapshot']['tool'], tool)
                self.assertEqual(result['facts'][fact], amount)

    def test_unsafe_or_invalid_tool_parameters_never_query_database(self):
        for tool, params in (('trend', {'months': True, 'bill_type': 'expense'}),
                             ('income_expense_summary', {'period': '本月;'}),
                             ('savings_progress', {'goal_id': -1})):
            with self.subTest(tool=tool, params=params), self.assertNumQueries(0), self.assertRaises(ValueError):
                run_tool(self.user, tool, params)

    def test_deterministic_amount_followup_preserves_yesterday(self):
        response = self.post('extract', text='没有金额昨天打车').json()
        self.assertEqual(response['followup'], '请补充金额。')
        self.assertNotIn('card_id', response)
        result = self.post('extract', text='26', followup=True).json()
        self.assertEqual(result['fields']['amount'], '26.00')
        self.assertEqual(result['fields']['trade_time'], '2026-12-15T00:00:00')
        self.sdk.assert_not_called()

    def test_targeted_eval_rejects_mock_duplicates_and_out_of_range_ids(self):
        for mode, ids in (('mock', '1016'), ('real', '1016,1016'), ('real', '1061')):
            with self.subTest(mode=mode, ids=ids), self.assertRaisesRegex(CommandError, '定向评测'):
                call_command('run_eval', mode=mode, sample_ids=ids)
        self.sdk.assert_not_called()
