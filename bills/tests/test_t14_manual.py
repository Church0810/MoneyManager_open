import hashlib
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from bills.models import BillRecord
from bills.selectors import expense_qs
from bills.services.default_categories import initialize_default_categories
from bills.tests.test_t13_importer import alipay_file


@override_settings(LLM_API_KEY='')
class T14ManualTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user('manual14');initialize_default_categories(self.user)
        self.client.force_login(self.user)
        self.now=timezone.now().replace(microsecond=0)
        self.sdk_patch=patch('ai_assistant.services.llm_client.OpenAI')
        self.sdk=self.sdk_patch.start();self.addCleanup(self.sdk_patch.stop)

    def entry(self,**extra):
        data=dict(amount='38.00',bill_type='expense',category='food',trade_time=self.now.isoformat(),description='和同事吃饭')
        return self.client.post(reverse('bills:manual_entry'),{**data,**extra})

    def edit(self,bill,**extra):
        return self.client.post(reverse('analytics:api_edit_transaction'),json.dumps({'id':bill.pk, 'version':bill.version, **extra}),content_type='application/json')

    def test_ac_02_1_valid_exact_fields_list_order_and_no_sdk(self):
        self.assertEqual(self.entry().status_code,302)
        bill=BillRecord.objects.get(user=self.user,is_deleted=False)
        self.assertEqual((bill.record_type,bill.amount,bill.category,bill.description),('manual',Decimal('38'),'food','和同事吃饭'))
        self.assertEqual(bill.trade_time,self.now)
        response=self.client.get(reverse('analytics:api_transactions'))
        self.assertEqual(response.json()['transactions'][0]['id'],bill.pk)
        self.sdk.assert_not_called()

    def test_t16d_same_time_and_amount_different_categories(self):
        self.assertEqual(self.entry().status_code, 302)
        self.assertEqual(self.entry(category='shopping').status_code, 302)
        bills = BillRecord.objects.filter(user=self.user, is_deleted=False)
        self.assertCountEqual(bills.values_list('category', flat=True), ['food', 'shopping'])

    def test_t16d_same_note_different_product_descriptions(self):
        self.assertEqual(self.entry(product_desc='午饭').status_code, 302)
        self.assertEqual(self.entry(product_desc='奶茶').status_code, 302)
        bills = BillRecord.objects.filter(user=self.user, is_deleted=False)
        self.assertCountEqual(bills.values_list('product_desc', flat=True), ['午饭', '奶茶'])

    def test_t16d_same_details_require_explicit_override(self):
        self.assertEqual(self.entry(product_desc='午饭').status_code, 302)
        response = self.entry(amount='38', product_desc='午饭')
        self.assertContains(response, '疑似重复账单')
        self.assertContains(response, '交易时间、金额、交易对方、收支类型、交易分类、商品说明和备注')
        self.assertContains(response, '确认这是一笔新记账')
        self.assertContains(response, 'data-submitted="food"')
        self.assertContains(response, '>午饭</textarea>')
        self.assertEqual(BillRecord.objects.filter(user=self.user, is_deleted=False).count(), 1)

    def test_t16d_confirming_a_new_bill_uses_a_fresh_hash(self):
        self.assertEqual(self.entry().status_code, 302)
        self.assertContains(self.entry(), '疑似重复账单')
        for _ in range(2):
            self.assertEqual(self.entry(confirm_new_bill='1').status_code, 302)
        bills = BillRecord.objects.filter(user=self.user, is_deleted=False)
        self.assertEqual(bills.count(), 3)
        self.assertEqual(len(set(bills.values_list('data_hash', flat=True))), 3)
        self.assertCountEqual(bills.values_list('description', flat=True), ['和同事吃饭'] * 3)

    def test_t16d_legacy_manual_bill_still_matches_exact_resubmission(self):
        legacy_hash = hashlib.sha256(f'{self.user.pk}-{self.now}-38.00-'.encode()).hexdigest()
        BillRecord.objects.create(
            user=self.user, record_type='manual', source_platform='manual',
            trade_time=self.now, bill_type='expense', amount=Decimal('38.00'),
            category='food', description='和同事吃饭', data_hash=legacy_hash,
        )
        self.assertContains(self.entry(), '疑似重复账单')
        self.assertEqual(self.entry(description='另一笔').status_code, 302)
        self.assertEqual(BillRecord.objects.filter(user=self.user, is_deleted=False).count(), 2)

    def test_t16d_soft_deleted_hash_collision_does_not_restore_the_bill(self):
        self.assertEqual(self.entry().status_code, 302)
        bill = BillRecord.objects.get(user=self.user, is_deleted=False)
        bill.is_deleted = True
        bill.save(update_fields=['is_deleted'])
        self.assertContains(self.entry(), '疑似重复账单')
        self.assertEqual(self.entry(confirm_new_bill='1').status_code, 302)
        bill.refresh_from_db()
        self.assertTrue(bill.is_deleted)
        self.assertEqual(BillRecord.objects.filter(user=self.user, is_deleted=False).count(), 1)

    def test_ac_02_2_invalid_amounts_no_write(self):
        for value in ('','abc','0','-5','NaN','Infinity','1.001'):
            response=self.entry(amount=value)
            self.assertContains(response,'请输入有效金额')
        self.assertEqual(BillRecord.objects.count(),0)
        self.sdk.assert_not_called()

    def test_ac_02_3_type_category_foreign_and_injection_rejected(self):
        for kind,category in [('expense','salary'),('income','food'),('neutral','food'),('evil','food'),('expense',"food' OR 1=1")]:
            self.entry(bill_type=kind,category=category)
        self.assertEqual(BillRecord.objects.count(),0)

    def test_ac_02_4_yesterday_valid_tomorrow_invalid(self):
        self.entry(trade_time=(self.now-timedelta(days=1)).isoformat())
        response=self.entry(trade_time=(self.now+timedelta(days=1)).isoformat())
        self.assertContains(response,'只允许当天及历史日期')
        self.assertEqual(BillRecord.objects.count(),1)

    def test_ac_02_5_edit_revalidation_report_and_budget_current(self):
        self.entry();bill=BillRecord.objects.get(user=self.user)
        for data in ({'amount':'-1'},{'bill_type':'income'},{'trade_time':(self.now+timedelta(days=1)).isoformat()}):
            self.assertEqual(self.edit(bill,**data).status_code,422)
            bill.refresh_from_db();self.assertEqual(bill.amount,38)
        self.assertEqual(self.edit(bill,amount='52.00').status_code,200)
        self.assertEqual(expense_qs(self.user).get().amount,52)
        response=self.client.get(reverse('analytics:dashboard'))
        self.assertEqual(Decimal(str(response.context['month_expense'])),52)

    def test_ac_02_6_cancel_no_request_confirm_soft_delete_and_repeat_404(self):
        self.entry();bill=BillRecord.objects.get(user=self.user)
        page=self.client.get(reverse('analytics:imported_bills'))
        self.assertContains(page,'QConfirm.show')
        self.assertContains(page,'if (confirmed)')
        self.assertFalse(BillRecord.objects.get(pk=bill.pk).is_deleted) # cancel sends no request
        url=reverse('bills:delete_bill',args=[bill.pk])
        self.assertTrue(self.client.post(url).json()['success'])
        bill.refresh_from_db();self.assertTrue(bill.is_deleted)
        self.assertEqual(BillRecord.objects.count(),1)
        self.assertEqual(expense_qs(self.user).count(),0)
        self.assertEqual(self.client.post(url).status_code,404)
        self.assertEqual(self.client.get(reverse('analytics:api_transactions'),{'id':bill.pk}).status_code,404)

    def test_ac_02_7_combined_filter_independent_sql_and_soft_batch(self):
        self.entry();self.entry(counterparty='another',category='shopping')
        params=dict(start_date=str(self.now.date()),end_date=str(self.now.date()),category='food',bill_type='expense',source='manual')
        response=self.client.get(reverse('analytics:imported_bills'),params)
        with connection.cursor() as cursor:
            cursor.execute('SELECT id FROM bills_billrecord WHERE user_id=%s AND is_deleted=0 AND category=%s AND bill_type=%s AND source_platform=%s',
                           [self.user.pk,'food','expense','manual'])
            expected=[row[0] for row in cursor.fetchall()]
        self.assertEqual([b.pk for b in response.context['page_obj']],expected)
        self.client.post(reverse('bills:batch_delete_bills'),json.dumps({'bill_ids':expected}),content_type='application/json')
        self.assertTrue(BillRecord.objects.get(pk=expected[0]).is_deleted)
        self.assertEqual(BillRecord.objects.count(),2)

    def test_nfr08_all_core_flows_empty_key_and_zero_sdk(self):
        self.entry()
        response=self.client.post(reverse('bills:import_bill'),{'file':alipay_file([{}])})
        self.assertContains(response,'新增 1')
        for route in ('bills:manual_entry','bills:import_bill','analytics:imported_bills','analytics:dashboard','analytics:overview','budget:budget_list','budget:budget_tracking'):
            self.assertEqual(self.client.get(reverse(route)).status_code,200)
        self.sdk.assert_not_called()
