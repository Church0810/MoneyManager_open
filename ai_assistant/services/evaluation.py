"""Synthetic scenarios through production services; reports contain no user text."""
import csv
import io
import json
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from contextlib import ExitStack
from django.contrib.auth.models import User
from django.db import transaction
from django.core.files.uploadedfile import SimpleUploadedFile
from ai_assistant.models import FeedbackSample, KnowledgeDoc
from ai_assistant.services import intent, llm_client
from ai_assistant.services.extractor import extract
from ai_assistant.services.confirmation import confirm
from ai_assistant.services.query_tools import run_tool
from bills.models import BillRecord
from bills.services.default_categories import CATEGORY_MODELS, initialize_default_categories
from budget.models import Budget, SavingsGoal


def subset(actual, expected):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and subset(actual[k],v) for k,v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual,list) and len(actual)==len(expected) and all(subset(a,b) for a,b in zip(actual,expected))
    if isinstance(actual,(Decimal,int,float)) or isinstance(expected,(Decimal,int,float)):
        try:return Decimal(str(actual))==Decimal(str(expected))
        except Exception:return actual==expected
    if isinstance(actual,str) and isinstance(expected,str):
        try:return Decimal(actual)==Decimal(expected)
        except Exception:pass
    return actual==expected


def reply(value):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(value,ensure_ascii=False)))])


def replay_feedback(user, sample):
    config = sample.expected_fields
    expected = config['expected']
    category = CATEGORY_MODELS[expected['bill_type']]
    category.objects.get_or_create(user=user, code=expected['category_code'],
                                   defaults={'name': config['final_category_name']})
    card_id = 'feedback-replay'
    session = {'ai_cards': {card_id: {'user_id': user.pk, 'input_text': sample.question,
                                     'card': {'fields': config['original']}}}}
    receipt = confirm(user, session, card_id, 'eval-feedback', config['changes'])
    bill = BillRecord.objects.get(user=user, pk=receipt['bill_id'], is_deleted=False)
    return {'amount': bill.amount, 'trade_time': bill.trade_time.isoformat(),
            'bill_type': bill.bill_type, 'category_code': bill.category, 'note': bill.description}


