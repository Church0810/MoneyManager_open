import json
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from ai_assistant.models import CategoryPreference, ClassificationJob, KnowledgeDoc
from ai_assistant.services.batch_classification import run_job
from ai_assistant.services.batch_cost import BatchCost
from ai_assistant.services.classifier import recommend_category
from ai_assistant.services.rag import retrieve
from bills.selectors import visible_bills
from bills.services.default_categories import initialize_default_categories
from bills.tests.test_t13_importer import alipay_file


def unresolved(count):
    return [{'商品说明': '无线静音鼠标', '交易对方': '本地供货商'} for _ in range(count)]


def sdk_reply(request):
    prompt = request['messages'][0]['content'].rsplit('\n', 1)[1]
    rows = json.loads(prompt)['bills']
    replies = {row['id']: {'category_code': 'shopping', 'reason': '日常用品', 'confidence': .9}
               for row in rows}
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(replies)))],
                           usage=SimpleNamespace(prompt_tokens=700, completion_tokens=80 * len(rows)))


@override_settings(LLM_API_KEY='unit-test-credential', LLM_MODEL='qwen-plus')
class ImportClassificationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('t18-import')
        initialize_default_categories(self.user)
        self.client.force_login(self.user)
        sdk = patch('ai_assistant.services.llm_client.OpenAI')
        self.sdk = sdk.start()
        self.addCleanup(sdk.stop)
        self.completion = self.sdk.return_value.chat.completions.create

    def upload(self, rows):
        return self.client.post(reverse('bills:import_bill'), {'file': alipay_file(rows)})

    def test_rule_pass_measured_and_no_model_for_rule_only(self):
        with patch('ai_assistant.services.batch_classification.monotonic', side_effect=[10, 10.125]):
            response = self.upload([{}, {}, {}])
        job = ClassificationJob.objects.get(user=self.user)
        self.assertEqual((str(job.rule_ms), job.status), ('125.000', 'completed'))
        self.assertEqual(job.items.filter(status='rule', reason='关键词命中').count(), 3)
        self.assertContains(response, '分类已完成')
        self.sdk.assert_not_called()

    def test_job_transitions_and_other_ratio_refresh(self):
        self.completion.side_effect = lambda **kwargs: sdk_reply(kwargs)
        response = self.upload([{}] + unresolved(1))
        job = ClassificationJob.objects.get(user=self.user)
        status_url = reverse('bills:import_classification_status', args=[job.pk])
        self.assertContains(response, status_url)
        self.assertContains(response, 'import_classification.js')
        self.assertContains(response, '占新增 50.00%')
        self.assertEqual(self.client.get(status_url).json()['status'], 'queued')
        run_job(job.pk, self.user)
        self.assertEqual(self.client.get(status_url).json() | {'rule_ms': None}, {
            'status': 'completed', 'other_count': 0, 'other_percentage': '0.00',
            'total': 2, 'failure_count': 0, 'rule_ms': None,
        })
        run_job(job.pk, self.user)
        self.completion.assert_called_once()
        other = User.objects.create_user('t18-foreign')
        self.client.force_login(other)
        self.assertEqual(self.client.get(status_url).status_code, 404)

    def test_middle_batch_error_records_each_failure_and_preserves_rules(self):
        completed = []

        def reply(**kwargs):
            completed.append(len(json.loads(kwargs['messages'][0]['content'].rsplit('\n', 1)[1])['bills']))
            if len(completed) == 2:
                raise RuntimeError('provider failure')
            return sdk_reply(kwargs)

        self.completion.side_effect = reply
        self.upload([{}] + unresolved(17))
        job = ClassificationJob.objects.get(user=self.user)
        run_job(job.pk, self.user)
        job.refresh_from_db()
        self.assertEqual(completed, [8, 8, 1])
        self.assertEqual((job.status, job.sdk_calls), ('completed_errors', 3))
        self.assertEqual(job.items.filter(status='failed', reason='模型调用失败，请手动选择').count(), 8)
        self.assertEqual(job.items.filter(status='llm').count(), 9)
        self.assertTrue(job.items.filter(status='rule', bill__category='food').exists())
        self.assertEqual(visible_bills(self.user).filter(need_review=True).count(), 8)

    def test_batch_payload_omits_bill_facts_and_checks_each_direction(self):
        responses = []

        def reply(**kwargs):
            prompt = kwargs['messages'][0]['content']
            for private_value in ('仅本地对方', '私有备注', '1234.56', 'T18_PRIVATE_ID'):
                self.assertNotIn(private_value, prompt)
            if not responses:
                responses.append('wrong direction')
                values = {'1': {'category_code': 'salary', 'confidence': .8, 'reason': '不符方向'}}
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(values)))])
            responses.append('correct direction')
            return sdk_reply(kwargs)

        self.completion.side_effect = reply
        self.upload([{'商品说明': '无线静音鼠标', '交易对方': '仅本地对方', '备注': '私有备注',
                      '金额': '1234.56', '交易订单号': 'T18_PRIVATE_ID'}])
        job = ClassificationJob.objects.get(user=self.user)
        run_job(job.pk, self.user)
        job.refresh_from_db()
        self.assertEqual(responses, ['wrong direction', 'correct direction'])
        self.assertEqual((job.sdk_calls, job.status), (2, 'completed'))
        self.assertTrue(job.items.filter(status='llm', bill__category='shopping').exists())

    def test_ambiguous_neutral_repayment_is_reviewable_even_at_threshold(self):
        self.upload([{'商品说明': '还款', '收/支': '不计收支', '交易分类': '资金划转'}])
        self.completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content='{"1":{"category_code":"credit_card_repayment","confidence":0.7,"reason":"账单还款"}}'
        ))])
        job = ClassificationJob.objects.get(user=self.user)
        run_job(job.pk, self.user)
        self.completion.assert_called_once()
        self.assertTrue(job.items.filter(status='llm', reason='还款方式不明确，请手动选择',
                                         bill__category='other_neutral', bill__need_review=True).exists())

    def test_job_skips_later_user_edit_and_soft_delete(self):
        self.upload(unresolved(2))
        first, second = visible_bills(self.user).order_by('pk')
        first.category = 'food'
        first.save()
        second.is_deleted = True
        second.save()
        job = ClassificationJob.objects.get(user=self.user)
        run_job(job.pk, self.user)
        first.refresh_from_db()
        self.assertEqual(first.category, 'food')
        self.assertEqual(job.items.filter(status='skipped').count(), 2)
        self.sdk.assert_not_called()

    def test_budget_denies_attempt_before_sdk_and_leaves_reviewable_bill(self):
        self.upload(unresolved(1))
        job = ClassificationJob.objects.get(user=self.user)
        with patch.object(BatchCost, 'LIMIT', 0):
            run_job(job.pk, self.user)
        job.refresh_from_db()
        self.assertEqual((job.status, job.sdk_calls), ('halted', 0))
        self.completion.assert_not_called()
        self.assertTrue(job.items.filter(status='failed', bill__need_review=True).exists())

    def correct(self, bill, category):
        detail = self.client.get(reverse('analytics:api_transactions'), {'id': bill.pk}).json()['transactions'][0]
        response = self.client.post(reverse('analytics:api_edit_transaction'),
            {'id': bill.pk, 'category': category, 'version': detail['version']}, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)

    def test_preference_threshold_requires_consecutive_distinct_corrections(self):
        self.upload(unresolved(6))
        bills = list(visible_bills(self.user).order_by('pk'))
        for bill, code in zip(bills[:5], ['food', 'food', 'shopping', 'food', 'food']):
            self.correct(bill, code)
        self.correct(bills[4], 'food')
        self.assertFalse(CategoryPreference.objects.get(user=self.user).pending)
        self.correct(bills[5], 'food')
        self.assertTrue(CategoryPreference.objects.get(user=self.user).pending)
        self.assertFalse(KnowledgeDoc.objects.filter(user=self.user).exists())

    def test_confirmation_publishes_scoped_knowledge_and_changes_future_classification(self):
        self.upload(unresolved(4))
        *support, next_bill = visible_bills(self.user).order_by('pk')
        for bill in support:
            self.correct(bill, 'food')
        self.completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content='{"category_code":"shopping","confidence":0.9,"reason":"按描述"}'
        ))])
        self.assertEqual(recommend_category(self.user, next_bill)['category_code'], 'shopping')
        self.completion.assert_called_once()
        candidate = CategoryPreference.objects.get(user=self.user, pending=True)
        url = reverse('analytics:approve_category_preference', args=[candidate.pk])
        self.assertContains(self.client.get(reverse('analytics:imported_bills')), '待确认的分类偏好')
        self.assertEqual(self.client.get(url).status_code, 405)
        other = User.objects.create_user('t18-preference-foreign')
        self.client.force_login(other)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(url).status_code, 302)
        doc = KnowledgeDoc.objects.get(user=self.user, doc_type='preference_rule')
        self.assertEqual(retrieve(self.user, doc.title)['documents'][0], doc)
        self.assertNotIn(doc, retrieve(other, doc.title)['documents'])
        self.assertEqual(recommend_category(self.user, next_bill)['category_code'], 'food')
        self.upload([{**unresolved(1)[0], "交易订单号": "T18_FUTURE_PURCHASE"}])
        self.assertTrue(ClassificationJob.objects.latest('pk').items.filter(status='preference', bill__category='food').exists())
        self.completion.assert_called_once()


