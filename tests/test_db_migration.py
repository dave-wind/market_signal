"""Migration must reject ambiguous schemas and preserve public resource versions."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import MagicMock, patch

from market_signal import db_migration as migration, db_schema


def canonical_state():
    result = {}
    for name, table in db_schema.catalog().items():
        result[name] = {
            'engine': 'InnoDB', 'comment': table.comment, 'next_id': 1090, 'fks': [],
            'columns': [dict(COLUMN_NAME=column.name, COLUMN_TYPE=column.data_type,
                IS_NULLABLE='YES' if column.nullable else 'NO', COLUMN_DEFAULT=column.default,
                EXTRA='auto_increment' if column.name == 'id' else
                      'on update CURRENT_TIMESTAMP(6)' if column.name == 'update_time' else '',
                COLUMN_COMMENT=column.comment, ORDINAL_POSITION=index + 1)
                for index, column in enumerate(table.columns)],
            'indexes': {key: {'columns': fields, 'unique': key not in table.indexes}
                for key, fields in {'PRIMARY': ['id'], **table.unique, **table.indexes}.items()},
        }
    return result


class DatabaseMigrationTests(TestCase):
    def test_canonical_schema_needs_no_migration_or_second_backup(self):
        connection = MagicMock()
        with patch.object(migration, 'inspect', return_value=canonical_state()), \
                patch.object(db_schema, 'verify'), patch.object(migration, 'backup') as backup:
            result = migration.apply(connection, 'unused')
        self.assertTrue(result['already_applied'])
        backup.assert_not_called()

    def test_resource_column_rename_preserves_versions_and_next_sequence(self):
        state = canonical_state()
        resource = state['msr_v1_resource']
        resource['comment'] = db_schema.catalog()['msr_v1_resource'].marker
        resource['columns'][0]['COLUMN_NAME'] = 'revision_id'
        resource['indexes']['PRIMARY']['columns'] = ['revision_id']
        with patch.object(migration, 'inspect', return_value=state):
            plan = migration.plan(MagicMock())
        sql = '\n'.join(step.sql for step in plan.steps)
        self.assertIn('CHANGE COLUMN `revision_id` `id`', sql)
        self.assertIn('AUTO_INCREMENT=1090', sql)
        self.assertNotIn('ADD COLUMN `id`', sql)
        self.assertNotIn('DROP PRIMARY KEY', sql)

    def test_unknown_ownership_columns_and_business_types_fail_before_writes(self):
        original = canonical_state()
        cases = [('Unrecognized', lambda table: table.update(comment='another application')),
                 ('Unexpected columns', lambda table: table['columns'].append(
                     dict(table['columns'][0], COLUMN_NAME='external_field'))),
                 ('type conversion', lambda table: table['columns'][1].update(COLUMN_TYPE='varchar(7)'))]
        for message, mutate in cases:
            with self.subTest(message=message):
                state = deepcopy(original)
                mutate(state['msr_v1_resource'])
                connection = MagicMock()
                with patch.object(migration, 'inspect', return_value=state), \
                        self.assertRaisesRegex(RuntimeError, message):
                    migration.apply(connection, 'unused')
                connection.cursor.assert_not_called()

    def test_restore_never_writes_to_the_application_database(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = ('quant',)
        with patch.object(migration, 'verify_backup', return_value={'tables': {}}), \
                self.assertRaisesRegex(ValueError, 'isolated test databases'):
            migration.restore_isolated(connection, 'unused')
        self.assertEqual(cursor.execute.call_count, 1)

