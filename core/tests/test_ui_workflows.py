from datetime import date, datetime
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from bills.models import BillRecord, ExpenseCategory
from budget.models import Budget


class UiWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.user = users.create_user('ui-workflow')
        cls.other = users.create_user('ui-workflow-other')
        cls.category = ExpenseCategory.objects.create(user=cls.user, code='ui_test', name='合成类目')

    def setUp(self):
        self.client.force_login(self.user)

    def bill(self, user=None, **overrides):
        fields = dict(user=user or self.user, bill_type='expense', category=self.category.code,
                      trade_time=datetime(2026, 12, 12, 23, 59, 59, 999999), amount=Decimal('87'),
                      counterparty='合成商户', description='合成测试账单', status='交易成功')
        return BillRecord.objects.create(**{**fields, **overrides})

    def test_empty_and_filtered_list_offer_different_next_actions(self):
        url = reverse('analytics:imported_bills')
        response = self.client.get(url)
        self.assertContains(response, '记第一笔')
        self.assertContains(response, reverse('bills:import_bill'))
        response = self.client.get(url, {'q': '不存在'})
        self.assertContains(response, '清除所有筛选条件')
        self.assertNotContains(response, '记第一笔')

    def test_bill_link_only_exposes_the_requested_visible_bill_of_current_user(self):
        url = reverse('analytics:imported_bills')
        own = self.bill()
        other = self.bill(user=self.other, description='他人的合成内容')
        deleted = self.bill(amount=Decimal('88'), is_deleted=True, description='软删除的合成内容')
        response = self.client.get(url, {'bill_id': own.pk})
        self.assertContains(response, f'id="bill-row-{own.pk}"')
        self.assertEqual(response.context['total_count'], 1)
        for pk in (other.pk, deleted.pk, 'invalid', '9' * 40):
            with self.subTest(pk=pk):
                response = self.client.get(url, {'bill_id': pk})
                self.assertContains(response, '没有找到匹配的账单记录')
                self.assertNotContains(response, '他人的合成内容')
                self.assertNotContains(response, '软删除的合成内容')

    def test_budget_warning_links_to_confirmed_expenses_for_its_category_and_dates(self):
        confirmed = self.bill()
        self.bill(amount=Decimal('11'), need_review=True)
        self.bill(amount=Decimal('12'), bill_type='neutral')
        self.bill(amount=Decimal('13'), is_deleted=True)
        self.bill(amount=Decimal('14'), trade_time=datetime(2026, 12, 13))
        budget = Budget.objects.create(user=self.user, category=self.category, name='合成预算', period='monthly',
                                       amount=100, start_date=date(2026, 12, 1), end_date=date(2026, 12, 12))
        response = self.client.get(reverse('budget:budget_detail', args=[budget.pk]))
        self.assertContains(response, '接近预算上限')
        self.assertNotContains(response, '进行中 - 正常')
        self.assertContains(response, '查看相关支出')
        url = '/analytics/imported-bills/?bill_type=expense&review=confirmed&category=ui_test&start_date=2026-12-01&end_date=2026-12-12'
        self.assertContains(response, url.replace('&', '&amp;'))
        parsed = urlsplit(url)
        result = self.client.get(parsed.path, parse_qs(parsed.query))
        self.assertEqual(list(result.context['page_obj'].object_list), [confirmed])

    def test_privacy_ui_links_to_both_downloads_and_the_existing_two_step_endpoint(self):
        self.bill()
        other = self.bill(user=self.other, description='他人的合成内容')
        page = self.client.get(reverse('profile'))
        for format_ in ('json', 'csv'):
            url = reverse('bills:privacy_export') + '?format=' + format_
            self.assertContains(page, url)
            response = self.client.get(url)
            self.assertIn('attachment', response['Content-Disposition'])
            self.assertContains(response, '合成测试账单')
            self.assertNotContains(response, other.description)
        endpoint = reverse('bills:privacy_delete')
        self.assertContains(page, f'action="{endpoint}"')
        prepared = self.client.post(endpoint, {'action': 'prepare'}).json()
        wrong = self.client.post(endpoint, {'action': 'confirm', 'confirmation_token': prepared['confirmation_token'],
                                            'confirm': '取消'})
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(BillRecord.objects.filter(user=self.user).count(), 1)
