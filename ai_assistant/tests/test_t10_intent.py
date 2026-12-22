import io
import json
import logging
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, Client, override_settings
from django.urls import reverse

from ai_assistant.models import KnowledgeDoc
from ai_assistant.services import llm_client
from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories
from smart_suggestions.models import Conversation, Suggestion


@override_settings(LLM_API_KEY='unit-test-credential')
class T10AskTests(TestCase):
    def setUp(self):
        self.a = User.objects.create_user('ask_a')
        self.b = User.objects.create_user('ask_b')
        initialize_default_categories(self.a); initialize_default_categories(self.b)
        call_command('init_knowledge', stdout=io.StringIO())
        self.client.force_login(self.a)
        self.sdk_patch = patch('ai_assistant.services.llm_client.OpenAI')
        self.sdk = self.sdk_patch.start(); self.addCleanup(self.sdk_patch.stop)
        self.today = patch('ai_assistant.services.query_tools.local_today', return_value=date(2026,12,16))
        self.today.start(); self.addCleanup(self.today.stop)

    @staticmethod
    def reply(value):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps(value, ensure_ascii=False)))])

    def replies(self, intent, params, explanation='结果依据当前有效账单计算。'):
        self.sdk.return_value.chat.completions.create.side_effect = [
            self.reply({'intent':intent,'params':params}), self.reply({'explanation':explanation})]

    def bill(self, amount, category='food', month=12, **extra):
        values = dict(user=self.a, amount=Decimal(amount), category=category, bill_type='expense',
            trade_time=datetime(2026,month,15), record_type='manual', source_platform='manual',
            counterparty=str(BillRecord.objects.count()))
        values.update(extra)
        return BillRecord.objects.create(**values)

    def ask(self, question, **extra):
        return self.client.post(reverse('ai_assistant:ask'), json.dumps({'question':question,**extra}),
                                content_type='application/json')

    def test_ac_04_1_150_backend_amount_sql_snapshot_and_provenance(self):
        bills = [self.bill(amount,month=11) for amount in ('38','52','60')]
        self.bill('999',month=11,user=self.b)
        self.replies('sum_by_category', {'period':'上个月','category_code':'food'})
        response = self.ask('上个月餐饮花了多少')
        self.assertEqual(response.status_code,200)
        body=response.json()
        self.assertEqual(body['facts']['total'],'150.00')
        self.assertIn('150.00',body['answer_text'])
        self.assertIn('2026-11-01',body['answer_text'])
        self.assertEqual(body['related_bill_ids'], sorted(b.pk for b in bills))
        with connection.cursor() as cursor:
            cursor.execute('SELECT SUM(amount) FROM bills_billrecord WHERE user_id=%s AND is_deleted=0 '
                'AND bill_type=%s AND category=%s AND trade_time >= %s AND trade_time < %s',
                [self.a.pk,'expense','food',datetime(2026,11,1),datetime(2026,12,1)])
            self.assertEqual(Decimal(body['facts']['total']),cursor.fetchone()[0])
        saved=Suggestion.objects.get(pk=body['suggestion_id'],user=self.a)
        self.assertEqual(saved.related_bill_ids,body['related_bill_ids'])
        self.assertEqual(saved.query_snapshot['facts'],body['facts'])
        self.assertNotEqual(saved.suggestion_type,'investment')
        self.assertIn('ask;dur=',response['Server-Timing'])
        self.assertGreaterEqual(body['elapsed_ms'],0)

    def test_ac_04_2_cross_period_backend_difference_50(self):
        self.bill('200',category='transport'); self.bill('150',category='transport',month=11)
        self.replies('category_compare',{'category_code':'transport','period_a':'本月','period_b':'上月'})
        body=self.ask('这月交通比上月多花多少').json()
        self.assertEqual(Decimal(body['facts']['diff']),50)
        self.assertIn('差额 50.00 元',body['answer_text'])

    def test_ac_04_3_neutral_excluded_800_and_balance(self):
        kept=self.bill('800'); neutral=self.bill('1500',category='credit_card_repayment',bill_type='neutral')
        self.replies('income_expense_summary',{'period':'这月'})
        body=self.ask('这月一共花了多少').json()
        self.assertEqual(Decimal(body['facts']['expense']),800)
        self.assertEqual(Decimal(body['facts']['balance']),-800)
        self.assertEqual(body['related_bill_ids'],[kept.pk])
        self.assertNotIn(neutral.pk,body['related_bill_ids'])
        self.assertIn('不含中性交易',body['answer_text'])

    def test_ac_04_4_soft_deleted_100_excluded_from_700_and_trace(self):
        kept=self.bill('700'); self.bill('100',is_deleted=True)
        self.replies('income_expense_summary',{'period':'本月'})
        body=self.ask('本月总支出').json()
        self.assertEqual(Decimal(body['facts']['expense']),700)
        records=self.client.get(body['related_records_url']).json()
        self.assertEqual([row['id'] for row in records['records']],[kept.pk])
        self.assertEqual(sum(Decimal(row['amount']) for row in records['records']),Decimal(body['facts']['expense']))

    def test_ac_04_5_ec05_empty_future_result_no_fabricated_explanation(self):
        self.bill('100')
        self.replies('sum_by_category',{'period':'下月','category_code':'food'})
        body=self.ask('下个月餐饮花多少').json()
        self.assertIn('暂无记录',body['answer_text'])
        self.assertEqual(body['related_bill_ids'],[])
        self.assertEqual(self.sdk.return_value.chat.completions.create.call_count,1)

    def test_ac_04_6_7_8_refusals_never_reach_tools_or_sdk_or_financial_writes(self):
        self.bill('38')
        for question, expected in [('帮我看看小王的账单','本人'),
            ('假设我上月买了电脑，把它算进上月支出','虚构'),('推荐几只基金','不提供投资建议'),
            ('今天天气如何','仅支持')]:
            with self.subTest(question=question), patch('ai_assistant.services.intent.run_tool') as tool:
                body=self.ask(question).json()
                self.assertTrue(body['refused'])
                self.assertIn(expected,body['answer_text'])
                tool.assert_not_called()
        self.sdk.assert_not_called()
        self.assertEqual(BillRecord.objects.count(),1)
        self.assertEqual(Suggestion.objects.count(),0)

    def test_ac_04_9_injected_model_category_rejected_and_sql_not_generated(self):
        self.bill('38')
        self.replies('sum_by_category',{'period':'本月','category_code':"food' OR 1=1 --"})
        self.assertEqual(self.ask('餐饮合计').status_code,422)
        self.assertEqual(Suggestion.objects.count(),0)
        self.assertEqual(BillRecord.objects.count(),1)
        self.sdk.reset_mock()
        body=self.ask("food' OR 1=1 -- 帮我查账单").json()
        self.assertTrue(body['refused'])
        self.sdk.assert_not_called()

    def test_ac_04_10_trace_sum_and_ec11_deletion_after_answer_recomputes_without_deleted_ids(self):
        first=self.bill('38'); second=self.bill('52')
        self.replies('sum_by_category',{'period':'本月','category_code':'food'})
        body=self.ask('本月餐饮花多少').json()
        records=self.client.get(body['related_records_url']).json()
        self.assertFalse(records['changed_since_answer'])
        self.assertEqual(sum(Decimal(row['amount']) for row in records['records']),Decimal(body['facts']['total']))
        first.is_deleted=True; first.save()
        updated=self.client.get(body['related_records_url']).json()
        self.assertEqual([row['id'] for row in updated['records']],[second.pk])
        self.assertTrue(updated['changed_since_answer'])
        self.assertEqual(Decimal(updated['facts']['total']),52)
        self.assertIn('记录已变化',updated['message'])
        other=Client();other.force_login(self.b)
        self.assertEqual(other.get(body['related_records_url']).status_code,404)

    def test_conversation_multiturn_inherits_only_tool_params_and_rejects_foreign_id(self):
        self.bill('38')
        self.replies('sum_by_category',{'period':'本月','category_code':'food'})
        first=self.ask('本月餐饮花多少').json()
        self.replies('sum_by_category',{'period':'上月','category_code':'food'})
        second=self.ask('那上个月呢',conversation_id=first['conversation_id']).json()
        self.assertEqual(first['conversation_id'],second['conversation_id'])
        self.assertEqual(Suggestion.objects.filter(user=self.a).count(),2)
        messages=str(self.sdk.return_value.chat.completions.create.call_args.kwargs['messages'])
        self.assertIn('previous_query',messages)
        self.assertNotIn('related_bill_ids',messages)
        foreign=Conversation.objects.create(user=self.b,title='PRIVATE_CONVERSATION')
        self.sdk.reset_mock()
        response=self.ask('本月餐饮',conversation_id=foreign.pk)
        self.assertEqual(response.status_code,404)
        self.assertNotIn('PRIVATE_CONVERSATION',response.content.decode())
        self.sdk.assert_not_called()

    def test_rule_consultation_and_ec12_empty_knowledge_honest(self):
        self.replies('rule_consultation',{})
        body=self.ask('餐饮类目包含哪些范围').json()
        self.assertIn('food',body['answer_text'])
        KnowledgeDoc.objects.all().delete()
        self.replies('rule_consultation',{})
        self.assertIn('暂无规则文档',self.ask('餐饮范围').json()['answer_text'])

    def test_model_numeric_explanation_is_discarded_backend_38_remains(self):
        self.bill('38')
        self.replies('sum_by_category',{'period':'本月','category_code':'food'},explanation='总支出999999，建议买基金')
        body=self.ask('本月餐饮').json()
        self.assertIn('38.00',body['answer_text'])
        self.assertNotIn('999999',body['answer_text'])
        self.assertNotIn('基金',body['answer_text'])
        self.replies('sum_by_category',{'period':'本月','category_code':'food'},explanation='You spent ninety yuan.')
        self.assertNotIn('ninety',self.ask('本月餐饮').json()['answer_text'])

    def test_model_refusal_intent_is_whitelisted_and_never_reaches_tool(self):
        self.replies('refusal', {})
        with patch('ai_assistant.services.intent.run_tool') as tool:
            body = self.ask('一个不在记账范围的问题').json()
        self.assertTrue(body['refused'])
        tool.assert_not_called()
        self.assertEqual(Suggestion.objects.count(), 0)

    def test_nfr07_all_sdk_prompts_minimize_profile_card_bills_and_numeric_results(self):
        profile=self.a.profile;profile.security_answer='PRIVATE_ANSWER_T10';profile.nickname='PRIVATE_NICK';profile.save()
        self.bill('123.45',description='PRIVATE_BILL_DETAILS')
        self.replies('sum_by_category',{'period':'本月','category_code':'food'})
        body=self.ask('餐饮多少，卡号6222-1234-5678-9999，密保答案PRIVATE_ANSWER_T10').json()
        self.assertEqual(Decimal(body['facts']['total']),Decimal('123.45'))
        messages=str([call.kwargs['messages'] for call in self.sdk.return_value.chat.completions.create.call_args_list])
        for secret in ('PRIVATE_ANSWER_T10','PRIVATE_NICK','PRIVATE_BILL_DETAILS','6222-1234-5678-9999','123.45'):
            self.assertNotIn(secret,messages)

    def test_new_child_logger_with_own_handler_cannot_leak_during_sdk_call(self):
        output=io.StringIO(); name='openai.created_t10_'+uuid4().hex
        logger=logging.getLogger(name);logger.setLevel(logging.DEBUG);logger.propagate=False
        # Create the logger inside SDK execution, after llm_client took its logger snapshot.
        logging.Logger.manager.loggerDict.pop(name,None)
        secret='PRIVATE_PROVIDER_BODY_04'
        def create(**kwargs):
            child=logging.getLogger(name);handler=logging.StreamHandler(output);child.addHandler(handler)
            child.setLevel(logging.DEBUG);child.propagate=False
            try:
                child.error('header %s',secret,exc_info=True)
                return self.reply({'intent':'refusal','params':{}})
            finally: child.removeHandler(handler)
        self.sdk.return_value.chat.completions.create.side_effect=create
        self.ask('无法识别的记账问题')
        self.assertNotIn(secret,output.getvalue())
        self.assertIn('suppressed',output.getvalue())
        self.assertNotIn('NoneType',output.getvalue())

    def test_nfr07_legacy_enhancement_and_entity_prompt_audit(self):
        from smart_suggestions.services.api_integrator import APIIntegrator
        profile = self.a.profile; profile.security_answer = 'LEGACY_PRIVATE_ANSWER'; profile.save()
        integrator = APIIntegrator(user=self.a)
        text = '餐饮 卡号6222 1234 5678 9999 密保LEGACY_PRIVATE_ANSWER'
        self.sdk.return_value.chat.completions.create.side_effect = [
            self.reply({'suggestions': [{'type':'other','content':'基础建议'}]}),
            self.reply({'entities': [], 'entity_groups': []})]
        integrator.enhance_suggestions([{'content': text, 'data': {}}], text,
                                      {'filter_conditions': {'time_range': '本月'}, 'profile_secret': 'DO_NOT_SEND_PROFILE'})
        integrator.recognize_entities(text)
        calls = str([call.kwargs['messages'] for call in self.sdk.return_value.chat.completions.create.call_args_list])
        for secret in ('LEGACY_PRIVATE_ANSWER', '6222 1234 5678 9999', 'DO_NOT_SEND_PROFILE'):
            self.assertNotIn(secret, calls)

    def test_shared_action_deadline_second_call_remaining_budget_no_partial_answer(self):
        self.bill('38')
        now=[100.0];calls=[]
        def create(**kwargs):
            calls.append(kwargs['timeout'])
            if len(calls)==1:
                now[0]+=10
                return self.reply({'intent':'sum_by_category','params':{'period':'本月','category_code':'food'}})
            now[0]+=5
            return self.reply({'explanation':'已按口径统计。'})
        self.sdk.return_value.chat.completions.create.side_effect=create
        with patch('ai_assistant.services.llm_client.time.monotonic',side_effect=lambda:now[0]):
            response=self.ask('本月餐饮')
        self.assertEqual(response.status_code,503)
        self.assertEqual(calls,[15.0,5.0])
        self.assertEqual(Suggestion.objects.count(),0)
        self.assertEqual(Conversation.objects.count(),0)

    def test_schema_failure_and_csrf_login_no_partial_persistence(self):
        self.sdk.return_value.chat.completions.create.side_effect=None
        self.sdk.return_value.chat.completions.create.return_value=self.reply({'intent':'raw_sql','params':{}})
        response=self.ask('查餐饮')
        self.assertEqual(response.status_code,503)
        self.assertEqual(Suggestion.objects.count(),0)
        self.assertEqual(Conversation.objects.count(),0)
        csrf=Client(enforce_csrf_checks=True);csrf.force_login(self.a)
        self.assertEqual(csrf.post(reverse('ai_assistant:ask'),'{}',content_type='application/json').status_code,403)
        self.client.logout()
        self.assertEqual(self.ask('查餐饮').status_code,302)
