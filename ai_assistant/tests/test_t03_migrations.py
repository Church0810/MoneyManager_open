"""Real MigrationExecutor round trips against the isolated Django test DB."""
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection, IntegrityError, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


B0 = ('bills', '0009_auto_20260902_2206')
M0 = ('bills', '0010_m0_category_code_length')
M1 = ('bills', '0011_m1_ai_bill_fields')
S0 = ('smart_suggestions', '0009_auto_20260902_2206')
M2 = ('smart_suggestions', '0010_m2_provenance_feedback')
M3 = ('ai_assistant', '0001_initial')
LONG_CODES = ('credit_card_repayment', 'investment_allocation',
              'reimbursement_advance')


class T03MigrationTests(TransactionTestCase):
    def migrate(self, *targets):
        executor = MigrationExecutor(connection)
        targets = tuple(target for target in targets
                        if target[0] in executor.loader.migrated_apps)
        executor.migrate(list(targets))
        return executor.loader.project_state([target for target in targets
                                               if target[1] is not None]).apps

    def setUp(self):
        self.latest = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def tearDown(self):
        # Always restore the complete schema before Django flush or later tests.
        executor = MigrationExecutor(connection)
        executor.migrate(self.latest)

    def user(self, apps, name='migration_a'):
        return apps.get_model('auth', 'User').objects.create(username=name)

    def bill(self, apps, user):
        return apps.get_model('bills', 'BillRecord').objects.create(
            user_id=user.pk, record_type='manual', source_platform='manual',
            trade_time='2026-12-01 12:00:00', bill_type='expense',
            amount='38.20', category='food', data_hash='migration-existing')

    def column(self, table, name):
        with connection.cursor() as cursor:
            return next((c for c in connection.introspection.get_table_description(
                cursor, table) if c.name == name), None)

    def test_m0_roundtrip_lengths_unique_scope_and_three_long_codes(self):
        old = self.migrate(B0, S0, ('ai_assistant', None))
        user = self.user(old)
        for name in ('ExpenseCategory', 'IncomeCategory', 'NeutralCategory'):
            model = old.get_model('bills', name)
            self.assertEqual(model._meta.get_field('code').max_length, 20)
            self.assertEqual(self.column(model._meta.db_table, 'code').internal_size, 20)
            model.objects.create(user_id=user.pk, code='food', name='existing')

        expanded = self.migrate(M0, S0, ('ai_assistant', None))
        other = self.user(expanded, 'migration_b')
        for name in ('ExpenseCategory', 'IncomeCategory', 'NeutralCategory'):
            model = expanded.get_model('bills', name)
            self.assertEqual(model._meta.get_field('code').max_length, 50)
            self.assertEqual(self.column(model._meta.db_table, 'code').internal_size, 50)
            for code in LONG_CODES:
                self.assertEqual(len(code), 21)
                row = model.objects.create(user_id=user.pk, code=code, name=code)
                self.assertEqual(model.objects.get(pk=row.pk, user_id=user.pk).code, code)
            with transaction.atomic(), self.assertRaises(IntegrityError):
                model.objects.create(user_id=user.pk, code='food', name='duplicate')
            model.objects.create(user_id=other.pk, code='food', name='other user')
            # Remove only test-created long values before narrowing to 20.
            model.objects.filter(user_id=user.pk, code__in=LONG_CODES).delete()

        reverted = self.migrate(B0, S0, ('ai_assistant', None))
        for name in ('ExpenseCategory', 'IncomeCategory', 'NeutralCategory'):
            model = reverted.get_model('bills', name)
            self.assertEqual(self.column(model._meta.db_table, 'code').internal_size, 20)
            self.assertEqual(model.objects.get(user_id=user.pk, code='food').name, 'existing')
        reapplied = self.migrate(M0, S0, ('ai_assistant', None))
        for name in ('ExpenseCategory', 'IncomeCategory', 'NeutralCategory'):
            self.assertEqual(self.column(reapplied.get_model('bills', name)._meta.db_table,
                                         'code').internal_size, 50)

    def test_m1_roundtrip_existing_defaults_decimal_and_ai_choice(self):
        old = self.migrate(M0, S0, ('ai_assistant', None))
        user = self.user(old)
        original = self.bill(old, user)
        new = self.migrate(M1, S0, ('ai_assistant', None))
        model = new.get_model('bills', 'BillRecord')
        row = model.objects.get(pk=original.pk, user_id=user.pk)
        self.assertEqual((row.ai_category_confirmed, row.ai_confidence, row.need_review),
                         (False, None, False))
        self.assertIn(('ai', 'AI记账'), model._meta.get_field('record_type').choices)
        confidence = model._meta.get_field('ai_confidence')
        self.assertEqual((confidence.max_digits, confidence.decimal_places, confidence.null),
                         (3, 2, True))
        row.record_type = 'ai'
        row.ai_category_confirmed = True
        row.ai_confidence = Decimal('0.85')
        row.need_review = True
        row.save()
        row.refresh_from_db()
        self.assertEqual(row.ai_confidence, Decimal('0.85'))
        row.record_type = 'manual'  # Keep the baseline valid before rollback.
        row.save()
        reverted = self.migrate(M0, S0, ('ai_assistant', None))
        self.assertIsNone(self.column('bills_billrecord', 'ai_confidence'))
        original = reverted.get_model('bills', 'BillRecord').objects.get(
            pk=original.pk, user_id=user.pk, is_deleted=False)
        self.assertEqual((original.amount, original.category, original.record_type),
                         (Decimal('38.20'), 'food', 'manual'))
        new = self.migrate(M1, S0, ('ai_assistant', None))
        row = new.get_model('bills', 'BillRecord').objects.get(pk=original.pk, user_id=user.pk)
        self.assertEqual((row.ai_category_confirmed, row.ai_confidence, row.need_review),
                         (False, None, False))

    def test_m2_roundtrip_existing_defaults_json_and_failure_reason(self):
        old = self.migrate(M1, S0, ('ai_assistant', None))
        user = self.user(old)
        suggestion = old.get_model('smart_suggestions', 'Suggestion').objects.create(
            user_id=user.pk, suggestion_type='other', content='existing content')
        feedback = old.get_model('smart_suggestions', 'SuggestionFeedback').objects.create(
            user_id=user.pk, suggestion_id=suggestion.pk, feedback_type='not_useful')
        new = self.migrate(M2, ('ai_assistant', None))
        model = new.get_model('smart_suggestions', 'Suggestion')
        row = model.objects.get(pk=suggestion.pk, user_id=user.pk)
        self.assertEqual((row.related_bill_ids, row.query_snapshot), ([], {}))
        row.related_bill_ids = [1, 2]
        row.query_snapshot = {'period': '2026-12', 'expense': '38.20'}
        row.save()
        row.refresh_from_db()
        self.assertEqual(row.related_bill_ids, [1, 2])
        self.assertEqual(row.query_snapshot['expense'], '38.20')
        reason_model = new.get_model('smart_suggestions', 'SuggestionFeedback')
        f = reason_model.objects.get(pk=feedback.pk, user_id=user.pk)
        self.assertEqual(f.failure_reason, '')
        self.assertEqual(len(reason_model._meta.get_field('failure_reason').choices), 6)
        f.failure_reason = '口径错误'
        f.save()
        reverted = self.migrate(M1, S0, ('ai_assistant', None))
        self.assertIsNone(self.column('smart_suggestions_suggestion', 'query_snapshot'))
        self.assertIsNone(self.column('smart_suggestions_suggestionfeedback', 'failure_reason'))
        self.assertEqual(reverted.get_model('smart_suggestions', 'Suggestion').objects.get(
            pk=suggestion.pk, user_id=user.pk).content, 'existing content')
        new = self.migrate(M2, ('ai_assistant', None))
        row = new.get_model('smart_suggestions', 'Suggestion').objects.get(
            pk=suggestion.pk, user_id=user.pk)
        self.assertEqual((row.related_bill_ids, row.query_snapshot), ([], {}))

    def test_m3_roundtrip_spec_fields_fixture_and_set_null(self):
        # M3 assumes the M1 bills schema; unwind later bills migrations explicitly.
        before = self.migrate(M1, M2, ('ai_assistant', None))
        for table in ('knowledge_docs', 'feedback_samples', 'qa_eval_samples'):
            self.assertNotIn(table, connection.introspection.table_names())
        user = self.user(before)
        original = self.bill(before, user)
        new = self.migrate(M3)
        knowledge = new.get_model('ai_assistant', 'KnowledgeDoc')
        feedback = new.get_model('ai_assistant', 'FeedbackSample')
        evaluation = new.get_model('ai_assistant', 'QaEvalSample')
        self.assertEqual({f.name for f in knowledge._meta.fields}, {
            'id', 'title', 'content', 'category_code', 'doc_type', 'updated_at'})
        self.assertEqual({f.name for f in feedback._meta.fields}, {
            'id', 'user', 'input_text', 'extracted_result', 'final_result',
            'sample_type', 'failure_reason', 'bill', 'created_at'})
        self.assertEqual({f.name for f in evaluation._meta.fields}, {
            'id', 'question', 'expected_intent', 'expected_fields',
            'expected_answer_type', 'sample_type', 'pass_status', 'notes'})
        self.assertEqual(knowledge._meta.db_table, 'knowledge_docs')
        self.assertEqual(feedback._meta.db_table, 'feedback_samples')
        self.assertEqual(evaluation._meta.db_table, 'qa_eval_samples')
        doc = knowledge.objects.create(title='奶茶别名', content='奶茶→food',
                                       doc_type='alias', category_code=None)
        doc.refresh_from_db()
        self.assertIsNone(doc.category_code)
        self.assertIsNotNone(doc.updated_at)
        sample = feedback.objects.create(user_id=user.pk, bill_id=original.pk,
            input_text='吃饭', extracted_result={'category': 'food'},
            final_result={'category': 'shopping'}, sample_type='分类',
            failure_reason='抽取错误')
        original_model = new.get_model('bills', 'BillRecord')
        original_model.objects.filter(pk=original.pk, user_id=user.pk,
                                      is_deleted=False).update(is_deleted=True)
        sample.refresh_from_db()
        self.assertEqual(sample.bill_id, original.pk)
        original_model.objects.filter(pk=original.pk, user_id=user.pk,
                                      is_deleted=True).delete()
        sample.refresh_from_db()
        self.assertIsNone(sample.bill_id)
        self.assertEqual(sample.extracted_result, {'category': 'food'})
        self.assertEqual(sample.final_result, {'category': 'shopping'})
        self.assertIsNotNone(sample.created_at)
        with patch('django.core.serializers.python.apps', new):
            call_command('loaddata', 'fixtures/eval_samples_p0.json', stdout=StringIO())
        self.assertEqual(evaluation.objects.count(), 4)
        self.assertEqual(evaluation.objects.get(pk=3).expected_fields['balance'], '1935.60')
        self.assertTrue(all(value is None for value in
                            evaluation.objects.values_list('pass_status', flat=True)))
        self.migrate(M2, ('ai_assistant', None))
        for table in ('knowledge_docs', 'feedback_samples', 'qa_eval_samples'):
            self.assertNotIn(table, connection.introspection.table_names())
        new = self.migrate(M3)
        for name in ('KnowledgeDoc', 'FeedbackSample', 'QaEvalSample'):
            self.assertEqual(new.get_model('ai_assistant', name).objects.count(), 0)
        with patch('django.core.serializers.python.apps', new):
            call_command('loaddata', 'fixtures/eval_samples_p0.json', stdout=StringIO())
        self.assertEqual(new.get_model('ai_assistant', 'QaEvalSample').objects.count(), 4)
