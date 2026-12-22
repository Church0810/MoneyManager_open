import json
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories


@override_settings(LLM_API_KEY='')
class T26SyncTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('sync_owner')
        other = users.create_user('sync_other')
        initialize_default_categories(cls.owner)
        fields = dict(trade_time=timezone.now(), amount=Decimal('38.50'), bill_type='expense', category='food')
        cls.bill = BillRecord.objects.create(user=cls.owner, description='原始备注', **fields)
        cls.foreign = BillRecord.objects.create(user=other, description='其他用户私有备注', **fields)
        cls.deleted = BillRecord.objects.create(user=cls.owner, is_deleted=True, counterparty='deleted', **fields)

    def setUp(self):
        self.device_a, self.device_b = Client(), Client()
        for device in (self.device_a, self.device_b):
            device.force_login(self.owner)
        self.details = reverse('analytics:api_transactions')

    def post(self, device, route='api_edit_transaction', **fields):
        return device.post(reverse(f'analytics:{route}'), json.dumps({'id': self.bill.pk, **fields}),
                           content_type='application/json')

    def read(self, device):
        return device.get(self.details, {'id': self.bill.pk}).json()['transactions'][0]

    def test_two_devices_then_refresh_and_merge(self):
        self.assertEqual(self.read(self.device_a)['version'], 0)
        self.assertEqual(self.read(self.device_b)['version'], 0)
        first = self.post(self.device_a, version=0, amount='49.50', description='第一设备的修改')
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()['bill']['version'], 1)
        stale = self.post(self.device_b, version=0, amount='10.00', description='第二设备的修改')
        self.assertEqual(stale.status_code, 409)
        self.assertIn('刷新查看最新并合并', stale.json()['message'])
        self.bill.refresh_from_db()
        self.assertEqual((self.bill.amount, self.bill.description, self.bill.version),
                         (Decimal('49.50'), '第一设备的修改', 1))
        latest = self.device_b.get(stale.json()['refresh_url']).json()['transactions'][0]
        self.assertEqual(latest['description'], '第一设备的修改')
        final = self.post(self.device_b, version=latest['version'], description='两端改动已合并')
        self.assertEqual(final.status_code, 200)
        self.bill.refresh_from_db()
        self.assertEqual((self.bill.amount, self.bill.description, self.bill.version),
                         (Decimal('49.50'), '两端改动已合并', 2))

    def test_status_edit_shares_the_lock_with_list_edit(self):
        first = self.post(self.device_a, 'api_update_status', version=0, status='交易成功')
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()['version'], 1)
        self.assertEqual(self.post(self.device_b, version=0, status='已退款').status_code, 409)
        self.assertEqual(self.post(self.device_b, 'api_update_status', version=0, status='已退款').status_code, 409)
        self.bill.refresh_from_db()
        self.assertEqual((self.bill.status, self.bill.version), ('交易成功', 1))

    def test_missing_or_invalid_versions_cannot_write(self):
        for route in ('api_edit_transaction', 'api_update_status'):
            for fields in ({}, {'version': True}, {'version': '0'}, {'version': -1}):
                with self.subTest(route=route, fields=fields):
                    response = self.post(self.device_a, route, status='已退款', **fields)
                    self.assertEqual(response.status_code, 400)
                    self.assertIn('账单版本', response.json()['message'])
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.version, 0)

    def test_locked_routes_hide_other_users_and_deleted_bills(self):
        for bill in (self.foreign, self.deleted):
            for route in ('api_edit_transaction', 'api_update_status'):
                response = self.post(self.device_a, route, id=bill.pk, version=0, status='已退款')
                self.assertEqual(response.status_code, 404)
                self.assertNotIn('refresh_url', response.json())
            self.assertEqual(self.device_a.get(self.details, {'id': bill.pk}).status_code, 404)

    def test_manifest_and_offline_shell_are_public_and_contain_no_account_data(self):
        guest = Client()
        manifest = guest.get(reverse('pwa_manifest'))
        self.assertEqual(manifest['Content-Type'], 'application/manifest+json')
        self.assertEqual(manifest.json()['lang'], 'zh-CN')
        self.assertEqual([icon['sizes'] for icon in manifest.json()['icons']], ['192x192', '512x512'])
        shell = guest.get(reverse('pwa_offline'))
        self.assertContains(shell, '当前离线，数据将在联网后更新')
        self.assertNotContains(shell, '<form')
        self.assertEqual(shell.content, self.device_a.get(reverse('pwa_offline')).content)
        self.assertNotContains(shell, self.bill.description)

    @patch('ai_assistant.services.llm_client.OpenAI')
    def test_key_pages_and_review_render_without_a_model_key(self, sdk):
        self.assertEqual(Client().get(reverse('login')).status_code, 200)
        for route in ('analytics:imported_bills', 'ai_assistant:page', 'analytics:dashboard', 'ai_assistant:review'):
            with self.subTest(route=route):
                self.assertEqual(self.device_a.get(reverse(route)).status_code, 200)
        sdk.assert_not_called()
