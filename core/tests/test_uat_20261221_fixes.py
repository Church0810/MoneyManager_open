import io
import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from bills.models import BillRecord, ExpenseCategory
from bills.services.default_categories import initialize_default_categories
from bills.tests.test_t13_importer import alipay_file
from budget.models import Budget


class UATFixTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('uat-fix')
        initialize_default_categories(self.user)
        self.client.force_login(self.user)
        self.import_url = reverse('bills:import_bill')
        self.delete_url = reverse('bills:delete_import_batch')

    def delete(self, data):
        return self.client.post(self.delete_url, json.dumps(data), content_type='application/json')

    def manual(self, amount='12.00', **fields):
        data = dict(user=self.user, record_type='manual', source_platform='manual',
                    category='food', bill_type='expense', amount=Decimal(amount),
                    trade_time=datetime.combine(date.today(), time(18)), status='交易成功')
        data.update(fields)
        return BillRecord.objects.create(**data)

    def upload(self, prefix, size):
        response = self.client.post(self.import_url, {'file': alipay_file([
            {'交易订单号': f'{prefix}_{i}_SYNTHETIC'} for i in range(size)
        ])})
        self.assertEqual(response.context['report']['success_count'], size)
        ids = set(BillRecord.objects.filter(alipay_transaction_id__startswith=prefix)
                  .values_list('import_batch', flat=True))
        self.assertEqual(len(ids), 1)
        return ids.pop()

    def test_b01_two_same_minute_batches_are_separate_and_delete_is_exact(self):
        first = self.upload('FIRST_TEST', 2)
        second = self.upload('SECOND_TEST', 1)
        self.assertRegex(first, r'^[a-f0-9]{32}$')
        self.assertNotEqual(first, second)
        BillRecord.objects.update(created_at=datetime(2026, 12, 20, 12, 34, 56, 123456))
        history = self.client.get(self.import_url)
        self.assertEqual({r['import_batch']: r['total_records'] for r in history.context['recent_imports']},
                         {first: 2, second: 1})
        self.assertContains(history, f'data-import-batch="{second}"')
        self.assertEqual(self.delete({'import_batch': first}).json()['deleted_count'], 2)
        self.assertEqual(list(BillRecord.objects.filter(is_deleted=False).values_list('import_batch', flat=True)), [second])
        self.assertEqual(self.delete({'import_batch': first}).json()['deleted_count'], 0)

    def test_b01_legacy_batch_stays_visible_and_old_delete_never_mutates(self):
        batch = self.upload('LEGACY_TEST', 2)
        BillRecord.objects.filter(import_batch=batch).update(
            import_batch='', created_at=datetime(2026, 12, 20, 12, 34, 56, 123456))
        history = self.client.get(self.import_url)
        self.assertEqual(history.context['recent_imports'][0]['total_records'], 2)
        self.assertContains(history, '旧批次不支持整批删除，请到账单列表单笔删除')
        self.assertEqual(self.delete({'import_batch': ''}).status_code, 400)
        self.assertEqual(self.delete({'import_time': '2026-12-20 12:34:56',
                                      'type': '文件导入', 'platform': 'alipay'}).status_code, 400)
        self.assertEqual(BillRecord.objects.filter(is_deleted=False).count(), 2)

    def test_b03_delete_manual_id_with_microseconds_and_zero_notice(self):
        bill = self.manual()
        BillRecord.objects.filter(pk=bill.pk).update(created_at=datetime(2026, 12, 20, 12, 34, 56, 123456))
        self.assertContains(self.client.get(self.import_url), f'data-bill-id="{bill.pk}"')
        self.assertEqual(self.delete({'bill_id': str(bill.pk)}).json()['deleted_count'], 1)
        self.assertEqual(self.delete({'bill_id': str(bill.pk)}).json()['deleted_count'], 0)
        bill.refresh_from_db()
        self.assertTrue(bill.is_deleted)
        history = self.client.get(self.import_url)
        self.assertFalse(history.context['recent_imports'])
        self.assertContains(history, '未删除：记录不存在或已删除')

    def test_b02_home_and_budget_detail_use_same_actual_and_thresholds(self):
        today = date.today()
        budget = Budget.objects.create(user=self.user, name='测试餐饮额度', amount=100,
            category=ExpenseCategory.objects.get(user=self.user, code='food'),
            period='monthly', start_date=today - timedelta(days=10), end_date=today)
        bill = self.manual()
        self.manual('50', is_deleted=True)
        self.manual('50', need_review=True, product_desc='待复核')
        for amount, label in [(45, None), (80, '接近预算上限'), (100, '已达预算上限'), (125, '已超支')]:
            with self.subTest(amount=amount):
                BillRecord.objects.filter(pk=bill.pk).update(amount=amount)
                home = self.client.get(reverse('dashboard'))
                detail = self.client.get(reverse('budget:budget_detail', args=[budget.pk]))
                self.assertEqual(home.context['budget_usage'], detail.context['execution_rate'])
                self.assertEqual(detail.context['actual_expenses'], amount)
                self.assertEqual(home.context['budget_usage'], amount)
                reminders = [r for r in home.context['reminders'] if budget.name in r['title']]
                self.assertEqual(len(reminders), int(label is not None))
                if label:
                    self.assertIn(label, reminders[0]['title'])
                    self.assertIn(f'{amount:.1f}%', reminders[0]['description'])
                    self.assertContains(detail, label)
                if amount > 100:
                    self.assertIn('超支 ¥25.00', reminders[0]['description'])
                    self.assertNotContains(home, '接近预算上限')
                    self.assertEqual(home.context['budget_progress'], 100)

    def test_b02_no_active_budget_has_no_budget_warning(self):
        self.manual()
        home = self.client.get(reverse('dashboard'))
        self.assertIsNone(home.context['budget_usage'])
        self.assertContains(home, '未设置预算')
        self.assertNotContains(home, '本月餐饮支出偏高')
        self.assertFalse(any(r['level'] == 'warning' for r in home.context['reminders']))

    def test_b04_pdf_rejected_with_chinese_message_and_matches_picker(self):
        response = self.client.post(self.import_url, {'file': SimpleUploadedFile('bill.pdf', b'%PDF-1.4')})
        self.assertContains(response, '暂不支持 PDF，请导出 CSV 或 XLSX')
        self.assertContains(response, 'name="file" accept=".csv,.xlsx"')
        self.assertEqual(BillRecord.objects.count(), 0)

    def test_b06_truncated_row_reports_physical_line_and_rolls_back_request(self):
        full = alipay_file([{}, {'交易订单号': 'SECOND_SYNTHETIC'}]).read().decode('utf-8-sig').splitlines()
        file = SimpleUploadedFile('truncated.csv', ('导出说明\n' + '\n'.join(full[:2]) + '\n2026-12-15,餐饮').encode())
        response = self.client.post(self.import_url, {'file': [alipay_file([{}]), file]})
        self.assertContains(response, '第 4 行列数不完整')
        self.assertEqual(BillRecord.objects.count(), 0)

    def test_b06_csv_keeps_quoted_newlines_and_reports_empty_status_at_physical_line(self):
        file = alipay_file([{'备注': '第一行备注\n第二行,含逗号'}, {'交易状态': ''}])
        response = self.client.post(self.import_url, {'file': file})
        self.assertContains(response, '第 4 行缺少必要字段「交易状态」')
        self.assertEqual(BillRecord.objects.count(), 0)

    def test_b07_search_placeholder_describes_supported_keywords(self):
        self.assertContains(self.client.get(reverse('analytics:imported_bills')),
                            'placeholder="搜索交易对方、商品或备注"')

    def test_b09_registration_explains_existing_username_rule(self):
        self.client.logout()
        response = self.client.get(reverse('register'))
        self.assertContains(response, 'aria-describedby="username-rules"')
        self.assertContains(response, '至少 3 个字符')

    def test_b10_public_favicon_and_login_link(self):
        self.client.logout()
        response = self.client.get('/favicon.ico')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/png')
        with io.BytesIO(b''.join(response.streaming_content)) as image:
            self.assertEqual(image.read(8), b'\x89PNG\r\n\x1a\n')
        self.assertContains(self.client.get(reverse('login')), 'rel="icon" href="/static/pwa/icon-192.png"')

    def test_b11_password_button_has_mobile_touch_target(self):
        self.client.logout()
        response = self.client.get(reverse('login'))
        css = response.content.decode().split('@media (max-width: 480px)', 1)[1].split('/* 表单验证状态 */', 1)[0]
        self.assertRegex(css, r'\.password-toggle\s*\{[^}]*min-width:\s*44px;[^}]*min-height:\s*44px;')