@override_settings(LLM_API_KEY='unit-test-credential', LLM_MODEL='qwen-plus')
class AsyncImportTests(TransactionTestCase):
    def test_post_returns_before_model_and_job_runs_to_completion(self):
        user = User.objects.create_user('t18-async')
        initialize_default_categories(user)
        self.client.force_login(user)
        entered, release, finished = Event(), Event(), Event()

        def blocked_reply(**kwargs):
            entered.set()
            release.wait(10)
            return sdk_reply(kwargs)

        def tracked_job(*args):
            try:
                return run_job(*args)
            finally:
                finished.set()

        with patch('ai_assistant.services.llm_client.OpenAI') as sdk, patch(
            'ai_assistant.services.batch_classification.run_job', side_effect=tracked_job,
        ):
            sdk.return_value.chat.completions.create.side_effect = blocked_reply
            try:
                result = self.client.post(reverse('bills:import_bill'), {'file': alipay_file(unresolved(1))})
                self.assertEqual(result.status_code, 200)
                self.assertTrue(entered.wait(4))
                self.assertEqual(ClassificationJob.objects.get(user=user).status, 'running')
                self.assertFalse(finished.is_set())
            finally:
                release.set()
                self.assertTrue(finished.wait(8))
        self.assertEqual(ClassificationJob.objects.get(user=user).status, 'completed')
