import json
from datetime import datetime, time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ai_assistant.models import KnowledgeDoc
from analytics.views import _calculate_dashboard_totals
from bills.models import BillRecord
from bills.selectors import confirmed_bills, expense_qs
from bills.services.default_categories import initialize_default_categories


@override_settings(LLM_API_KEY='unit-test-credential')
class ClassificationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user('t17-owner')
        cls.other = User.objects.create_user('t17-other')
        initialize_default_categories(cls.user)
        initialize_default_categories(cls.other)

    def setUp(self):
        self.client.force_login(self.user)
        sdk = patch('ai_assistant.services.llm_client.OpenAI')
        self.sdk = sdk.start()
        self.addCleanup(sdk.stop)
        self.create_completion = self.sdk.return_value.chat.completions.create

    def bill(self, product_desc, **overrides):
        values = dict(user=self.user, amount=Decimal('38.20'), bill_type='expense',
                      category='other', trade_time=datetime.combine(timezone.now().date(), time.min),
                      product_desc=product_desc, counterparty='private-counterparty',
                      description='private-remark', data_hash=uuid4().hex)
        return BillRecord.objects.create(**{**values, **overrides})

    def reply(self, category, confidence, reason='按商品描述推荐。', **extra):
        result = dict(category_code=category, confidence=confidence, reason=reason, **extra)
        self.create_completion.return_value = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=json.dumps(result, ensure_ascii=False)),
        )])

    def recommend(self, bill):
        return self.client.post(reverse('analytics:api_recommend_category', args=[bill.pk]))

    def confirm(self, bill, category):
        detail = self.client.get(reverse('analytics:api_transactions'), {'id': bill.pk}).json()['transactions'][0]
        return self.client.post(reverse('analytics:api_edit_transaction'),
            {'id': bill.pk, 'category': category, 'version': detail['version']}, content_type='application/json')

    def test_keyword_fast_path_applies_food_with_reason_without_sdk(self):
        bill = self.bill('美团外卖')
        listed = self.client.get(reverse('analytics:imported_bills'))
        self.assertContains(listed, reverse('analytics:api_recommend_category', args=[bill.pk]))
        response = self.recommend(bill)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['reason'], '关键词命中')
        self.assertEqual(response.json()['category_code'], 'food')
        self.sdk.assert_not_called()
        bill.refresh_from_db()
        self.assertEqual((bill.category, bill.ai_confidence, bill.need_review), ('food', Decimal('1'), False))

    def test_conflicting_repayment_uses_scoped_knowledge_and_model_reason(self):
        bill = self.bill('还款', bill_type='neutral', category='other_neutral')
        KnowledgeDoc.objects.create(doc_type='category_definition', category_code='loan_repayment',
                                    title='贷款还款', content='借款归还口径')
        KnowledgeDoc.objects.create(user=self.other, doc_type='preference_rule', category_code='loan_repayment',
                                    title='还款规则', content='PRIVATE_FOREIGN_RULE')
        self.reply('loan_repayment', 0.45, '还款类型不明确，需要复核。')
        response = self.recommend(bill)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['category_code'], 'loan_repayment')
        self.assertEqual(response.json()['reason'], '还款类型不明确，需要复核。')
        self.assertTrue(response.json()['need_review'])
        self.create_completion.assert_called_once()
        prompt = self.create_completion.call_args.kwargs['messages'][0]['content']
        context = json.loads(prompt.splitlines()[-1])
        self.assertEqual(context['keyword_candidates'], ['credit_card_repayment', 'loan_repayment'])
        self.assertIn('借款归还口径', prompt)
        for private in ('PRIVATE_FOREIGN_RULE', 'private-counterparty', 'private-remark', '38.20'):
            self.assertNotIn(private, prompt)
        self.assertEqual(self.sdk.call_args.kwargs['max_retries'], 0)

    def test_069_pending_is_listed_and_omitted_from_confirmed_report(self):
        bill = self.bill('本地采购甲')
        self.bill('本地采购乙')
        self.reply('shopping', 0.69)
        self.assertTrue(self.recommend(bill).json()['need_review'])
        bill.refresh_from_db()
        self.assertTrue(bill.need_review)
        self.assertEqual(bill.ai_confidence, Decimal('0.69'))
        page = self.client.get(reverse('analytics:imported_bills'), {'review': 'pending', 'q': '本地采购'})
        self.assertContains(page, '待复核，请编辑并手动选择类目。')
        self.assertContains(page, '本地采购甲')
        self.assertNotContains(page, '本地采购乙')
        self.assertFalse(confirmed_bills(self.user).filter(pk=bill.pk).exists())
        totals = _calculate_dashboard_totals(self.user, bill.trade_time, bill.trade_time)
        self.assertEqual(totals['total_expense'], 38.20)

    def test_explicit_valid_category_clears_review_and_restores_statistics(self):
        bill = self.bill('需要复核', need_review=True, ai_confidence=Decimal('0.69'))
        self.assertFalse(expense_qs(self.user).filter(pk=bill.pk).exists())
        self.assertEqual(self.confirm(bill, 'salary').status_code, 422)
        bill.refresh_from_db()
        self.assertTrue(bill.need_review)
        self.assertEqual(self.confirm(bill, 'food').status_code, 200)
        bill.refresh_from_db()
        self.assertEqual((bill.category, bill.ai_category_confirmed, bill.need_review), ('food', True, False))
        self.assertTrue(expense_qs(self.user).filter(pk=bill.pk).exists())
        totals = _calculate_dashboard_totals(self.user, bill.trade_time, bill.trade_time)
        self.assertEqual(totals['total_expense'], 38.20)

    @override_settings(AI_CATEGORY_REVIEW_THRESHOLD=0.80)
    def test_threshold_can_be_overridden_and_is_strict(self):
        below = self.bill('未识别甲')
        boundary = self.bill('未识别乙')
        self.reply('shopping', 0.79)
        self.assertTrue(self.recommend(below).json()['need_review'])
        self.reply('shopping', 0.80)
        self.assertFalse(self.recommend(boundary).json()['need_review'])

    def test_no_keyword_calls_model_and_preserves_bill_facts(self):
        bill = self.bill('合成样本')
        self.reply('utilities', 0.70)
        response = self.recommend(bill)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['need_review'])
        self.create_completion.assert_called_once()
        updated = BillRecord.objects.get(pk=bill.pk)
        self.assertEqual(updated.category, 'utilities')
        for field in ('amount', 'bill_type', 'trade_time', 'data_hash', 'record_type'):
            self.assertEqual(getattr(updated, field), getattr(bill, field))

    def test_recommendation_refuses_foreign_deleted_and_anonymous_without_sdk(self):
        foreign = self.bill('不属于当前用户', user=self.other)
        deleted = self.bill('已删账单', is_deleted=True)
        for bill in (foreign, deleted):
            self.assertEqual(self.recommend(bill).status_code, 404)
        self.client.logout()
        self.assertEqual(self.recommend(foreign).status_code, 302)
        self.sdk.assert_not_called()

    def test_wrong_direction_or_generated_amount_rejected_without_write(self):
        bill = self.bill('需模型分类')
        for category, extra in (('salary', {}), ('food', {'amount': 42})):
            with self.subTest(category=category):
                self.reply(category, 0.95, **extra)
                response = self.recommend(bill)
                self.assertEqual(response.status_code, 503)
                self.assertIn('请手动选择类目', response.json()['message'])
                bill.refresh_from_db()
                self.assertEqual((bill.category, bill.ai_confidence, bill.need_review), ('other', None, False))
        self.assertEqual(self.create_completion.call_count, 4)
