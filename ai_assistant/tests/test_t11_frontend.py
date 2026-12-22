import json
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories
from ai_assistant.services.llm_client import LLMUnavailable


class T11FrontendTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('frontend_synthetic')
        initialize_default_categories(self.user)
        self.client.force_login(self.user)

    def post(self, name, data):
        return self.client.post(reverse('ai_assistant:' + name), json.dumps(data), content_type='application/json')

    def test_page_has_both_forms_csrf_scripts_and_old_navigation(self):
        response = self.client.get(reverse('ai_assistant:page'))
        for content in ('ask-form', 'extract-form', 'csrfmiddlewaretoken', 'confirmation.js', 'ask.js', 'aria-live'):
            self.assertContains(response, content)
        self.client.logout()
        self.assertEqual(self.client.get(reverse('ai_assistant:page')).status_code, 302)

    def test_ac_03_1_card_html_fields_escaped_and_no_write(self):
        record = dict(amount='38', category_name='餐饮美食', relative_time='今天',
                      note='<script>attack</script>', bill_type='expense', confidence=.9)
        with patch('ai_assistant.services.extractor.llm_client.chat_json', return_value={
                'relevant': True, 'split_error': False, 'records': [record]}):
            body = self.post('extract', {'text': '吃饭38'}).json()
        html = body['cards_html']
        for text in ('38.00', 'food', 'expense', '餐饮美食', '支出', '置信度', body['fields']['trade_time']):
            self.assertIn(text, html)
        self.assertNotIn('<script>', html)
        self.assertIn('&lt;script&gt;', html)
        self.assertEqual(BillRecord.objects.count(), 0)

    def test_ac_03_5_neutral_card_explicit_label(self):
        record = dict(amount='1500', category_name='信用卡还款', relative_time='今天',
                      note='还款', bill_type='neutral', confidence=.9)
        with patch('ai_assistant.services.extractor.llm_client.chat_json', return_value={
                'relevant': True, 'split_error': False, 'records': [record]}):
            body = self.post('extract', {'text': '还了信用卡1500'}).json()
        self.assertIn('不计入本月支出', body['cards_html'])
        self.assertIn('credit_card_repayment', body['cards_html'])
        self.assertIn('信用卡还款', body['cards_html'])
        self.assertIn('中性交易', body['cards_html'])

    def test_ac_04_10_answer_link_html_records_and_deleted_exclusion(self):
        bill = BillRecord.objects.create(user=self.user, amount=Decimal('38'), category='food',
            bill_type='expense', trade_time=datetime.now(), record_type='manual', counterparty='synthetic')
        with patch('ai_assistant.services.intent.llm_client.chat_json', side_effect=[
            {'intent':'sum_by_category', 'params':{'period':'本月','category_code':'food'}},
            {'explanation':'结果依据当前有效账单计算。'}]):
            body = self.post('ask', {'question':'本月餐饮多少'}).json()
        self.assertIn('38.00', body['answer_html'])
        self.assertIn('日期范围为', body['answer_text'])
        self.assertIn('（不含）', body['answer_text'])
        self.assertNotIn('end_exclusive', body['answer_text'])
        self.assertIn('end_exclusive', body['query_snapshot']['periods']['period'])
        self.assertIn('?format=html', body['answer_html'])
        response = self.client.get(body['records_page_url'])
        self.assertContains(response, '38.00')
        self.assertContains(response, '当前查询口径')
        bill.is_deleted = True; bill.save()
        response = self.client.get(body['records_page_url'])
        self.assertContains(response, '记录已变化')
        self.assertContains(response, '暂无记录')
        other = User.objects.create_user('other_frontend')
        self.client.force_login(other)
        self.assertEqual(self.client.get(body['records_page_url']).status_code, 404)

    def test_503_has_clear_message_no_half_answer_or_bill(self):
        with patch('ai_assistant.services.intent.llm_client.chat_json', side_effect=LLMUnavailable):
            response = self.post('ask', {'question':'餐饮多少'})
        self.assertEqual(response.status_code, 503)
        self.assertIn('稍后重试', response.json()['message'])
        self.assertNotIn('answer_html', response.json())
        self.assertEqual(BillRecord.objects.count(), 0)
