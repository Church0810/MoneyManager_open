import json
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from ai_assistant.services.confirmation import CardNotFound, confirm
from ai_assistant.services.llm_client import LLMClient, LLMUnavailable
from ai_assistant.services.receipt import MAX_BYTES, prepare_receipt_card, receipt_image
from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories
from bills.tests.test_t13_importer import alipay_file
from bills.services.importer import import_files

ROW = dict(amount='38.50', merchant='合成美食店', date='2026-01-10',
           bill_type='expense', category_name='餐饮美食')


def image_file(fmt='PNG', name=None):
    output = BytesIO()
    Image.new('RGB', (200, 180), 'white').save(output, fmt)
    return SimpleUploadedFile(name or ('synthetic.jpg' if fmt == 'JPEG' else 'synthetic.png'),
                              output.getvalue(), content_type='image/jpeg' if fmt == 'JPEG' else 'image/png')


class ReceiptTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('receipt-synthetic')
        initialize_default_categories(self.user)
        self.client.force_login(self.user)

    def prepare(self, session=None):
        session = session if session is not None else {}
        with patch.object(LLMClient, 'vision_json', return_value=dict(ROW)):
            result = prepare_receipt_card(self.user, image_file(), session)
        return result['cards'][0], session

    def test_ac13_mock_visual_extraction_only_prepares_card_and_decimal_fields(self):
        card, session = self.prepare()
        self.assertEqual((card['fields']['amount'], card['fields']['category_code'], card['merchant']),
                         ('38.50', 'food', ROW['merchant']))
        self.assertEqual(BillRecord.objects.count(), 0)
        stored = session['ai_cards'][card['card_id']]
        self.assertNotIn('data:image', json.dumps(stored))
        self.assertEqual(stored['input_text'], '')

    def test_ac13_confirm_then_identical_image_zero_new_and_no_second_sdk(self):
        card, session = self.prepare()
        result = confirm(self.user, session, card['card_id'], 'one', {})
        bill = BillRecord.objects.get(pk=result['bill_id'])
        self.assertEqual((bill.amount, bill.counterparty), (Decimal('38.50'), ROW['merchant']))
        with patch.object(LLMClient, 'vision_json') as visual:
            second = prepare_receipt_card(self.user, image_file(), {})
        self.assertTrue(second['duplicate'])
        visual.assert_not_called()
        self.assertEqual(BillRecord.objects.count(), 1)
        self.assertEqual(confirm(self.user, session, card['card_id'], 'one', {})['bill_id'], bill.pk)

    def test_ac13_parallel_cards_confirmed_with_different_tokens_still_one_bill(self):
        first, session = self.prepare()
        second, session = self.prepare(session)
        a = confirm(self.user, session, first['card_id'], 'a', {})
        b = confirm(self.user, session, second['card_id'], 'b', {})
        self.assertEqual(a['bill_id'], b['bill_id'])
        self.assertTrue(b['duplicate'])
        self.assertEqual(BillRecord.objects.count(), 1)

    def test_ac13_manual_ai_csv_cross_channel_dedup(self):
        for kind in ('manual', 'ai', 'csv'):
            with self.subTest(channel=kind):
                BillRecord.objects.filter(user=self.user).delete()
                if kind == 'csv':
                    report = import_files([alipay_file([{'交易时间': '2026-01-10 12:00:00',
                            '交易对方': ROW['merchant'], '金额': ROW['amount']}])], self.user)
                    self.assertEqual(report['success_count'], 1)
                    again = import_files([alipay_file([{'交易时间': '2026-01-10 12:00:00',
                            '交易对方': ROW['merchant'], '金额': ROW['amount']}])], self.user)
                    self.assertEqual(again['success_count'], 0)
                else:
                    BillRecord.objects.create(user=self.user, record_type=kind, source_platform='manual',
                        trade_time=datetime(2026, 1, 10, 12), bill_type='expense', amount=ROW['amount'],
                        category='food', counterparty='' if kind == 'ai' else ROW['merchant'],
                        description=ROW['merchant'] if kind == 'ai' else '')
                existing = BillRecord.objects.get(user=self.user)
                old_hash = existing.data_hash
                card, session = self.prepare()
                result = confirm(self.user, session, card['card_id'], kind, {})
                self.assertTrue(result['duplicate'])
                self.assertEqual(result['bill_id'], existing.pk)
                self.assertEqual(BillRecord.objects.count(), 1)
                existing.refresh_from_db()
                self.assertEqual(existing.data_hash, old_hash)

    def test_ac13_other_user_and_soft_deleted_not_exposed(self):
        other = User.objects.create_user('receipt-other')
        for owner, deleted in ((other, False), (self.user, True)):
            BillRecord.objects.create(user=owner, record_type='manual', source_platform='manual',
                trade_time=datetime(2026, 1, 10), amount=ROW['amount'], bill_type='expense',
                category='food', counterparty=ROW['merchant'], is_deleted=deleted)
        card, session = self.prepare()
        result = confirm(self.user, session, card['card_id'], 'new', {})
        self.assertFalse(result['duplicate'])
        with self.assertRaises(CardNotFound) as context:
            confirm(other, session, card['card_id'], 'steal', {})
        self.assertIn('不存在', str(context.exception))
        self.assertEqual(BillRecord.objects.filter(user=self.user, is_deleted=False).count(), 1)

    def test_ac13_image_validation_rejects_oversize_forged_and_multiframe_without_sdk(self):
        frames = BytesIO()
        Image.new('RGB', (20, 20), 'white').save(frames, 'PNG', save_all=True,
            append_images=[Image.new('RGB', (20, 20), 'red')])
        files = [SimpleUploadedFile('bad.png', b'broken'), image_file(name='bad.txt'),
                 image_file(fmt='JPEG', name='forged.png'),
                 SimpleUploadedFile('big.png', b'x' * (MAX_BYTES + 1)),
                 SimpleUploadedFile('animated.png', frames.getvalue())]
        with patch.object(LLMClient, 'vision_json') as visual:
            for upload in files:
                with self.subTest(filename=upload.name), self.assertRaises(ValueError):
                    prepare_receipt_card(self.user, upload, {})
        visual.assert_not_called()
        self.assertFalse(BillRecord.objects.exists())

    def test_ac13_jpg_and_png_decode_strip_metadata_and_limit_image(self):
        for fmt in ('JPEG', 'PNG'):
            digest, image, size = receipt_image(image_file(fmt))
            self.assertEqual(size, (200, 180))
            self.assertEqual(len(digest), 64)
            self.assertTrue(image.startswith('data:image/jpeg;base64,'))

    def test_ac13_timeout_and_missing_or_invalid_fields_zero_writes_and_chinese(self):
        with patch.object(LLMClient, 'vision_json', side_effect=LLMUnavailable()):
            response = self.client.post(reverse('ai_assistant:receipt'), {'receipt': image_file()})
        self.assertEqual(response.status_code, 503)
        self.assertIn('暂不可用', response.json()['message'])
        for changes in ({'amount': None}, {'amount': '-5'}, {'date': '2099-01-01'},
                        {'date': '2026-02-30'}, {'category_name': '未定义的种类'}, {'merchant': None}):
            with self.subTest(changes=changes), patch.object(LLMClient, 'vision_json', return_value={**ROW, **changes}):
                response = self.client.post(reverse('ai_assistant:receipt'), {'receipt': image_file()})
                self.assertEqual(response.status_code, 422)
                self.assertTrue(response.json()['message'])
        self.assertFalse(BillRecord.objects.exists())
        self.assertNotIn('ai_cards', self.client.session)

    def test_ac13_chinese_ui_card_cancel_login_csrf_and_single_file(self):
        response = self.client.get(reverse('bills:import_bill'))
        for text in ('票据图片导入', '票据图片预览', '识别票据', '确认入账'):
            self.assertContains(response, text)
        with patch.object(LLMClient, 'vision_json', return_value=ROW):
            response = self.client.post(reverse('ai_assistant:receipt'), {'receipt': image_file()})
        self.assertContains(response, 'cards_html')
        self.assertIn('合成美食店', response.json()['cards_html'])
        card = response.json()['cards'][0]
        response = self.client.post(reverse('ai_assistant:cancel'), data=json.dumps({'card_id': card['card_id']}),
                                   content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(BillRecord.objects.exists())
        response = self.client.post(reverse('ai_assistant:receipt'), {'receipt': [image_file(), image_file()]})
        self.assertEqual(response.status_code, 422)
        from django.test import Client
        secure = Client(enforce_csrf_checks=True)
        secure.force_login(self.user)
        self.assertEqual(secure.post(reverse('ai_assistant:receipt'), {'receipt': image_file()}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.post(reverse('ai_assistant:receipt'), {'receipt': image_file()}).status_code, 302)

    @override_settings(LLM_API_KEY='unit-test-credential', LLM_VISION_MODEL='qwen3-vl-plus')
    def test_ac13_vision_uses_unified_sdk_model_schema_and_retry(self):
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(ROW)))])
        sdk = Mock()
        sdk.chat.completions.create.side_effect = [SimpleNamespace(choices=[]), response]
        with patch('ai_assistant.services.llm_client.OpenAI', return_value=sdk) as factory:
            card = prepare_receipt_card(self.user, image_file(), {})
        self.assertEqual(card['cards'][0]['fields']['amount'], ROW['amount'])
        self.assertEqual(sdk.chat.completions.create.call_count, 2)
        self.assertEqual(factory.call_args.kwargs['max_retries'], 0)
        args = sdk.chat.completions.create.call_args.kwargs
        self.assertEqual(args['model'], 'qwen3-vl-plus')
        self.assertEqual(args['extra_body'], {'enable_thinking': False})
        self.assertNotIn('response_format', args)
        self.assertIn('JSON Schema', args['messages'][0]['content'])
        self.assertIn('data:image/jpeg;base64,', args['messages'][1]['content'][1]['image_url']['url'])
        self.assertNotIn('receipt-synthetic', str(args))

    @override_settings(LLM_API_KEY='unit-test-credential', LLM_VISION_MODEL='qwen3-vl-plus')
    def test_vision_decimal_amount_accepts_number_or_string_without_rounding(self):
        for encoded, status in (('38.50', 200), ('"38.50"', 200), ('38.500000000000000001', 422),
                                ('true', 503), ('null', 422)):
            with self.subTest(encoded=encoded):
                placeholder = '__amount__'
                content = json.dumps(dict(ROW, amount=placeholder)).replace(json.dumps(placeholder), encoded)
                sdk = Mock()
                sdk.chat.completions.create.return_value = SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
                with patch('ai_assistant.services.llm_client.OpenAI', return_value=sdk):
                    response = self.client.post(reverse('ai_assistant:receipt'), {'receipt': image_file()})
                self.assertEqual(response.status_code, status)
                if status == 200:
                    self.assertEqual(response.json()['cards'][0]['fields']['amount'], '38.50')
        self.assertFalse(BillRecord.objects.exists())

    @override_settings(LLM_API_KEY='unit-test-credential', LLM_VISION_MODEL='qwen3-vl-plus')
    def test_vision_null_date_and_direction_are_still_missing_values(self):
        for key in ('date', 'bill_type'):
            with self.subTest(key=key):
                sdk = Mock()
                sdk.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps(dict(ROW, **{key: None}))))])
                with patch('ai_assistant.services.llm_client.OpenAI', return_value=sdk):
                    response = self.client.post(reverse('ai_assistant:receipt'), {'receipt': image_file()})
                self.assertEqual(response.status_code, 422)
                sdk.chat.completions.create.assert_called_once()
        self.assertFalse(BillRecord.objects.exists())
