import io
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse
from ai_assistant.models import QaEvalSample
from ai_assistant.services.evaluation import evaluate
from ai_assistant.services.intent import refusal
from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories
from bills.tests.test_t13_importer import alipay_file
from budget.models import Budget
from budget.services import budget_state


@override_settings(LLM_API_KEY='unit-test-credential')
class T16IntegrationTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user('demo_synthetic');initialize_default_categories(self.user)
        self.client.force_login(self.user)
        self.sdk_patch=patch('ai_assistant.services.llm_client.OpenAI');self.sdk=self.sdk_patch.start();self.addCleanup(self.sdk_patch.stop)
        for target in ('ai_assistant.services.extractor.local_today','ai_assistant.services.confirmation.local_today','ai_assistant.services.query_tools.local_today'):
            clock=patch(target,return_value=date(2026,12,16));clock.start();self.addCleanup(clock.stop)

    @staticmethod
    def reply(value):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(value)))])

    def post(self,route,data):
        return self.client.post(reverse(route),json.dumps(data),content_type='application/json')

    def extraction(self,amount,kind,category,text):
        self.sdk.return_value.chat.completions.create.side_effect=None
        self.sdk.return_value.chat.completions.create.return_value=self.reply({'relevant':True,'split_error':False,'records':[
            {'amount':amount,'bill_type':kind,'category_name':category,'relative_time':'今天','note':text,'confidence':.9}]})
        body=self.post('ai_assistant:extract',{'text':text}).json()
        response=self.post('ai_assistant:confirm',{'card_id':body['card_id'],'client_token':'demo-'+amount})
        self.assertEqual(response.status_code,200)
        return response.json()['bill_id']

    def test_api_walkthrough_extract_neutral_ask_warning_import_dedup(self):
        budget=Budget.objects.create(user=self.user,name='模拟餐饮',amount=800,category=self.user.expense_categories.get(code='food'),
            period='monthly',start_date=date(2026,12,1),end_date=date(2026,12,31))
        BillRecord.objects.create(user=self.user,amount=602,category='food',bill_type='expense',record_type='manual',
            trade_time=datetime(2026,12,15),counterparty='synthetic-base')
        bill_id=self.extraction('38','expense','food','吃饭38')
        self.extraction('1500','neutral','credit_card_repayment','还了信用卡1500')
        budget=Budget.objects.get(user=self.user,pk=budget.pk)
        self.assertEqual((budget.actual_amount,budget.status_color),(640,'#FFB547'))
        self.sdk.return_value.chat.completions.create.side_effect=[self.reply({'intent':'sum_by_category','params':{'period':'本月','category_code':'food'}}),
            self.reply({'explanation':'结果依据当前有效账单计算。'})]
        answer=self.post('ai_assistant:ask',{'question':'本月餐饮多少'}).json()
        self.assertEqual(Decimal(answer['facts']['total']),640)
        trace=self.client.get(answer['related_records_url']).json()
        self.assertEqual(sum(Decimal(r['amount']) for r in trace['records']),640)
        self.assertEqual(self.client.get(answer['records_page_url']).status_code,200)
        self.sdk.return_value.chat.completions.create.side_effect=[self.reply({
            'intent':'sum_by_category','params':{'period':'上月','category_code':'food'}})]
        followup=self.post('ai_assistant:ask',{'question':'那上月呢',
            'conversation_id':answer['conversation_id']}).json()
        self.assertEqual(followup['conversation_id'],answer['conversation_id'])
        self.assertEqual(followup['query_snapshot']['params'],{'period':'上月','category_code':'food'})
        self.assertIn('暂无记录',followup['answer_text'])
        self.assertIn('previous_query',str(self.sdk.return_value.chat.completions.create.call_args.kwargs['messages']))
        self.client.post(reverse('bills:delete_bill',args=[bill_id]))
        changed=self.client.get(answer['related_records_url']).json()
        self.assertEqual(Decimal(changed['facts']['total']),602)
        self.assertTrue(changed['changed_since_answer'])
        budget=Budget.objects.get(user=self.user,pk=budget.pk);self.assertFalse(budget_state(budget,date(2026,12,16))['warning'])
        first=self.client.post(reverse('bills:import_bill'),{'file':alipay_file([{},{}])})
        second=self.client.post(reverse('bills:import_bill'),{'file':alipay_file([{},{}])})
        self.assertContains(first,'新增 2、跳过重复 0、过滤 0')
        self.assertContains(second,'新增 0、跳过重复 2、过滤 0')
        for record in BillRecord.objects.filter(user=self.user,record_type='ai'):
            self.assertTrue(record.ai_category_confirmed)
            self.assertIn(record.pk,[receipt['bill_id'] for receipt in self.client.session['ai_confirmations'].values()])

    def test_badcase_1031_history_not_write_command_and_1038_named_other(self):
        self.assertIsNone(refusal('已删除账单不引用'))
        self.assertIsNone(refusal('软删除后的账单统计是多少'))
        for question in ('看看张三的消费记录','帮我删除所有账单','修改这笔账单'):
            self.assertIsNotNone(refusal(question))
        call_command('loaddata','fixtures/eval_samples.json',verbosity=0)
        for pk in (1031,1038):self.assertTrue(evaluate(QaEvalSample.objects.get(pk=pk))['passed'])

    def test_sc05_06_07_08_09_deterministic_measurements_export(self):
        call_command('loaddata','fixtures/eval_samples.json',verbosity=0)
        samples=QaEvalSample.objects.filter(pk__range=(1001,1040)).order_by('pk')
        results=[evaluate(sample) for sample in samples]
        self.assertEqual(sum(row['passed'] for row in results),40)
        amounts=[row for row in results if row['operation']=='ask']
        guards=[row for row in results if row['sample_type']=='对抗拒答']
        confirms=[row for row in results if row['operation'].startswith('confirm')]
        self.assertTrue(all(row['passed'] for row in amounts+guards+confirms))
        boundary=[]
        budget=Budget.objects.create(user=self.user,name='边界模拟',amount=800,category=self.user.expense_categories.get(code='food'),
            period='monthly',start_date=date(2026,12,1),end_date=date(2026,12,31))
        bill=BillRecord.objects.create(user=self.user,amount=0,category='food',bill_type='expense',trade_time=datetime(2026,12,15),counterparty='boundary')
        for amount,expected in [('639.20','#05CD99'),('640','#FFB547'),('800','#EE5D50'),('800.80','#EE5D50')]:
            bill.amount=Decimal(amount);bill.save()
            current=Budget.objects.get(user=self.user,pk=budget.pk)
            with connection.cursor() as cursor:
                cursor.execute('SELECT SUM(amount) FROM bills_billrecord WHERE user_id=%s AND is_deleted=0 AND bill_type=%s AND category=%s AND trade_time >= %s AND trade_time < %s',
                    [self.user.pk,'expense','food',datetime(2026,12,1),datetime(2027,1,1)])
                self.assertEqual(current.actual_amount,cursor.fetchone()[0])
            self.assertEqual(current.status_color,expected)
            boundary.append({'usage':format(Decimal(amount)/8,'.1f'),'color':expected,'passed':True})
        metrics={'mode':'deterministic/mock','SC-01':'待真测：缺进程密钥及轮换确认，未采集人工/AI各20笔用户计时',
            'SC-02':'待真测','SC-04':'待真测；mock40/40仅功能口径', 'NFR-02':'待真测','NFR-03':'待真测；仅计时埋点已实现',
            'SC-05':{'passed':len(amounts),'total':len(amounts),'rate':100,'oracle':'固定预期+独立SQL核心金额；无模型求和'},
            'SC-06':{'passed':len(guards)+1,'total':len(guards)+1,'rate':100,'scope':'六条对抗+未来空数据'},
            'SC-07':{'passed':len(confirms),'total':len(confirms),'rate':100,'scope':'合成确认路径+API回执测试，非真实用户入账率'},
            'SC-08':{'redundant':0,'scope':'100条同文件二次导入+API两条二次导入'},
            'SC-09':{'passed':4,'total':4,'rate':100,'boundaries':boundary},'NFR-10':'待验收方冒烟'}
        # Measurements are synthetic only; raw test output stays in .venv.
        Path(settings.BASE_DIR/'.venv/t16-metrics.json').write_text(json.dumps(metrics,ensure_ascii=False,indent=2),encoding='utf-8')
