"""Offline SQL contracts. SQLite in-memory fixtures, NOT live MySQL validation."""
from pathlib import Path
import re
import sqlite3
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CM = ROOT / 'custom-metrics/mysql'


def queries(tier):
    result = {}
    for doc in yaml.safe_load_all((CM / (tier + '.yaml')).read_text(encoding='utf-8')):
        if doc:
            result.update(doc)
    return result


ATTACH_FIXTURE_SCHEMAS = (
    "ATTACH DATABASE ':memory:' AS information_schema",
    "ATTACH DATABASE ':memory:' AS performance_schema",
)
MDL_TIME_EXPR_RE = re.compile(r'CASE WHEN COUNT\(\*\) = 0 THEN 0 ELSE MAX\(th.PROCESSLIST_TIME\) END')


def pending_value_select(expr):
    """SELECT over the fixture table for the collector's own MDL-time expression (validated against the pattern)."""
    if not MDL_TIME_EXPR_RE.fullmatch(expr):
        raise ValueError('unexpected MDL time expression')
    return ''.join(('SELECT ', expr, ' AS value FROM pending th'))


class CollectorEvidence(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        for attach in ATTACH_FIXTURE_SCHEMAS:
            self.db.execute(attach)

    def test_redo_disabled_and_absent_are_not_zero(self):
        self.db.execute('CREATE TABLE information_schema.innodb_metrics (NAME TEXT, STATUS TEXT, `COUNT` INTEGER)')
        self.db.executemany('INSERT INTO information_schema.innodb_metrics VALUES (?, ?, ?)', [
            ('log_waits', 'disabled', 77), ('log_writes', 'enabled', 0),
            ('log_write_requests', 'enabled', 10), ('os_log_pending_writes', 'unknown', 33)])
        row = self.db.execute(queries('realtime')['mysql_rt_innodb_redo_log']['query']).fetchone()
        self.assertIsNone(row['log_waits'])
        self.assertEqual(row['log_waits_enabled'], 0)
        self.assertEqual(row['log_writes'], 0)
        self.assertEqual(row['log_writes_enabled'], 1)
        self.assertEqual(row['log_write_requests'], 10)
        self.assertIsNone(row['log_checkpoint_age'])
        self.assertIsNone(row['log_checkpoint_age_enabled'])
        self.assertIsNone(row['os_log_pending_writes'])
        self.assertIsNone(row['os_log_pending_writes_enabled'])

    def test_prepared_statement_counters_preserve_missing(self):
        self.db.execute('CREATE TABLE performance_schema.global_status (VARIABLE_NAME TEXT, VARIABLE_VALUE INTEGER)')
        self.db.executemany('INSERT INTO performance_schema.global_status VALUES (?, ?)', [
            ('Com_stmt_prepare', 5), ('Com_stmt_execute', 8), ('Com_stmt_close', 0)])
        row = self.db.execute(queries('realtime')['mysql_rt_global_counters']['query']).fetchone()
        self.assertEqual(row['com_stmt_prepare'], 5)
        self.assertEqual(row['com_stmt_execute'], 8)
        self.assertEqual(row['com_stmt_close'], 0)
        self.assertIsNone(row['com_stmt_reprepare'])

    def test_unused_candidates_exclude_unique_and_both_fk_directions(self):
        self.db.executescript('''
        CREATE TABLE performance_schema.table_io_waits_summary_by_index_usage
          (OBJECT_SCHEMA TEXT, OBJECT_NAME TEXT, INDEX_NAME TEXT, COUNT_READ INTEGER, COUNT_WRITE INTEGER);
        CREATE TABLE information_schema.TABLES (TABLE_SCHEMA TEXT, TABLE_NAME TEXT, DATA_LENGTH INTEGER);
        CREATE TABLE information_schema.STATISTICS
          (TABLE_SCHEMA TEXT, TABLE_NAME TEXT, INDEX_NAME TEXT, NON_UNIQUE INTEGER);
        CREATE TABLE information_schema.KEY_COLUMN_USAGE
          (TABLE_SCHEMA TEXT, TABLE_NAME TEXT, REFERENCED_TABLE_SCHEMA TEXT, REFERENCED_TABLE_NAME TEXT);
        ''')
        for name, unique, reads in [('plain', 1, 0), ('unique_t', 0, 0), ('child', 1, 0),
                                    ('parent', 1, 0), ('active', 1, 1)]:
            self.db.execute('INSERT INTO performance_schema.table_io_waits_summary_by_index_usage VALUES (?, ?, ?, ?, ?)', ('app', name, 'idx', reads, 4))
            self.db.execute('INSERT INTO information_schema.TABLES VALUES (?, ?, ?)', ('app', name, 1048576))
            self.db.execute('INSERT INTO information_schema.STATISTICS VALUES (?, ?, ?, ?)', ('app', name, 'idx', unique))
        self.db.execute('INSERT INTO information_schema.KEY_COLUMN_USAGE VALUES (?, ?, ?, ?)', ('app', 'child', 'app', 'parent'))
        rows = self.db.execute(queries('deep')['mysql_deep_unused_indexes']['query']).fetchall()
        self.assertEqual([r['table_name'] for r in rows], ['plain'])
        for schema, name, index, nonunique in [('app', 'multi', 'unique_idx', 0),
                ('app', 'multi', 'regular_idx', 1), ('other', 'parent_x', 'idx', 1),
                ('app', 'parent_x', 'idx', 1)]:
            self.db.execute('INSERT INTO performance_schema.table_io_waits_summary_by_index_usage VALUES (?, ?, ?, 0, 4)', (schema, name, index))
            self.db.execute('INSERT INTO information_schema.STATISTICS VALUES (?, ?, ?, ?)', (schema, name, index, nonunique))
            if not self.db.execute('SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA=? AND TABLE_NAME=?', (schema, name)).fetchone():
                self.db.execute('INSERT INTO information_schema.TABLES VALUES (?, ?, 1048576)', (schema, name))
        self.db.execute('INSERT INTO information_schema.KEY_COLUMN_USAGE VALUES (?, ?, ?, ?)', ('app', 'child_x', 'other', 'parent_x'))
        rows = self.db.execute(queries('deep')['mysql_deep_unused_indexes']['query']).fetchall()
        self.assertEqual({(r['schema_name'], r['table_name'], r['index_name']) for r in rows},
                         {('app', 'plain', 'idx'), ('app', 'multi', 'regular_idx'), ('app', 'parent_x', 'idx')})

    def test_mdl_time_does_not_fill_missing_owner_with_zero(self):
        q = queries('realtime')['mysql_rt_metadata_lock_pending']['query']
        self.assertIn("COUNT(DISTINCT ml.OBJECT_TYPE, COALESCE(ml.OBJECT_SCHEMA, '')", q)
        self.assertNotIn('CONCAT(', q)
        expr = MDL_TIME_EXPR_RE.search(q).group()
        self.db.execute('CREATE TABLE pending(PROCESSLIST_TIME INTEGER)')
        sql = pending_value_select(expr)
        self.assertEqual(self.db.execute(sql).fetchone()['value'], 0)
        self.db.execute('INSERT INTO pending VALUES (NULL)')
        self.assertIsNone(self.db.execute(sql).fetchone()['value'])
        self.db.execute('INSERT INTO pending VALUES (8)')
        self.assertEqual(self.db.execute(sql).fetchone()['value'], 8)
        spec = queries('standard')['mysql_std_mdl_contention_by_type']
        self.assertNotIn('COALESCE(MAX(th.PROCESSLIST_TIME)', spec['query'])

    def test_wait_object_join_is_engine_bound(self):
        q = queries('standard')['mysql_std_lock_wait_objects']['query']
        self.assertIn('rl.ENGINE = w.ENGINE', q)
        self.assertIn('ORDER BY waiting_edges DESC, schema_name, table_name, index_name', q)
        self.db.executescript('''
        CREATE TABLE performance_schema.data_lock_waits
          (ENGINE TEXT, REQUESTING_ENGINE_LOCK_ID TEXT, BLOCKING_THREAD_ID INTEGER);
        CREATE TABLE performance_schema.data_locks
          (ENGINE TEXT, ENGINE_LOCK_ID TEXT, OBJECT_SCHEMA TEXT, OBJECT_NAME TEXT, INDEX_NAME TEXT);
        INSERT INTO performance_schema.data_lock_waits VALUES ('INNODB', 'same', 7);
        INSERT INTO performance_schema.data_locks VALUES ('INNODB', 'same', 'app', 'good', 'idx');
        INSERT INTO performance_schema.data_locks VALUES ('OTHER', 'same', 'app', 'wrong', 'idx');
        ''')
        rows = self.db.execute(q).fetchall()
        self.assertEqual([r['table_name'] for r in rows], ['good'])
        self.assertEqual(rows[0]['waiting_edges'], 1)

    def test_counter_and_topn_semantics(self):
        spec = queries('standard')['mysql_std_statement_attrib_by_user']
        for metric in spec['metrics']:
            name, meta = next(iter(metric.items()))
            self.assertEqual(meta['usage'], 'LABEL' if name == 'user_name' else 'COUNTER')
        self.assertIn('rows_examined DESC, user_name', spec['query'])
        source = (CM/'standard.yaml').read_text(encoding='utf-8')
        self.assertIn('digest가 없어 입증 불가', source)
        self.assertIn('통계 리셋', source)

    def test_generated_mapping_parity(self):
        for tier in ('realtime', 'standard', 'deep'):
            d = yaml.safe_load((CM/'sql-exporter'/(tier+'.yaml')).read_text(encoding='utf-8'))
            qmap = {x['query_name']: x['query'].strip() for x in d.get('queries', [])}
            expected = {}
            for name, spec in queries(tier).items():
                for metric in spec['metrics']:
                    column, meta = next(iter(metric.items()))
                    if meta['usage'] in ('COUNTER', 'GAUGE'):
                        expected[name+'_'+column] = (meta['usage'].lower(), spec['query'].strip())
            actual = {m['metric_name']: (m['type'], m.get('query', qmap.get(m.get('query_ref'), '')).strip()) for m in d['metrics']}
            self.assertEqual(expected, actual, tier)


if __name__ == '__main__':
    unittest.main(verbosity=2)
