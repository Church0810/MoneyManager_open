from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User, AnonymousUser
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from ai_assistant.models import KnowledgeDoc, KnowledgeDocVersion
from ai_assistant.services.rag import retrieve, rebuild_index, EMPTY_KNOWLEDGE
from bills.models import BillRecord
from bills.services.default_categories import initialize_default_categories


class T06RagTests(TestCase):
    def setUp(self):
        self.a = User.objects.create_user('rag_a')
        self.b = User.objects.create_user('rag_b')
        initialize_default_categories(self.a)

    def initialize(self):
        call_command('init_knowledge', stdout=StringIO())

    def test_ac_08_1_definitions_match_three_category_tables_and_scope(self):
        self.initialize()
        docs = KnowledgeDoc.objects.filter(doc_type='category_definition')
        self.assertEqual(docs.count(), 25)
        result = retrieve(self.a, '餐饮类目包含哪些范围')
        self.assertTrue(any(doc.category_code == 'food' and doc.doc_type == 'category_definition'
                            for doc in result['documents']))
        result = retrieve(self.a, 'food')
        self.assertEqual(result['documents'][0].category_code, 'food')
        self.assertIn('不含中性交易与已删除记录', KnowledgeDoc.objects.get(doc_type='scope').content)
        self.assertIn('不计入收入、支出与结余', KnowledgeDoc.objects.get(
            doc_type='category_definition', category_code='credit_card_repayment').content)

    def test_ac_08_2_exact_alias_milk_tea_food_and_existing_keyword_behavior(self):
        self.initialize()
        doc = retrieve(self.a, '喝奶茶 15')['documents'][0]
        self.assertEqual(doc.doc_type, 'alias')
        self.assertEqual(doc.category_code, 'food')
        self.assertIn('奶茶', doc.content)
        self.assertEqual(BillRecord(product_desc='奶茶', bill_type='expense').auto_categorize(), 'food')

    def test_ac_08_3_update_rebuild_invalidates_vector_and_is_immediately_retrievable(self):
        self.initialize()
        doc = KnowledgeDoc.objects.get(doc_type='category_definition', category_code='food')
        doc.embedding = [1, 0]
        doc.save()
        old_hash = doc.content_hash
        doc.content += '；特色早餐范围更新'
        doc.save()
        rebuild_index()
        doc.refresh_from_db()
        self.assertNotEqual(doc.content_hash, old_hash)
        self.assertEqual(doc.embedding, [])
        self.assertIn(doc.pk, [row.pk for row in retrieve(self.a, '特色早餐')['documents']])

    def test_ac_08_4_history_hash_time_and_reversion_preserve_every_version(self):
        doc = KnowledgeDoc.objects.create(title='口径', content='第一版', doc_type='scope')
        first_hash = doc.content_hash
        doc.content = '第二版'
        doc.save()
        doc.save()
        self.assertEqual(doc.versions.count(), 2)
        doc.content = '第一版'
        doc.save()
        versions = list(doc.versions.order_by('pk'))
        self.assertEqual(len(versions), 3)
        self.assertEqual([v.snapshot['content'] for v in versions], ['第一版', '第二版', '第一版'])
        self.assertEqual(versions[-1].content_hash, first_hash)
        self.assertTrue(all(v.created_at is not None and len(v.content_hash) == 64 for v in versions))

    def test_user_preference_isolation_and_anonymous_refusal(self):
        mine = KnowledgeDoc.objects.create(user=self.a, title='偏好', content='独特商家→food',
                                           doc_type='preference_rule', category_code='food')
        other = KnowledgeDoc.objects.create(user=self.b, title='他人隐私', content='独特商家→food',
                                            doc_type='preference_rule', category_code='food')
        results = retrieve(self.a, '独特商家')['documents']
        self.assertIn(mine, results)
        self.assertNotIn(other, results)
        with self.assertRaisesMessage(ValueError, '登录'):
            retrieve(AnonymousUser(), '独特商家')
        with self.assertRaises(ValueError):
            KnowledgeDoc.objects.create(doc_type='preference_rule', title='违规', content='违规')

    def test_ec_12_empty_and_no_match_explain_no_rules_without_model(self):
        with patch('ai_assistant.services.llm_client.OpenAI') as sdk:
            self.assertEqual(retrieve(self.a, '餐饮')['message'], EMPTY_KNOWLEDGE)
            self.initialize()
            self.assertEqual(retrieve(self.a, 'ZZZZZZ')['message'], EMPTY_KNOWLEDGE)
            sdk.assert_not_called()

    def test_initializer_idempotent_does_not_overwrite_customized_documents(self):
        self.initialize()
        count = KnowledgeDoc.objects.count()
        versions = KnowledgeDocVersion.objects.count()
        self.initialize()
        self.assertEqual(KnowledgeDoc.objects.count(), count)
        self.assertEqual(KnowledgeDocVersion.objects.count(), versions)
        doc = KnowledgeDoc.objects.get(doc_type='scope')
        doc.content = '用户维护的新口径'
        doc.save()
        self.initialize()
        doc.refresh_from_db()
        self.assertEqual(doc.content, '用户维护的新口径')

    def test_optional_numpy_cosine_is_local_and_respects_scope(self):
        one = KnowledgeDoc.objects.create(title='向量一', content='甲', doc_type='scope', embedding=[1, 0])
        KnowledgeDoc.objects.create(title='向量二', content='乙', doc_type='scope', embedding=[0, 1])
        self.assertEqual(retrieve(self.a, 'unmatched', embedding=[1, 0])['documents'][0], one)


class T06MigrationTests(TransactionTestCase):
    def test_c12_actual_reverse_forward_roundtrip_preserves_existing_doc(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        try:
            target = [('ai_assistant', '0001_initial')]
            executor.migrate(target)
            apps = executor.loader.project_state(target).apps
            doc = apps.get_model('ai_assistant', 'KnowledgeDoc').objects.create(
                title='既有口径', content='原始内容', doc_type='scope')
            for _ in range(2):
                executor = MigrationExecutor(connection)
                executor.migrate([('ai_assistant', '0002_c12_knowledge_versions')])
                apps = executor.loader.project_state([('ai_assistant', '0002_c12_knowledge_versions')]).apps
                row = apps.get_model('ai_assistant', 'KnowledgeDoc').objects.get(pk=doc.pk)
                version = apps.get_model('ai_assistant', 'KnowledgeDocVersion').objects.get(doc_id=doc.pk)
                self.assertEqual(row.content, '原始内容')
                self.assertIsNone(row.user_id)
                self.assertEqual(row.embedding, [])
                self.assertEqual(row.content_hash, version.content_hash)
                self.assertEqual(version.snapshot['content'], '原始内容')
                self.assertIsNotNone(version.created_at)
                executor = MigrationExecutor(connection)
                executor.migrate(target)
                self.assertNotIn('knowledge_doc_versions', connection.introspection.table_names())
        finally:
            MigrationExecutor(connection).migrate(latest)
