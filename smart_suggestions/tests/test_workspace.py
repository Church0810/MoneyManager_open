from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from ai_assistant.services.llm_client import LLMUnavailable
from bills.models import BillRecord, ExpenseCategory, IncomeCategory
from budget.models import Budget
from smart_suggestions.models import Conversation, Suggestion, SuggestionFeedback
from smart_suggestions.services import workspace


@override_settings(LLM_API_KEY='')
class SuggestionWorkspaceTests(TestCase):
    today = date(2026, 12, 20)
    form = dict(question=workspace.PRESETS['checkup'][1], topic='checkup', time_range='custom',
                start_date='2026-11-01', end_date='2026-11-30')

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user('workspace_owner')
        cls.other = User.objects.create_user('workspace_other')
        cls.food = ExpenseCategory.objects.create(user=cls.owner, code='food', name='餐饮美食')
        ExpenseCategory.objects.create(user=cls.owner, code='transport', name='交通出行')
        ExpenseCategory.objects.create(user=cls.other, code='foreign_category', name='他人专用分类')
        IncomeCategory.objects.create(user=cls.owner, code='salary', name='工资收入')
        cls.income = cls.bill(cls.owner, '5200.30', 'income', 'salary')
        cls.expense = cls.bill(cls.owner, '920.10', 'expense', 'food')
        cls.transport = cls.bill(cls.owner, '20.20', 'expense', 'transport')
        cls.bill(cls.owner, '800.00', 'neutral', 'transfer')
        cls.bill(cls.owner, '700.00', 'expense', 'food', is_deleted=True)
        cls.bill(cls.owner, '600.00', 'expense', 'food', need_review=True)
        cls.foreign = cls.bill(cls.other, '555.55', 'expense', 'food')
        cls.bill(cls.owner, '400.00', 'expense', 'food', when=datetime(2026, 12, 1))
        cls.budget = Budget.objects.create(user=cls.owner, name='餐饮预算', category=cls.food,
                                           amount='1000.00', period='monthly', start_date='2026-11-01', end_date='2026-11-30')

    @staticmethod
    def bill(user, amount, kind, category, when=datetime(2026, 11, 30, 23, 59), **fields):
        return BillRecord.objects.create(user=user, amount=Decimal(amount), bill_type=kind, category=category,
                                         trade_time=when, record_type='manual', counterparty='合成账单', **fields)

    def setUp(self):
        self.client.force_login(self.owner)
        self.url = reverse('smart_suggestions:suggestion_list')
        patcher = patch('smart_suggestions.services.workspace.local_today', return_value=self.today)
        patcher.start()
        self.addCleanup(patcher.stop)

    def generate(self, **kwargs):
        response = self.client.post(self.url, dict(self.form, **kwargs))
        self.assertEqual(response.status_code, 302)
        return Suggestion.objects.filter(user=self.owner, source='workspace').latest('pk'), response.url

    @patch('ai_assistant.services.llm_client.chat_json')
    def test_home_does_not_generate_or_call_model(self, chat):
        self.assertContains(self.client.get(self.url), '还没有分析结果')
        self.assertFalse(Conversation.objects.exists())
        chat.assert_not_called()

    @override_settings(LLM_API_KEY='synthetic-for-test')
    @patch('ai_assistant.services.llm_client.chat_json')
    def test_largest_expense_shortcut_and_question_show_the_same_bill(self, chat):
        label, question = workspace.PRESETS[workspace.MAX_EXPENSE]
        self.assertContains(self.client.get(self.url), 'data-topic="max_expense"')
        self.assertContains(self.client.get(self.url), label)
        self.bill(self.owner, '200.00', 'expense', 'transport', when=datetime(2026, 12, 2))
        first, url = self.generate(topic=workspace.MAX_EXPENSE, question=question)
        typed, _ = self.generate(topic='', question='这个月支出最大金额是多少', expense_category='transport')
        self.assertEqual(first.query_snapshot, typed.query_snapshot)
        self.assertEqual(typed.time_range, 'this_month')
        self.assertEqual(typed.expense_categories, [])
        self.assertEqual(first.related_bill_ids, typed.related_bill_ids)
        pages = self.client.get(url.split('#')[0])
        self.assertContains(pages, '2026-12-01 至 2026-12-20')
        self.assertContains(pages, '<dd>¥400.00</dd>', html=True)
        self.assertContains(pages, '<dd>2026-12-01</dd>', html=True)
        self.assertContains(pages, '<dd>餐饮美食</dd>', html=True)
        self.assertNotContains(pages, '本期支出')
        source = reverse('smart_suggestions:workspace_records', args=[first.pk])
        self.assertContains(pages, f'href="{source}"')
        bill, = first.related_bill_ids
        self.assertEqual([entry.pk for entry, _ in self.client.get(source).context['records']], [bill])
        BillRecord.objects.filter(pk=bill).update(is_deleted=True)
        self.assertContains(self.client.get(source), '没有可显示的账单')
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(source).status_code, 404)
        chat.assert_not_called()

    def test_largest_expense_excludes_ineligible_bills_and_breaks_ties(self):
        when = datetime(2026, 12, 5)
        for user, amount, kind, fields in (
            (self.other, '9999', 'expense', {}),
            (self.owner, '9998', 'income', {}),
            (self.owner, '9997', 'neutral', {}),
            (self.owner, '9996', 'expense', {'is_deleted': True}),
            (self.owner, '9995', 'expense', {'need_review': True}),
        ):
            self.bill(user, amount, kind, 'food', when=when, **fields)
        self.bill(self.owner, '9994', 'expense', 'food', when=datetime(2026, 12, 21))
        self.bill(self.owner, '400', 'expense', 'transport', when=when)
        newest = self.bill(self.owner, '400', 'expense', 'food', when=when)
        self.bill(self.owner, '400', 'expense', 'food', when=datetime(2026, 12, 3))
        report, _ = self.generate(topic='', question='本月最大的一笔支出是多少？')
        self.assertEqual(report.related_bill_ids, [newest.pk])

    @override_settings(LLM_API_KEY='synthetic-for-test')
    @patch('ai_assistant.services.llm_client.chat_json')
    def test_largest_expense_empty_state_does_not_call_model(self, chat):
        BillRecord.objects.filter(user=self.owner, trade_time__month=12).update(is_deleted=True)
        report, url = self.generate(topic='', question='本月最高单笔支出多少？')
        page = self.client.get(url.split('#')[0])
        self.assertContains(page, '本月暂无支出记录。')
        self.assertNotContains(page, '查看原账单')
        self.assertEqual(report.related_bill_ids, [])
        chat.assert_not_called()

    def test_largest_expense_does_not_replace_other_topics(self):
        self.assertEqual(workspace.topic_for('本月支出总额是多少？', ''), 'checkup')
        self.assertEqual(workspace.topic_for('本月累计支出最多的类目', ''), workspace.RANKING)
        self.assertEqual(workspace.topic_for('本月预算还剩多少？', ''), 'budget')
        self.assertEqual(workspace.topic_for('本月有异常支出吗？', ''), 'anomaly')

    def test_decimal_scope_budget_and_missing_key(self):
        report, url = self.generate(expense_category='food', budget_period='monthly')
        self.assertEqual(set(report.related_bill_ids), {self.income.pk, self.expense.pk})
        snap = report.query_snapshot
        self.assertEqual((snap['income'], snap['expense'], snap['balance'], snap['count']),
                         ('¥5,200.30', '¥920.10', '¥4,280.20', 2))
        self.assertEqual(snap['findings'][0]['bar'], 92)
        page = self.client.get(url.split('#')[0])
        self.assertContains(page, 'AI 解读暂不可用')
        self.assertContains(page, reverse('budget:budget_detail', args=[self.budget.pk]))
        self.assertContains(page, '餐饮预算已用 92.0%')
        self.assertNotContains(page, '他人专用分类')

    @override_settings(LLM_API_KEY='synthetic-for-test')
    @patch('ai_assistant.services.llm_client.chat_json')
    def test_expense_ranking_uses_all_confirmed_expense_categories(self, chat):
        report, url = self.generate(topic='', question='上月哪个类目花得最多？',
                                    time_range='today', expense_category='transport')
        snap = report.query_snapshot
        self.assertEqual((snap['topic'], snap['start'], snap['end'], snap['amount'], snap['count']),
                         (workspace.RANKING, '2026-11-01', '2026-11-30', '¥940.30', 2))
        self.assertEqual([row['title'] for row in snap['findings']], ['1. 餐饮美食', '2. 交通出行'])
        self.assertEqual(set(report.related_bill_ids), {self.expense.pk, self.transport.pk})
        page = self.client.get(url.split('#')[0])
        self.assertContains(page, '本期花费最多的类目：餐饮美食。')
        self.assertContains(page, '¥920.10 · 1 笔')
        self.assertContains(page, '查看关联账单（2 笔）')
        chat.assert_not_called()

    @override_settings(LLM_API_KEY='synthetic-for-test')
    @patch('ai_assistant.services.llm_client.chat_json')
    def test_category_question_resolves_aliases_and_owner_names(self, chat):
        report, url = self.generate(topic='', question='上月餐饮支出多少？',
                                    time_range='today', expense_category='transport')
        self.assertEqual(report.related_bill_ids, [self.expense.pk])
        self.assertIn('餐饮美食本期共支出 ¥920.10，共 1 笔。', report.content)
        self.assertContains(self.client.get(url.split('#')[0]), '餐饮美食本期共支出 ¥920.10，共 1 笔。')
        ExpenseCategory.objects.create(user=self.owner, code='pets', name='宠物用品')
        pet = self.bill(self.owner, '65.50', 'expense', 'pets', when=datetime(2026, 12, 3))
        report, _ = self.generate(topic='', question='本月宠物用品类支出多少？')
        self.assertEqual(report.related_bill_ids, [pet.pk])
        self.assertContains(self.client.post(self.url, dict(self.form, topic='',
                            question='上月他人专用分类支出多少？')), '仅可查询本人记录', status_code=400)
        chat.assert_not_called()

    @override_settings(LLM_API_KEY='synthetic-for-test')
    @patch('ai_assistant.services.llm_client.chat_json')
    def test_month_comparison_matches_days_and_links_both_periods(self, chat):
        prior = self.bill(self.owner, '100.00', 'expense', 'food', when=datetime(2026, 11, 20))
        current = BillRecord.objects.get(user=self.owner, trade_time__month=12)
        report, url = self.generate(topic='', question='本月支出比上月多吗？')
        snap = report.query_snapshot
        self.assertEqual((snap['start'], snap['end'], snap['prior_start'], snap['prior_end']),
                         ('2026-12-01', '2026-12-20', '2026-11-01', '2026-11-20'))
        self.assertEqual((snap['amount'], snap['prior_amount'], snap['rate']), ('¥400.00', '¥100.00', '300.0%'))
        self.assertContains(self.client.get(url.split('#')[0]), '本期比上期多支出 ¥300.00。')
        report.related_bill_ids.extend([self.expense.pk, self.foreign.pk])
        report.save(update_fields=['related_bill_ids'])
        source = reverse('smart_suggestions:workspace_records', args=[report.pk])
        response = self.client.get(source)
        self.assertContains(response, '上期 2026-11-01 至 2026-11-20')
        self.assertEqual({bill.pk for bill, _ in response.context['records']}, {current.pk, prior.pk})
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(source).status_code, 404)
        chat.assert_not_called()

    def test_month_comparison_caps_prior_period_to_a_shorter_month(self):
        self.assertEqual(workspace.prior_expense_period('this_month', date(2026, 3, 1), date(2026, 3, 30)),
                         (date(2026, 2, 1), date(2026, 2, 28)))

    def test_custom_comparison_uses_equal_length_period_and_handles_zero_base(self):
        report, url = self.generate(topic='', question='这段时间支出比上期多吗？',
                                    start_date='2026-12-01', end_date='2026-12-01', expense_category='food')
        snap = report.query_snapshot
        self.assertEqual((snap['prior_start'], snap['prior_end'], snap['prior_amount']),
                         ('2026-11-30', '2026-11-30', '¥920.10'))
        self.assertContains(self.client.get(url.split('#')[0]), '本期比上期少支出 ¥520.10。')
        report, url = self.generate(topic='', question='本月支出比上月多吗？', expense_category='food')
        self.assertEqual(report.query_snapshot['rate'], '')
        self.assertContains(self.client.get(url.split('#')[0]), '上期支出为 ¥0.00，不计算变化百分比。')

    def test_expense_answers_explain_empty_periods(self):
        for question, message in (('今天哪个类目花得最多？', '所选范围没有符合口径的支出记录。'),
                                  ('今天餐饮支出多少？', '所选范围没有符合口径的支出记录。'),
                                  ('今天支出比上期多吗？', '本期与上期都没有符合口径的支出记录。')):
            with self.subTest(question=question):
                report, url = self.generate(topic='', question=question)
                self.assertEqual(report.related_bill_ids, [])
                page = self.client.get(url.split('#')[0])
                self.assertContains(page, message)
                self.assertNotContains(page, '查看关联账单')

    def test_history_keeps_snapshot_and_provenance_rechecks_current_rows(self):
        report, url = self.generate()
        BillRecord.objects.filter(pk=self.expense.pk).update(is_deleted=True)
        # An inconsistent saved ID cannot expose another user's record.
        report.related_bill_ids.append(self.foreign.pk)
        report.save(update_fields=['related_bill_ids'])
        self.assertContains(self.client.get(url.split('#')[0]), '¥940.30')
        records = self.client.get(reverse('smart_suggestions:workspace_records', args=[report.pk]))
        self.assertContains(records, '当前显示 2 / 3 笔')
        self.assertNotContains(records, '555.55')
        self.assertEqual({bill.pk for bill, _ in records.context['records']}, {self.income.pk, self.transport.pk})
        _, new_url = self.generate()
        self.assertNotEqual(url, new_url)
        self.assertContains(self.client.get(new_url.split('#')[0]), '¥20.20')

    def test_legacy_content_is_escaped_and_no_facts_are_fabricated(self):
        conv = Conversation.objects.create(user=self.owner, title='<img src=x>')
        Suggestion.objects.create(user=self.owner, conversation=conv, suggestion_type='other', content='<script>example</script>')
        result = self.client.get(self.url, {'conv_id': conv.pk})
        self.assertContains(result, '未保存本版统计快照')
        self.assertContains(result, '&lt;script&gt;example&lt;/script&gt;')
        self.assertNotContains(result, '<script>example</script>')
        history = self.client.get(reverse('smart_suggestions:history_list'))
        self.assertContains(history, '&lt;img src=x&gt;')
        self.assertNotContains(history, '<img src=x>')

    def test_foreign_history_provenance_feedback_and_manage_are_denied(self):
        report, _ = self.generate()
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url, {'conv_id': report.conversation_id}).status_code, 404)
        self.assertEqual(self.client.get(reverse('smart_suggestions:workspace_records', args=[report.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('smart_suggestions:conversation_manage', args=[report.conversation_id]),
                                          {'action': 'delete'}, content_type='application/json').status_code, 404)
        self.assertEqual(self.client.post(reverse('smart_suggestions:submit_feedback'),
                                          {'suggestion_id': report.pk, 'feedback_type': 'useful'}, content_type='application/json').status_code, 404)
        self.assertTrue(Suggestion.objects.filter(pk=report.pk).exists())

    @patch('ai_assistant.services.llm_client.chat_json')
    def test_invalid_scope_and_investment_question_do_not_create_report(self, chat):
        invalid = self.client.post(self.url, dict(self.form, expense_category='foreign_category'))
        self.assertContains(invalid, '请选择有效的分类或预算周期', status_code=400)
        self.assertContains(self.client.post(self.url, dict(self.form, question='推荐投资哪只股票')),
                            '不提供投资或理财建议', status_code=400)
        self.assertEqual(self.client.post(self.url, dict(self.form, start_date='2026-11-31')).status_code, 400)
        self.assertFalse(Conversation.objects.exists())
        chat.assert_not_called()

    @override_settings(LLM_API_KEY='synthetic-for-test')
    @patch('ai_assistant.services.llm_client.chat_json')
    def test_model_gets_only_focus_options_and_error_preserves_fact(self, chat):
        chat.side_effect = [{'focus': 'budget'}, LLMUnavailable('synthetic provider detail')]
        report, url = self.generate(question='请帮我看收支：这里是私有输入')
        self.assertEqual(report.query_snapshot['explanation'], workspace.FOCUS['budget'])
        prompt, schema = chat.call_args.args
        self.assertNotIn('私有输入', prompt)
        self.assertNotIn('920', prompt)
        self.assertEqual(set(schema['properties']['focus']['enum']), {'budget', 'balance'})
        _, url = self.generate()
        page = self.client.get(url.split('#')[0])
        self.assertContains(page, '¥940.30')
        self.assertContains(page, 'AI 解读暂不可用')
        self.assertNotContains(page, 'synthetic provider detail')

    @override_settings(LLM_API_KEY='synthetic-for-test')
    @patch('ai_assistant.services.llm_client.chat_json')
    def test_no_data_is_explicit_and_does_not_call_model(self, chat):
        report, url = self.generate(start_date='2026-10-01', end_date='2026-10-31')
        self.assertContains(self.client.get(url.split('#')[0]), '没有符合口径的收支账单')
        self.assertEqual(report.related_bill_ids, [])
        chat.assert_not_called()

    def test_anomaly_uses_prior_three_months_and_reports_lack_of_baseline(self):
        for month in (8, 9, 10):
            self.bill(self.owner, '400.00', 'expense', 'food', when=datetime(2026, month, 12))
        report, _ = self.generate(question=workspace.PRESETS['anomaly'][1], topic='anomaly')
        finding, = report.query_snapshot['findings']
        self.assertEqual(finding['kind'], 'anomaly')
        self.assertIn('¥400.00', finding['evidence'])
        self.assertIn('2.30 倍', finding['evidence'])
        self.assertIn('部分支出类目缺少可比较的历史数据', ' '.join(report.query_snapshot['notes']))

    def test_manage_and_feedback_preserve_owner_workflow_and_csrf(self):
        report, _ = self.generate()
        manage = reverse('smart_suggestions:conversation_manage', args=[report.conversation_id])
        feedback = reverse('smart_suggestions:submit_feedback')
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        self.assertEqual(client.post(manage, {'action': 'delete'}, content_type='application/json').status_code, 403)
        csrf = client.get(self.url).cookies['csrftoken'].value
        payload = dict(content_type='application/json', HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(client.post(manage, {'action': 'edit', 'title': '我的报告'}, **payload).status_code, 200)
        self.assertEqual(client.post(feedback, {'suggestion_id': report.pk, 'feedback_type': 'not_useful',
                                               'comment': '需要进一步说明', 'failure_reason': '表达问题'}, **payload).status_code, 200)
        self.assertEqual(SuggestionFeedback.objects.get(suggestion=report).failure_reason, '表达问题')
        self.assertEqual(client.post(manage, {'action': 'delete'}, **payload).status_code, 200)
        self.assertFalse(Suggestion.objects.filter(pk=report.pk).exists())


    @patch('ai_assistant.services.llm_client.chat_json')
    def test_income_and_max_question_dates_override_page_filters(self, chat):
        report, url = self.generate(question='我上月一共收入多少？', time_range='today')
        self.assertEqual(report.query_snapshot['topic'], workspace.INCOME)
        self.assertEqual(report.related_bill_ids, [self.income.pk])
        self.assertContains(self.client.get(url.split('#')[0]), '本期收入 ¥5,200.30，共 1 笔。')
        report, _ = self.generate(question='2026-11-01 到 2026-11-30 最大一笔支出是多少？', time_range='today')
        self.assertEqual(report.related_bill_ids, [self.expense.pk])
        self.assertEqual(report.query_snapshot['start'], '2026-11-01')
        chat.assert_not_called()

    def evidence(self, report, **params):
        return self.client.get(reverse('smart_suggestions:workspace_records', args=[report.pk]), params)

    def test_rank_panel_category_switch_revalidates_status_and_ownership(self):
        report, url = self.generate(question='上月哪个类目花得最多？')
        self.assertEqual(report.query_snapshot['top']['share'], '97.9%')
        page = self.client.get(url.split('#')[0])
        self.assertContains(page, 'id="sw-evidence"')
        self.assertContains(page, 'scope=finding-1')
        food = self.evidence(report, panel=1, scope='finding-1')
        self.assertContains(food, 'data-evidence-fragment')
        self.assertEqual([bill.pk for bill, _ in food.context['records']], [self.expense.pk])
        travel = self.evidence(report, panel=1, scope='finding-2')
        self.assertEqual([bill.pk for bill, _ in travel.context['records']], [self.transport.pk])
        self.assertEqual(self.evidence(report, panel=1, scope='finding-99').status_code, 404)
        BillRecord.objects.filter(pk=self.expense.pk).update(trade_time=datetime(2026, 12, 2))
        self.assertContains(self.evidence(report, panel=1, scope='finding-1'), '没有可显示的账单')
        self.client.force_login(self.other)
        self.assertEqual(self.evidence(report, panel=1, scope='finding-2').status_code, 404)

    def test_comparison_panel_switches_between_the_exact_windows(self):
        prior = self.bill(self.owner, '100.00', 'expense', 'food', when=datetime(2026, 11, 20))
        report, _ = self.generate(question='本月支出比上月多吗？', expense_category='food')
        current_panel = self.evidence(report, scope='current', panel=1)
        prior_panel = self.evidence(report, scope='previous', panel=1)
        self.assertEqual([bill.amount for bill, _ in current_panel.context['records']], [Decimal('400.00')])
        self.assertEqual([bill.pk for bill, _ in prior_panel.context['records']], [prior.pk])
        self.assertContains(prior_panel, '2026-11-01 至 2026-11-20')

    def test_budget_balance_uses_own_period_and_never_uses_income_or_another_budget(self):
        other_budget = ExpenseCategory.objects.get(user=self.other, code='foreign_category')
        Budget.objects.create(user=self.other, name='别人的独立预算', category=other_budget, amount=999,
                              period='monthly', start_date='2026-11-01', end_date='2026-11-30')
        prior = self.bill(self.owner, '15.00', 'expense', 'food', when=datetime(2026, 11, 3))
        report, url = self.generate(question='餐饮预算还剩多少？', start_date='2026-11-28')
        self.assertContains(self.client.get(url.split('#')[0]), '预算剩余额度：¥64.90')
        self.assertEqual(set(report.related_bill_ids), {self.expense.pk, prior.pk})
        source = self.evidence(report, scope='finding-1', panel=1)
        self.assertContains(source, '2026-11-01 至 2026-11-30')
        self.assertEqual({bill.pk for bill, _ in source.context['records']}, {self.expense.pk, prior.pk})
        self.assertNotContains(source, '别人的独立预算')
        self.assertContains(self.evidence(report, scope='finding-1'), '餐饮预算')

    def test_followups_keep_context_and_new_question_does_not_inherit(self):
        report, _ = self.generate(question='本月哪个类目花得最多？')
        for action, topic, bounds in (
            ('food', workspace.CATEGORY, ('2026-12-01', '2026-12-20')),
            ('last_month', workspace.RANKING, ('2026-11-01', '2026-11-30')),
            ('compare', workspace.COMPARISON, ('2026-12-01', '2026-12-20')),
        ):
            response = self.client.post(self.url, dict(report_action=action, report_id=report.pk))
            self.assertEqual(response.status_code, 302)
            after = report.conversation.suggestions.latest('pk')
            snap = after.query_snapshot
            self.assertEqual((snap['topic'], snap['start'], snap['end']), (topic, *bounds))
            if action == 'compare':
                self.assertEqual(snap['prior_end'], '2026-11-20')
        followup = report.conversation.suggestions.latest('pk')
        self.assertContains(self.client.get(response.url.split('#')[0]), '和上月同期比')
        income, _ = self.generate(question='上月收入多少？')
        self.assertNotEqual(income.conversation_id, followup.conversation_id)
        self.assertEqual(income.related_bill_ids, [self.income.pk])
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(self.url, dict(report_action='refresh', report_id=report.pk)).status_code, 404)

    def test_history_detects_amount_edits_then_recomputes_original_dates(self):
        report, url = self.generate(question='这个月餐饮花了多少？')
        target_id, = report.related_bill_ids
        BillRecord.objects.filter(pk=target_id).update(amount=Decimal('250.00'))
        self.assertContains(self.evidence(report, panel=1), '历史数字和当前明细可能不同')
        self.assertContains(self.client.get(url.split('#')[0]), '¥400.00')
        with patch('smart_suggestions.views.local_today', return_value=date(2027, 1, 15)):
            response = self.client.post(self.url, dict(report_action='refresh', report_id=report.pk))
        self.assertEqual(response.status_code, 302)
        after = Suggestion.objects.latest('pk')
        self.assertEqual((after.query_snapshot['start'], after.query_snapshot['end']), ('2026-12-01', '2026-12-20'))
        self.assertEqual(after.query_snapshot['amount'], '¥250.00')
        report.refresh_from_db()
        self.assertEqual(report.query_snapshot['amount'], '¥400.00')

    @override_settings(LLM_API_KEY='synthetic-for-test')
    @patch('ai_assistant.services.llm_client.chat_json')
    def test_model_supplies_only_an_allowed_intent_and_interpretation(self, chat):
        chat.return_value = {'intent': workspace.MAX_EXPENSE, 'explanation': 'scope'}
        report, url = self.generate(question='上月最贵的消费是啥？私密文本不要发出去。')
        self.assertEqual(report.related_bill_ids, [self.expense.pk])
        self.assertContains(self.client.get(url.split('#')[0]), '可以打开依据核对')
        prompt, schema = chat.call_args.args
        self.assertNotIn('私密文本', prompt)
        self.assertNotIn('不要发出去', prompt)
        self.assertNotIn('920', prompt)
        self.assertTrue(set(schema['properties']) <= {'intent', 'explanation'})
        chat.side_effect = LLMUnavailable('provider detail')
        response = self.client.post(self.url, dict(self.form, question='上月最贵的消费是啥？'))
        self.assertContains(response, '千问暂不可用', status_code=400)
        self.assertNotContains(response, 'provider detail', status_code=400)
        chat.reset_mock()
        self.generate(question='上月收入多少？')
        chat.assert_not_called()

    @override_settings(LLM_API_KEY='synthetic-for-test')
    @patch('ai_assistant.services.llm_client.chat_json')
    def test_additional_filters_are_not_ignored_by_rules_or_model(self, chat):
        for question in ('上月超过100的支出一共多少？', '这段时间除了一笔退款之外的收支怎么样？',
                         '2026年12月超过一百元的消费有几笔？'):
            with self.subTest(question=question):
                response = self.client.post(self.url, dict(self.form, question=question))
                self.assertContains(response, '暂不支持问题中的额外筛选条件', status_code=400)
        chat.assert_not_called()
        self.assertFalse(Suggestion.objects.filter(user=self.owner, source='workspace').exists())

    @patch('ai_assistant.services.llm_client.chat_json')
    def test_clarification_unsupported_and_empty_data_are_distinct(self, chat):
        for question, text in (('多少？', '条件不清楚'), ('今年花了多少？', '无法确定问题中的日期'),
                               ('北京有什么好玩的？', '当前不支持'), ('请查同事的账单', '仅可查询本人')):
            self.assertContains(self.client.post(self.url, dict(self.form, question=question)), text, status_code=400)
        _, url = self.generate(question='今天收入多少？')
        self.assertContains(self.client.get(url.split('#')[0]), '没有符合口径的收入记录')
        chat.assert_not_called()
