import csv
import io
from decimal import Decimal
from unittest.mock import patch
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories
from bills.services.importer import import_files, ImportFailure


HEADERS=['交易时间','交易分类','交易对方','对方账号','商品说明','收/支','金额','收/付款方式','交易状态','交易订单号','商家订单号','备注']


def alipay_file(rows, encoding='utf-8-sig'):
    output=io.StringIO(); writer=csv.writer(output);writer.writerow(HEADERS)
    for i, extra in enumerate(rows):
        row=dict(zip(HEADERS,['2026-12-15 12:00:00','餐饮美食','模拟商家','','美团外卖','支出','38.00','支付宝','交易成功',f'SYNTHETIC_{i:06d}','','']))
        row.update(extra);writer.writerow([row.get(key,'') for key in HEADERS])
    return SimpleUploadedFile('synthetic.csv',output.getvalue().encode(encoding),content_type='text/csv')


class T13ImporterTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user('import13')
        initialize_default_categories(self.user);self.client.force_login(self.user)

    def test_ac_07_1_100_alipay_fields_and_sc08_second_import_zero(self):
        report=import_files([alipay_file([{} for _ in range(100)])],self.user)
        self.assertEqual((report['success_count'],report['filtered_count']), (100,0))
        bill=BillRecord.objects.filter(user=self.user,is_deleted=False).first()
        self.assertEqual((bill.record_type,bill.source_platform,bill.amount,bill.category),('import','alipay',Decimal('38'), 'food'))
        self.assertEqual((bill.product_desc,bill.counterparty,bill.status),('美团外卖','模拟商家','交易成功'))
        self.assertEqual(str(bill.trade_time),'2026-12-15 12:00:00')
        second=import_files([alipay_file([{} for _ in range(100)])],self.user)
        self.assertEqual((second['success_count'],second['duplicate_count']), (0,100))
        self.assertEqual(BillRecord.objects.filter(user=self.user).count(),100)

    def test_ac_07_3_filter_three_nonpositive_two_failed_count_and_reasons(self):
        rows=[{}, {'金额':'0'}, {'金额':'-1'}, {'金额':'0.00'}, {'交易状态':'交易关闭'}, {'交易状态':'退款成功'}]
        report=import_files([alipay_file(rows)],self.user)
        self.assertEqual((report['success_count'],report['filtered_count'],report['total_records']),(1,5,6))
        self.assertEqual((report['filtered_by_amount'], report['filtered_by_status']), (3, 2))
        self.assertEqual((report['error_count'], report['errors']), (0, []))

    def test_ac_07_4_late_row_and_second_file_error_roll_back_whole_request(self):
        for files in ([alipay_file([{}, {'交易时间':'invalid'}])],
                      [alipay_file([{}]),SimpleUploadedFile('bad.csv',b'broken')]):
            with self.assertRaises(ImportFailure):import_files(files,self.user)
            self.assertEqual(BillRecord.objects.count(),0)

    def test_ec06_bom_gbk_and_invalid_encoding_no_partial_data(self):
        for encoding in ('utf-8-sig','gb18030'):
            report=import_files([alipay_file([{'交易订单号':encoding+'synthetic'}],encoding)],self.user)
            self.assertEqual(report['success_count'],1)
        with self.assertRaises(ImportFailure):import_files([SimpleUploadedFile('bad.csv',b'\xff\x00')],self.user)
        self.assertEqual(BillRecord.objects.count(),2)

    def test_ec07_same_second_conflict_note_change_and_deleted_not_revived(self):
        rows=[{'交易订单号':''}, {'交易订单号':''}]
        report=import_files([alipay_file(rows)],self.user)
        self.assertEqual((report['success_count'],report['duplicate_count']),(1,1))
        self.assertIn('修改备注', report['duplicate_notice'])
        self.assertEqual(report['errors'], [])
        next_report=import_files([alipay_file([{'交易订单号':'','备注':'第二笔真实消费'}])],self.user)
        self.assertEqual(next_report['success_count'],1)
        bill=BillRecord.objects.first();bill.is_deleted=True;bill.save()
        again=import_files([alipay_file([{'交易订单号':'','备注':'第二笔真实消费'}])],self.user)
        self.assertEqual(again['duplicate_count'],1)
        bill.refresh_from_db();self.assertTrue(bill.is_deleted)

    def test_ac_07_5_rule_classification_other_fraction_and_user_isolation_no_sdk(self):
        with patch('ai_assistant.services.llm_client.OpenAI') as sdk:
            report=import_files([alipay_file([{}, {'商品说明':'zzzz','交易对方':'zzzz','交易分类':'其他'}])],self.user)
        self.assertEqual((report['other_count'],report['other_percentage']),(1,'50.00'))
        sdk.assert_not_called()
        other=User.objects.create_user('import_other');initialize_default_categories(other)
        self.assertEqual(import_files([alipay_file([{}])],other)['success_count'],1)

    def test_html_report_counts_failure_and_login(self):
        response=self.client.post(reverse('bills:import_bill'),{'file':alipay_file([{}, {'金额':'0'}])})
        self.assertContains(response,'新增 1、跳过重复 0、过滤 1')
        self.assertContains(response,'占新增 0.00%')
        self.assertContains(response, '规则过滤原因')
        self.assertContains(response, '金额小于或等于 0：1 条')
        self.assertNotContains(response, '导入失败详情')
        response=self.client.post(reverse('bills:import_bill'),{'file':SimpleUploadedFile('bad.csv',b'broken')})
        self.assertContains(response,'整批已回滚')
        self.assertContains(response, '导入失败详情')
        self.assertNotContains(response, '规则过滤原因')
        self.assertEqual(BillRecord.objects.count(),1)
        self.client.logout();self.assertEqual(self.client.get(reverse('bills:import_bill')).status_code,302)

    def test_all_filtered_orders_are_not_reported_as_an_exception(self):
        response = self.client.post(reverse('bills:import_bill'), {
            'file': alipay_file([{'交易状态': '等待付款'} for _ in range(300)]),
        })
        self.assertEqual(response.context['report']['error_count'], 0)
        self.assertContains(response, '新增 0、跳过重复 0、过滤 300')
        self.assertContains(response, '状态未标为交易成功：300 条')
        self.assertNotContains(response, '导入失败详情')
        self.assertNotContains(response, '占新增')
        self.assertNotContains(response, '查看本次导入账单')
        self.assertFalse(BillRecord.objects.filter(user=self.user).exists())

    def test_historical_orders_link_to_this_import_despite_main_list_pagination(self):
        import_files([alipay_file([{} for _ in range(20)])], self.user)
        response = self.client.post(reverse('bills:import_bill'), {'file': alipay_file([
            {'交易时间': '2025-01-15 12:00:00', '交易订单号': 'OLDER_IMPORT_1'},
            {'交易时间': '2025-01-16 12:00:00', '交易订单号': 'OLDER_IMPORT_2'},
            {'交易订单号': 'SYNTHETIC_000000'},
            {'交易状态': '等待付款'},
        ])})
        self.assertContains(response, '新增 2、跳过重复 1、过滤 1')
        list_url = reverse('analytics:imported_bills')
        batch = response.context['report']['job_id']
        batch_url = f'{list_url}?import_batch={batch}'
        self.assertContains(response, '查看本次导入账单')
        self.assertContains(response, f'href="{batch_url}"')
        self.assertContains(response, f'href="{batch_url}&amp;review=pending"')
        ids = set(BillRecord.objects.filter(user=self.user, trade_time__year=2025)
                  .values_list('pk', flat=True))
        self.assertEqual(len(ids), 2)
        main_page = self.client.get(list_url).context['page_obj']
        self.assertTrue(ids.isdisjoint(bill.pk for bill in main_page))
        batch_page = self.client.get(batch_url)
        self.assertEqual({bill.pk for bill in batch_page.context['page_obj']}, ids)
        self.assertContains(batch_page, '返回全部账单')
        self.assertContains(batch_page, f'name="import_batch" value="{batch}"')
        first_page = self.client.get(batch_url + '&page_size=1')
        self.assertContains(first_page, f'?page=2&amp;import_batch={batch}&amp;page_size=1')
        self.assertEqual(self.client.get(batch_url + '&review=pending').context['total_count'], 0)

    def test_import_batch_hides_deleted_bills_and_rejects_other_users(self):
        report = import_files([alipay_file([{}])], self.user)
        list_url = reverse('analytics:imported_bills')
        batch_url = f"{list_url}?import_batch={report['job_id']}"
        BillRecord.objects.filter(user=self.user).update(is_deleted=True)
        response = self.client.get(batch_url)
        self.assertEqual(response.context['total_count'], 0)
        self.assertContains(response, '本次导入已无可查看的账单')
        for invalid_id in ('', 'bad', '99999999999999999999'):
            self.assertEqual(self.client.get(list_url, {'import_batch': invalid_id}).status_code, 404)
        other = User.objects.create_user('import13-other')
        self.client.force_login(other)
        self.assertEqual(self.client.get(batch_url).status_code, 404)

    def test_wechat_payment_success_and_unsettled_statuses(self):
        def upload():
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(['交易时间', '交易类型', '交易对方', '商品', '收/支', '金额(元)',
                             '支付方式', '当前状态', '交易单号', '商户单号', '备注'])
            statuses = [' 支付成功 ', '支付失败', '未支付成功', '退款成功', '等待付款', '未知状态']
            for i, status in enumerate(statuses):
                writer.writerow(['2026-12-15 12:00:00', '商户消费', '模拟微信商户', '奶茶', '支出',
                                 '15.00', '微信', status, f'WX_STATUS_{i}', '', ''])
            return SimpleUploadedFile('wechat.csv', output.getvalue().encode('utf-8-sig'))

        response = self.client.post(reverse('bills:import_bill'), {'file': upload()})
        self.assertContains(response, '新增 1、跳过重复 0、过滤 5')
        bill = BillRecord.objects.get(user=self.user)
        self.assertEqual((bill.status, bill.source_platform, bill.amount),
                         ('交易成功', 'wechat', Decimal('15.00')))
        response = self.client.post(reverse('bills:import_bill'), {'file': upload()})
        self.assertContains(response, '新增 0、跳过重复 1、过滤 5')
        self.assertContains(response, '重复账单已跳过')
        self.assertNotContains(response, '导入失败详情')
        self.assertEqual(BillRecord.objects.filter(user=self.user).count(), 1)

    def test_wechat_reordered_columns_keep_directions_and_deduplication(self):
        headers = ['交易时间', '交易类型', '交易对方', '商品', '收/支', '金额(元)',
                   '支付方式', '当前状态', '交易单号', '商户单号', '备注']
        cases = [('收入', 'income', '120.30'), ('支出', 'expense', '15.00'),
                 ('不计收支', 'neutral', '20.00')]

        def upload(columns):
            output = io.StringIO()
            writer = csv.DictWriter(output, columns)
            writer.writeheader()
            for i, (direction, _, amount) in enumerate(cases):
                writer.writerow(dict(zip(headers, [
                    '2026-12-15 12:00:00', '模拟交易', '模拟微信商户', '奶茶', direction,
                    amount, '微信', '交易成功', f'WX_REORDERED_{i}', '', '',
                ])))
            return SimpleUploadedFile('wechat.csv', output.getvalue().encode('utf-8-sig'))

        reordered = headers.copy()
        reordered[3], reordered[4] = reordered[4], reordered[3]
        report = import_files([upload(reordered)], self.user)
        self.assertEqual((report['success_count'], report['filtered_count']), (3, 0))
        bills = BillRecord.objects.filter(user=self.user, is_deleted=False)
        self.assertEqual(
            set(bills.values_list('wechat_transaction_id', 'bill_type', 'amount')),
            {(f'WX_REORDERED_{i}', bill_type, Decimal(amount))
             for i, (_, bill_type, amount) in enumerate(cases)},
        )

        second = import_files([upload(headers)], self.user)
        self.assertEqual((second['success_count'], second['duplicate_count']), (0, 3))
        self.assertEqual(bills.count(), 3)

    def test_wechat_mapping_and_xlsx_supported(self):
        header=['交易时间','交易类型','交易对方','商品','收/支','金额(元)','支付方式','当前状态','交易单号','商户单号','备注']
        row=['2026-12-15 12:00:00','商户消费','模拟微信商户','奶茶','支出','15.00','微信','交易成功','WECHAT_SYNTHETIC','','']
        output=io.StringIO();writer=csv.writer(output);writer.writerow(header);writer.writerow(row)
        report=import_files([SimpleUploadedFile('wechat.csv',output.getvalue().encode('utf-8-sig'))],self.user)
        self.assertEqual(report['success_count'],1)
        bill=BillRecord.objects.get(user=self.user);self.assertEqual((bill.source_platform,bill.category),('wechat','food'))
        import pandas as pd
        excel=io.BytesIO();pd.DataFrame([dict(zip(header,{**dict(zip(header,row)), '交易单号':'WX_XLSX_SYNTHETIC'}.values()))]).to_excel(excel,index=False)
        self.assertEqual(import_files([SimpleUploadedFile('synthetic.xlsx',excel.getvalue())],self.user)['success_count'],1)
