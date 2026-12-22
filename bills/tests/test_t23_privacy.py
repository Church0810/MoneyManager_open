import base64
import csv
import io
import json
import os
from datetime import datetime
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import DatabaseError, connection, transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from ai_assistant.models import CategoryPreference, FeedbackSample, KnowledgeDoc, QaEvalSample
from ai_assistant.services.classifier import recommend_category
from ai_assistant.services.extractor import extract
from ai_assistant.services.review import EXPLANATIONS, explain_review
from bills.encrypted_fields import PREFIX, UnavailableText
from bills.models import BillRecord, PrivacyDeletionAudit
from bills.services.default_categories import initialize_default_categories
from notes.models import Note, NoteImage
from smart_suggestions.models import Suggestion, SuggestionFeedback


class PrivacyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user('privacy-owner')
        cls.other = get_user_model().objects.create_user('privacy-other')
        initialize_default_categories(cls.owner)
        initialize_default_categories(cls.other)

    def setUp(self):
        self.client.force_login(self.owner)
        self.key = base64.b64encode(os.urandom(32)).decode('ascii')
        self.purge = reverse('bills:privacy_delete')
        self.export = reverse('bills:privacy_export')

    def bill(self, **overrides):
        return BillRecord.objects.create(**{**dict(
            user=self.owner, trade_time=datetime(2026, 1, 2, 12), bill_type='expense', amount='38.50',
            category='food', record_type='manual', counterparty='本人商户', description='本人备注',
            data_hash=uuid4().hex), **overrides})

    def stored(self, pk):
        with connection.cursor() as cursor:
            cursor.execute('SELECT counterparty, description FROM bills_billrecord WHERE id = %s', [pk])
            return cursor.fetchone()

    def test_ac_12_1_bill_text_encrypted_in_save_bulk_and_search(self):
        with override_settings(PRIVACY_KEY=self.key):
            bill = self.bill()
            first = self.stored(bill.pk)
            self.assertTrue(all(value.startswith(PREFIX) for value in first))
            self.assertNotIn('本人商户', first[0])
            self.assertNotIn('本人备注', first[1])
            bill.save()
            self.assertNotEqual(first, self.stored(bill.pk))
            bill.description = '修改过的私有备注'
            BillRecord.objects.bulk_update([bill], ['description'])
            self.assertTrue(self.stored(bill.pk)[1].startswith(PREFIX))
            bill.refresh_from_db()
            self.assertEqual((bill.counterparty, bill.description), ('本人商户', '修改过的私有备注'))
            bill.pk = None
            bill.data_hash = uuid4().hex
            BillRecord.objects.bulk_create([bill])
            self.assertEqual(BillRecord.objects.filter(user=self.owner).count(), 2)
            for pk in BillRecord.objects.filter(user=self.owner).values_list('pk', flat=True):
                self.assertTrue(all(value.startswith(PREFIX) for value in self.stored(pk)))
            self.bill(user=self.other, description='修改过的私有备注')
            self.bill(is_deleted=True, description='修改过的私有备注')
            response = self.client.get(reverse('analytics:imported_bills'), {'q': '私有备注'})
            self.assertEqual(response.context['total_count'], 2)

    def test_ac_12_1_missing_key_has_chinese_fallback_and_preserves_ciphertext(self):
        with override_settings(PRIVACY_KEY=self.key):
            bill = self.bill()
            ciphertext = self.stored(bill.pk)
        with override_settings(PRIVACY_KEY=None):
            legacy = self.bill()
            self.assertEqual(self.stored(legacy.pk), ('本人商户', '本人备注'))
            bill.refresh_from_db()
            self.assertIsInstance(bill.counterparty, UnavailableText)
            bill.category = 'transport'
            bill.save()
            self.assertEqual(self.stored(bill.pk), ciphertext)
            response = self.client.get(reverse('bills:manual_entry'))
            self.assertContains(response, '未配置账单加密密钥')
        with override_settings(PRIVACY_KEY=self.key):
            bill.refresh_from_db()
            legacy.refresh_from_db()
            self.assertEqual(bill.counterparty, legacy.counterparty)

    def test_ac_12_2_json_and_csv_only_export_visible_owner_data(self):
        self.bill(description='导出本人账单', counterparty='=1+2')
        self.bill(user=self.other, description='他人账单禁止导出')
        self.bill(is_deleted=True, description='已删除账单禁止导出')
        Note.objects.create(user=self.owner, content='导出本人笔记')
        Note.objects.create(user=self.other, content='他人笔记禁止导出')
        response = self.client.get(self.export)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(len(response.json()['数据']), 2)
        self.assertContains(response, '导出本人账单')
        self.assertContains(response, '导出本人笔记')
        self.assertNotContains(response, '禁止导出')
        response = self.client.get(self.export, {'format': 'csv'})
        rows = list(csv.DictReader(io.StringIO(response.content.decode('utf-8-sig'))))
        self.assertEqual([row['数据类型'] for row in rows], ['账单', '笔记'])
        self.assertEqual(rows[0]['交易对方'], "'=1+2")
        self.assertNotContains(response, '禁止导出')

    def confirmation(self, **extra):
        token = self.client.post(self.purge, {'action': 'prepare'}).json()['confirmation_token']
        return dict(action='confirm', confirm='彻底删除', confirmation_token=token, **extra)

    def test_ac_12_3_login_csrf_and_explicit_second_confirmation(self):
        bill = self.bill()
        self.assertEqual(Client().get(self.export).status_code, 302)
        self.assertEqual(Client().post(self.purge, {'action': 'prepare'}).status_code, 302)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.owner)
        self.assertEqual(strict.post(self.purge, {'action': 'prepare'}).status_code, 403)
        self.assertEqual(self.client.get(self.purge).status_code, 405)
        self.assertEqual(self.client.post(self.purge, {'action': 'confirm'}).status_code, 400)
        data = self.confirmation()
        data['confirm'] = ''
        self.assertEqual(self.client.post(self.purge, data).status_code, 400)
        self.assertTrue(BillRecord.objects.filter(pk=bill.pk).exists())
        self.assertFalse(PrivacyDeletionAudit.objects.exists())

    def test_ac_12_3_purge_only_own_business_data_and_audit_is_append_only(self):
        bill = self.bill()
        ordinary = self.client.post(reverse('bills:delete_bill', args=[bill.pk]))
        self.assertTrue(ordinary.json()['success'])
        bill.refresh_from_db()
        self.assertTrue(bill.is_deleted)
        self.bill()
        other_bill = self.bill(user=self.other)
        other_note = Note.objects.create(user=self.other, content='保留')
        note = Note.objects.create(user=self.owner, content='删除')
        preference = CategoryPreference.objects.create(user=self.owner, merchant_key='owner', merchant='示例',
                                                       bill_type='expense', category_code='food')
        personal = KnowledgeDoc.objects.create(user=self.owner, title='偏好', content='删除', doc_type='preference_rule')
        global_doc = KnowledgeDoc.objects.create(title='全局', content='保留', doc_type='category_definition')
        suggestion = Suggestion.objects.create(user=self.owner, suggestion_type='other', content='保留')
        feedback = SuggestionFeedback.objects.create(user=self.owner, suggestion=suggestion, feedback_type='useful')
        extraction = FeedbackSample.objects.create(user=self.owner, sample_type='抽取', bill=bill, input_text='删除')
        derived = QaEvalSample.objects.create(question='删除', source_feedback=extraction)
        linked = FeedbackSample.objects.create(user=self.owner, sample_type='抽取', input_text='历史关联')
        fixed = QaEvalSample.objects.create(pk=1001, question='固定样本保留', source_feedback=linked)
        session = self.client.session
        session['ai_pending_text'] = '旧草稿'
        session.save()
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            image = NoteImage.objects.create(note=note, image=ContentFile(b'synthetic', name='t23-test.png'))
            data = self.confirmation(user_id=self.other.pk)
            with patch('bills.privacy_views.on_commit') as on_commit:
                response = self.client.post(self.purge, data)
            on_commit.assert_called_once()
            on_commit.call_args.args[0]()
            self.assertEqual(response.status_code, 200)
            self.assertFalse(image.image.storage.exists(image.image.name))
        self.assertFalse(BillRecord.objects.filter(user=self.owner).exists())
        self.assertTrue(BillRecord.objects.filter(pk=other_bill.pk).exists())
        self.assertTrue(Note.objects.filter(pk=other_note.pk).exists())
        self.assertTrue(KnowledgeDoc.objects.filter(pk=global_doc.pk).exists())
        self.assertTrue(QaEvalSample.objects.filter(pk=fixed.pk, source_feedback__isnull=True).exists())
        self.assertTrue(Suggestion.objects.filter(pk=suggestion.pk).exists())
        for deleted in (note, preference, personal, feedback, extraction, derived):
            self.assertFalse(type(deleted).objects.filter(pk=deleted.pk).exists())
        self.assertNotIn('ai_pending_text', self.client.session)
        self.assertEqual(self.client.post(self.purge, data).status_code, 400)
        audit = PrivacyDeletionAudit.objects.get(pk=response.json()['audit_id'])
        self.assertEqual(audit.actor_id, self.owner.pk)
        self.assertEqual(audit.deleted_counts['账单'], 2)
        for statement in ('UPDATE bills_privacydeletionaudit SET actor_id = %s WHERE id = %s',
                          'DELETE FROM bills_privacydeletionaudit WHERE actor_id = %s AND id = %s'):
            with self.assertRaises(DatabaseError), transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(statement, [audit.actor_id, audit.pk])
        self.assertTrue(PrivacyDeletionAudit.objects.filter(pk=audit.pk).exists())

    def test_ac_12_3_audit_failure_rolls_back_purge(self):
        bill = self.bill()
        with patch('bills.privacy_views.PrivacyDeletionAudit.objects.create', side_effect=DatabaseError):
            with self.assertRaises(DatabaseError):
                self.client.post(self.purge, self.confirmation())
        self.assertTrue(BillRecord.objects.filter(pk=bill.pk).exists())
        self.assertFalse(PrivacyDeletionAudit.objects.exists())

    @override_settings(LLM_API_KEY='t23-test-key')
    def test_ac_12_4_actual_mock_sdk_payloads_are_minimal(self):
        bill = self.bill(counterparty='本人完整交易对方', description='本人完整备注',
                         product_desc='定制样件示例', amount='139.86')
        self.bill(user=self.other, product_desc='他人隐私商品')
        KnowledgeDoc.objects.create(user=self.other, title='定制样件示例', content='他人隐私偏好',
                                    doc_type='preference_rule', category_code='food')
        with override_settings(PRIVACY_KEY=self.key), patch('ai_assistant.services.llm_client.OpenAI') as sdk:
            create = sdk.return_value.chat.completions.create
            def respond(body):
                create.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                    content=json.dumps(body, ensure_ascii=False)))])

            respond(dict(relevant=True, split_error=False, records=[dict(
                amount='38', category_name='food', relative_time='今天', note='午饭',
                bill_type='expense', confidence=.9)]))
            extract(self.owner, f'午饭38 {settings.LLM_API_KEY} {self.key}', {})
            status = 'insufficient'
            respond({'explanation': EXPLANATIONS[status][0]})
            explain_review({'can_explain': True, 'status': status, 'sensitive': '本人完整交易对方'})
            respond({'category_code': 'food', 'confidence': .9, 'reason': '根据商品摘要。'})
            recommend_category(self.owner, bill)
            self.assertEqual(create.call_count, 3)
            prompts = ['\n'.join(message['content'] for message in call.kwargs['messages'])
                       for call in create.call_args_list]
            self.assertIn('午饭38', prompts[0])
            self.assertIn('复盘状态：insufficient', prompts[1])
            context = json.loads(create.call_args.kwargs['messages'][0]['content'].splitlines()[-1])
            self.assertEqual(set(context), {'description', 'bill_type', 'categories', 'keyword_candidates', 'knowledge'})
            self.assertEqual(context['description'], '定制样件示例')
            for value in (settings.LLM_API_KEY, self.key, bill.data_hash, '本人完整交易对方', '本人完整备注',
                          '139.86', '他人隐私商品', '他人隐私偏好'):
                self.assertNotIn(value, '\n'.join(prompts))