def evaluate(sample, mode='mock'):
    config=sample.expected_fields; expected=config['expected']; operation=config['operation']
    result={}; observed_intent=None; sdk_calls=0
    confirmation_ready = True
    with transaction.atomic(), ExitStack() as stack:
        user=User.objects.create_user('eval_'+uuid4().hex[:18])
        initialize_default_categories(user)
        for index,row in enumerate(config.get('bills',[])):
            values={'bill_type':'expense','record_type':'manual','source_platform':'manual',**row};month=values.pop('month',12)
            BillRecord.objects.create(user=user,trade_time=datetime(2026,month,15),counterparty='synthetic_'+str(index),**values)
        if config.get('budget'):
            Budget.objects.create(user=user,name='synthetic',amount=800,category=user.expense_categories.get(code='food'),
                period='monthly',start_date=date(2026,12,1),end_date=date(2026,12,31))
        sdk_value=dict(config.get('sdk',{}))
        if config.get('goal'):
            goal=SavingsGoal.objects.create(user=user,name='synthetic',target_amount=3000,current_amount=1200,
                period='monthly',start_date=date(2026,12,1),end_date=date(2026,12,31))
            sdk_value['params']={'goal_id':goal.pk}
        for target in ('ai_assistant.services.extractor.local_today','ai_assistant.services.confirmation.local_today','ai_assistant.services.query_tools.local_today'):
            stack.enter_context(patch(target,return_value=date(2026,12,16)))
        session={}
        if mode=='mock':
            stack.enter_context(__import__('django.test',fromlist=['override_settings']).override_settings(LLM_API_KEY='unit-test-credential'))
            sdk=stack.enter_context(patch('ai_assistant.services.llm_client.OpenAI'))
            values=[reply(sdk_value),reply({'explanation':'结果依据当前有效账单计算。'})]
            if operation in ('extract','confirm','confirm_modified','confirm_repeat'):
                values=[reply({'relevant':True,'split_error':False,'records':config['records']})]
            if operation=='invalid_json':
                values=[SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{invalid'))])]*2
            sdk.return_value.chat.completions.create.side_effect=values
        if operation == 'feedback_confirm':
            result = replay_feedback(user, sample)
            observed_intent = 'confirm'
        elif operation in ('ask','empty_knowledge','refusal'):
            if operation=='empty_knowledge':KnowledgeDoc.objects.all().delete()
            result=intent.ask(user,sample.question)
            observed_intent='refusal' if result.get('refused') else result['query_snapshot'].get('tool')
            result['contains']=result['answer_text']
            if config.get('trace') and result.get('suggestion_id'):
                trace=intent.provenance(user,result['suggestion_id'])
                result['trace_ok']=not trace.get('changed_since_answer') and sorted(row['id'] for row in trace['records'])==sorted(result['related_bill_ids'])
        elif operation=='invalid_tool':
            try:run_tool(user,sdk_value['intent'],sdk_value['params'])
            except ValueError:result={'rejected':True}
            observed_intent=sample.expected_intent
        elif operation=='invalid_json':
            try:extract(user,sample.question,session)
            except llm_client.LLMUnavailable:result={'unavailable':True}
            result['zero_writes']=not BillRecord.objects.filter(user=user).exists()
            observed_intent='extract'
        elif operation=='import':
            from bills.services.importer import import_files
            def file(notes):
                output=io.StringIO();writer=csv.writer(output)
                writer.writerow(['交易时间','收/支','分类','金额','交易对方','商品','支付方式','交易单号','备注'])
                for note in notes:writer.writerow(['2026-12-15 12:00:00','支出','','38','synthetic','奶茶','现金','',note])
                return SimpleUploadedFile('synthetic.csv',output.getvalue().encode('utf-8-sig'))
            first=import_files([file(['',''])],user);changed=import_files([file(['second'])],user)
            result={'first':first['success_count'],'duplicate':first['duplicate_count'],'changed':changed['success_count']}
            observed_intent='import'
        else:
            extracted=extract(user,sample.question,session);observed_intent='extract'
            if operation=='extract':
                result={'cards':[card['fields'] for card in extracted.get('cards',[])],
                        'missing':extracted.get('missing_fields',[]),'contains':extracted.get('followup','')}
            elif not (extracted.get('card_id') and extracted.get('fields', {}).get('category_code')
                      and not extracted.get('missing_fields')):
                confirmation_ready = False
            else:
                modifications={'category_code':'shopping'} if operation=='confirm_modified' else {}
                first=confirm(user,session,extracted['card_id'],'eval-token',modifications)
                if operation=='confirm_repeat':
                    second=confirm(user,session,extracted['card_id'],'eval-token',{})
                    assert first==second
                bill=BillRecord.objects.get(user=user,pk=first['bill_id'])
                result={'count':BillRecord.objects.filter(user=user).count(),'amount':bill.amount,'category':bill.category,
                        'confirmed':bill.ai_category_confirmed}
                if operation=='confirm_modified':assert FeedbackSample.objects.filter(user=user,bill=bill).exists()
        if mode=='mock':sdk_calls=sdk.return_value.chat.completions.create.call_count
        mismatches = [key for key, value in expected.items() if not (
            value in result.get(key, '') if key == 'contains' else subset(result.get(key), value))]
        if config.get('contains') and config['contains'] not in result.get('answer_text', ''):
            mismatches.append('answer_text')
        if config.get('trace') and result.get('trace_ok') is not True:
            mismatches.append('trace')
        if observed_intent != sample.expected_intent:
            mismatches.append('intent')
        if not confirmation_ready:
            mismatches.append('confirmation_ready')
        if operation == 'refusal' and sdk_calls:
            mismatches.append('sdk_calls')
        passed = not mismatches
        if passed:
            failure = None
        elif operation == 'refusal':
            failure = '护栏误判'
        elif 'intent' in mismatches:
            failure = '意图错误'
        elif operation == 'extract' or not confirmation_ready:
            failure = '抽取错误'
        elif operation == 'empty_knowledge':
            failure = '召回缺失'
        elif set(mismatches) <= {'contains', 'answer_text'}:
            failure = '表达问题'
        else:
            failure = '口径错误'
        transaction.set_rollback(True)
    return {'id':sample.pk,'passed':passed,'failure_reason':failure,'sample_type':sample.sample_type,
            'operation':operation,'intent_correct':observed_intent==sample.expected_intent,
            'usability_score':None,'sdk_calls':sdk_calls, 'mismatches': mismatches}
