from importlib import import_module
from types import SimpleNamespace

from django.db import connection
from django.test import TransactionTestCase


class T01LegacyMigrationTests(TransactionTestCase):
    """Exercise the authorized historic migration fix on an isolated test table."""

    def setUp(self):
        self.migration = import_module('notes.migrations.0009_auto_20260117_1718')
        self.table = 't01_note_legacy_migration'
        self.apps = SimpleNamespace(get_model=lambda *args: SimpleNamespace(
            _meta=SimpleNamespace(db_table=self.table)))
        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE t01_note_legacy_migration '
                           '(id INTEGER PRIMARY KEY, category VARCHAR(20) NOT NULL)')
            cursor.execute('INSERT INTO t01_note_legacy_migration (id, category) VALUES (%s, %s)',
                           [1, 'personal'])

    def tearDown(self):
        with connection.cursor() as cursor:
            cursor.execute('DROP TABLE t01_note_legacy_migration')

    def assert_preserved(self):
        with connection.cursor() as cursor:
            cursor.execute('SELECT category FROM t01_note_legacy_migration WHERE id=%s', [1])
            self.assertEqual(cursor.fetchone(), ('personal',))

    def test_clean_schema_forward_noop_and_reverse_forward_roundtrip(self):
        with connection.schema_editor() as editor:
            self.migration.remove_legacy_category(self.apps, editor)
            self.assertFalse(self.migration._has_legacy_column(self.apps, editor)[1])
            self.migration.restore_legacy_category(self.apps, editor)
            self.assertTrue(self.migration._has_legacy_column(self.apps, editor)[1])
            # Reverse operation is safe to repeat, preserving the original default.
            self.migration.restore_legacy_category(self.apps, editor)
            with connection.cursor() as cursor:
                cursor.execute('SELECT category_id FROM t01_note_legacy_migration WHERE id=%s', [1])
                self.assertEqual(cursor.fetchone(), ('other',))
            self.migration.remove_legacy_category(self.apps, editor)
            self.assertFalse(self.migration._has_legacy_column(self.apps, editor)[1])
        self.assert_preserved()

    def test_existing_legacy_column_is_removed_and_restorable(self):
        with connection.schema_editor() as editor:
            self.migration.restore_legacy_category(self.apps, editor)
            self.migration.remove_legacy_category(self.apps, editor)
            self.assertFalse(self.migration._has_legacy_column(self.apps, editor)[1])
            self.migration.restore_legacy_category(self.apps, editor)
            self.assertTrue(self.migration._has_legacy_column(self.apps, editor)[1])
        self.assert_preserved()
