"""Independent acceptance: actual scoped collector -> durable store -> actual SNS gateway,
with only DB driver and AWS clients replaced. No network or service DB is used.
"""
import copy
import io
import json
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from daily import collectors, engine, queries, reporting_config as rc, scoped_capture
from daily.config import DEFAULT_SENSITIVE_PATTERNS
from daily.reporting_schema import detail_changes
from daily.reporting_service import build, Service
from daily.reporting_store import Store
from test_daily_collectors import MYSQL_FULL

# 비교 결과에 노출되면 안 되는 가짜 값
OLD_LEAK = 'OldDoNotLeak'
NEW_LEAK = 'NewDoNotLeak'
CREATE_LEAK = 'NeverExposeMeEvenOnCreate'

TOPIC = 'arn:aws:sns:ap-northeast-2:123456789012:dbops-test'
KEY = 'arn:aws:kms:ap-northeast-2:123456789012:key/11111111-2222-3333-4444-555555555555'


class S3:
    def __init__(self):
        self.objects = {}
        self.puts = []

    def put_object(self, **kw):
        assert kw['ServerSideEncryption'] == 'aws:kms'
        assert kw['SSEKMSKeyId'] == KEY
        self.objects[kw['Key']] = kw
        self.puts.append(kw)
        return {'ServerSideEncryption': 'aws:kms', 'SSEKMSKeyId': KEY}

    def get_object(self, **kw):
        obj = self.objects[kw['Key']]
        return {'ServerSideEncryption': 'aws:kms', 'SSEKMSKeyId': KEY,
                'Metadata': obj['Metadata'], 'Body': io.BytesIO(obj['Body'])}

    def delete_object(self, **kw):
        self.objects.pop(kw['Key'], None)
        return {}


class SNS:
    def __init__(self):
        self.messages = []
        self.extra = False
        self.uncertain = False

    def get_topic_attributes(self, **kw):
        return {'Attributes': {'TopicArn': kw['TopicArn'], 'FifoTopic': 'false'}}

    def list_subscriptions_by_topic(self, **kw):
        topic = kw['TopicArn']
        rows = [{'Protocol': 'email', 'Endpoint': 'dba@example.com',
                 'SubscriptionArn': topic + ':confirmed'}]
        if self.extra:
            rows.append({'Protocol': 'email', 'Endpoint': 'unexpected@example.com',
                         'SubscriptionArn': topic + ':unexpected'})
        return {'Subscriptions': rows}

    def publish(self, **kw):
        self.messages.append(kw)
        if self.uncertain:
            raise TimeoutError('simulated response lost')
        return {'MessageId': 'fake-' + str(len(self.messages))}


class SQL:
    def __init__(self, owner, target, options):
        self.owner, self.target, self.options = owner, target, options
        self.node = target['server_id']
        self.by_sql = {sql.strip(): name for name, sql in queries.load('mysql').items()}
        self.probes = 0
        self.closed = False
        owner.clients.append(self)

    def rows(self, sql, params=None, *, database=None, max_rows=20000):
        name = self.by_sql[sql.strip()]
        self.owner.calls.append((self.node, self.options['capture_scopes'], name))
        if name == 'aurora_identity':
            self.probes += 1
            is_primary = self.node == self.owner.primary
            if self.owner.failover_during and self.options['capture_scopes'] == 'schema' and self.probes > 1:
                is_primary = False
            return [{'aurora_server_id': self.node, 'innodb_read_only': 0 if is_primary else 1}]
        if name == 'aurora_writer':
            is_primary = self.node == self.owner.primary
            if self.owner.failover_during and self.options['capture_scopes'] == 'schema' and self.probes > 1:
                is_primary = False
            return [{'server_id': self.node, 'session_id': 'MASTER_SESSION_ID' if is_primary else 'REPLICA'}]
        if self.owner.schema_denied and self.options['capture_scopes'] == 'schema' and name == 'columns':
            raise PermissionError('metadata permission denied')
        if name == 'parameters':
            return [{'variable_name': 'max_connections', 'value': str(self.owner.parameter)},
                    {'variable_name': 'master_password', 'value': 'DoNotExposeSecretValue!'}]
        result = copy.deepcopy(MYSQL_FULL.get(name, []))
        if self.owner.changed:
            if name == 'columns':
                result.append({'table_name': 'orders', 'column_name': 'delivery_type', 'ordinal_position': 3,
                               'column_type': 'varchar(20)', 'is_nullable': 'YES', 'column_default': None})
            if name == 'statistics':
                result.append({'table_name': 'orders', 'index_name': 'idx_delivery_type', 'seq_in_index': 1,
                               'column_name': 'delivery_type', 'non_unique': 1, 'index_type': 'BTREE'})
            if name == 'tables':
                result.append({'table_name': 'order_history', 'table_type': 'BASE TABLE', 'engine': 'InnoDB'})
        return result

    def close(self):
        self.closed = True


class Acceptance(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='daily-lead-')
        self.addCleanup(self.temp.cleanup)
        self.s3, self.sns = S3(), SNS()
        self.primary = 'writer'
        self.parameter = 500
        self.changed = self.schema_denied = self.failover_during = False
        self.clients, self.calls = [], []
        self.set_time('2026-11-10', '03:00')
        self.cfg = rc.default_document()
        self.cfg['storage'].update(bucket='dbops-test', prefix='grouped', kms_key_arn=KEY)
        for name in ('writer', 'reader'):
            node = rc.new_node_template()
            node.update(id=name, name=name, database='appdb', deployment='aurora', region='ap-northeast-2',
                        secret_id='fixture/'+name, endpoint={'host': name+'.example.invalid', 'port': 3306})
            self.cfg['nodes'].append(node)
        group = rc.new_schema_group_template()
        group.update(id='orders', name='orders', database='appdb', node_ids=['writer', 'reader'])
        self.cfg['schema_groups'] = [group]
        recipients = rc.new_recipient_group_template()
        recipients.update(id='operations', name='운영팀', topic_arn=TOPIC, emails=['dba@example.com'],
                          target_ids=['node:writer', 'node:reader', 'schema:orders'])
        self.cfg['recipient_groups'] = [recipients]
        self.cfg['enabled'] = True
        self.cfg = rc.validate(self.cfg)
        def factory(eng, target, options):
            self.assertEqual(eng, 'mysql')
            return SQL(self, target, options)
        self.capture = lambda node, component, **kw: scoped_capture.capture_component(
            node, component, client_factory=factory, **kw)
        self.probe = lambda node: scoped_capture.probe_node(node, client_factory=factory)
        self.service, self.store = build(self.cfg, self.temp.name, capture=self.capture, probe=self.probe,
                                         clock=lambda: self.now, s3_client=self.s3, sns_client=self.sns)
        self.addCleanup(self.store.close)
        self.patch_clock = patch.object(collectors, '_now', lambda: datetime.fromtimestamp(
            self.now, timezone.utc).isoformat())
        self.patch_clock.start()
        self.addCleanup(self.patch_clock.stop)

    def set_time(self, day, hm):
        self.now = datetime.fromisoformat(day+'T'+hm+':00+09:00').timestamp()

    def tick(self, day, hm):
        self.set_time(day, hm)
        self.service.tick(self.cfg)

    def day(self, day):
        self.tick(day, '03:00')
        self.tick(day, '04:00')

    def outcome(self, unit, day):
        return self.store.unit(unit, day)['body']['result']

    def test_end_to_end_named_changes_one_email_and_restart_dedup(self):
        self.day('2026-11-10')
        self.assertEqual(self.sns.messages, [])
        self.assertEqual(self.outcome('schema:orders', '2026-11-10')['status'], 'first_baseline')
        self.changed = True
        self.parameter = 800
        self.day('2026-11-11')
        self.assertEqual(len(self.sns.messages), 1)
        text = self.sns.messages[0]['Message']
        for value in ('max_connections', '500', '800', 'delivery_type', 'idx_delivery_type', 'order_history'):
            self.assertIn(value, text)
        self.assertNotIn('DoNotExposeSecretValue!', text)
        self.assertNotIn('Sup3rSecret!Passw0rd', json.dumps(self.store.journal_rows()))
        self.assertTrue(all(c.closed for c in self.clients))
        self.assertFalse(any(n == 'reader' and q == 'schemata' for n, _, q in self.calls))
        self.assertFalse(any(mode == 'parameters' and q == 'columns' for _, mode, q in self.calls))
        self.store.close()
        self.store = Store(Path(self.temp.name) / 'daily-reporting.db')
        self.addCleanup(self.store.close)
        self.service = Service(self.store, self.service.snapshots, self.service.sns,
                               capture=self.capture, probe=self.probe, clock=lambda: self.now)
        self.tick('2026-11-11', '05:00')
        self.day('2026-11-12')
        self.assertEqual(len(self.sns.messages), 1)
        self.assertEqual(self.store.outbox('operations', '2026-11-12')['status'], 'suppressed')

    def test_primary_switch_preserves_schema_history_and_node_isolation(self):
        self.day('2026-11-10')
        self.primary = 'reader'
        self.changed = True
        self.day('2026-11-11')
        outcome = self.outcome('schema:orders', '2026-11-11')
        self.assertEqual(outcome['current']['node_id'], 'reader')
        self.assertEqual(outcome['status'], 'changed')
        self.assertEqual(outcome['scopes'][0]['baseline_date'], '2026-11-10')
        self.assertEqual(self.outcome('node:reader', '2026-11-11')['status'], 'no_change')

    def test_partial_failure_not_delete_and_last_good_baseline(self):
        self.day('2026-11-10')
        self.schema_denied = True
        self.day('2026-11-11')
        result = self.outcome('schema:orders', '2026-11-11')
        self.assertEqual(result['status'], 'attention')
        self.assertFalse(any(s.get('changes', {}).get('removed') for s in result['scopes']))
        self.assertEqual(len(self.sns.messages), 1)
        self.schema_denied = False
        self.changed = True
        self.day('2026-11-12')
        result = self.outcome('schema:orders', '2026-11-12')
        self.assertEqual(result['scopes'][0]['baseline_date'], '2026-11-10')
        self.assertIn('2026-11-09T18:00:00', self.sns.messages[-1]['Message'])

    def test_failover_during_capture_is_attention_not_baseline(self):
        self.failover_during = True
        self.day('2026-11-10')
        self.assertEqual(self.outcome('schema:orders', '2026-11-10')['status'], 'attention')
        self.assertFalse(any(k.startswith('schema|') for k in self.store.histories()))
        self.assertEqual(len(self.sns.messages), 1)

    def test_audience_drift_blocks_and_uncertain_is_not_retried(self):
        self.day('2026-11-10')
        self.changed = True
        self.sns.extra = True
        self.day('2026-11-11')
        self.assertEqual(self.store.outbox('operations', '2026-11-11')['status'], 'blocked')
        self.assertEqual(len(self.sns.messages), 0)
        self.sns.extra = False
        self.sns.uncertain = True
        self.tick('2026-11-11', '06:00')
        self.assertEqual(self.store.outbox('operations', '2026-11-11')['status'], 'uncertain')
        self.tick('2026-11-11', '07:00')
        self.assertEqual(len(self.sns.messages), 1)

    def test_group_targets_are_separate(self):
        second = copy.deepcopy(self.cfg['recipient_groups'][0])
        second.update(id='schema-only', name='스키마팀', topic_arn=TOPIC+'-schema', target_ids=['schema:orders'])
        self.cfg['recipient_groups'].append(second)
        self.cfg = rc.validate(self.cfg)
        self.day('2026-11-10')
        self.changed = True
        self.parameter = 800
        self.day('2026-11-11')
        self.assertEqual(len(self.sns.messages), 2)
        only = next(m['Message'] for m in self.sns.messages if m['TopicArn'].endswith('-schema'))
        self.assertNotIn('max_connections', only)
        self.assertNotIn('[node:writer]', only)
        self.assertIn('idx_delivery_type', only)


    def test_new_group_never_receives_historical_reports(self):
        self.day('2026-11-10')
        self.changed = True
        self.day('2026-11-11')
        second = copy.deepcopy(self.cfg['recipient_groups'][0])
        second.update(id='new-team', name='신규 팀', topic_arn=TOPIC+'-new')
        self.cfg['recipient_groups'].append(second)
        self.cfg = rc.validate(self.cfg)
        self.day('2026-11-12')
        self.assertEqual(len(self.sns.messages), 1)
        self.assertIsNone(self.store.outbox('new-team', '2026-11-11'))

    def test_same_day_target_mutation_never_relabels_old_capture(self):
        self.day('2026-11-10')
        self.changed = True
        self.tick('2026-11-11', '03:00')
        self.cfg['nodes'][0]['endpoint']['host'] = 'different.example.invalid'
        self.cfg['nodes'][0]['name'] = 'newly configured server'
        self.cfg = rc.validate(self.cfg)
        self.tick('2026-11-11', '04:00')
        entries = self.service.entries_for(self.cfg, self.cfg['recipient_groups'][0], '2026-11-11')
        shown = next(e for e in entries if e['target'] == 'node:writer')['result']
        self.assertEqual(shown['status'], 'attention')
        self.assertIn('target_config_changed', json.dumps(shown))
        self.assertFalse(shown['scopes'])




    def test_unclosed_previous_day_never_uses_new_recipient_group(self):
        self.day('2026-11-10')
        self.changed = True
        self.tick('2026-11-11', '03:00')
        second = copy.deepcopy(self.cfg['recipient_groups'][0])
        second.update(id='new-team', name='new team', topic_arn=TOPIC+'-new')
        self.cfg['recipient_groups'].append(second)
        self.cfg = rc.validate(self.cfg)
        self.tick('2026-11-12', '03:00')
        self.assertIsNone(self.store.outbox('new-team', '2026-11-11'))
        self.assertFalse(any(m['TopicArn'].endswith('-new') for m in self.sns.messages))

    def test_capture_crossing_report_deadline_does_not_advance_baseline(self):
        original = self.capture
        def slow_capture(node, component, **kw):
            result = original(node, component, **kw)
            self.now += 4000
            return result
        self.service.capture = slow_capture
        self.tick('2026-11-10', '03:00')
        self.assertEqual(self.store.histories(), {})
        self.tick('2026-11-10', '05:00')
        results = self.service.entries_for(self.cfg, self.cfg['recipient_groups'][0], '2026-11-10')
        self.assertTrue(all(e['result']['status'] == 'attention' for e in results))
        self.assertEqual(len(self.sns.messages), 1)



    def test_same_day_recollect_preserves_original_snapshot_bytes(self):
        self.tick('2026-11-10', '03:00')
        first = self.outcome('node:writer', '2026-11-10')['current']
        original = self.service.snapshots.get(first['key'], first['digest'])
        self.parameter = 900
        self.cfg['nodes'][0]['endpoint']['host'] = 'new.example.invalid'
        self.cfg = rc.validate(self.cfg)
        self.tick('2026-11-10', '03:20')
        second = self.outcome('node:writer', '2026-11-10')['current']
        self.assertNotEqual(first['key'], second['key'])
        self.assertEqual(self.service.snapshots.get(first['key'], first['digest']), original)
        self.assertNotEqual(first['digest'], second['digest'])


class DetailTests(unittest.TestCase):
    def compare(self, before, after, limit=200, complete=True):
        def snap(objects):
            return {'objects': objects, 'parameters': {}, 'coverage': {
                'database=app': {'complete': complete}}, 'engine': 'mysql', 'schema_version': 1,
                'captured_at': '2026-11-12T00:00:00+00:00', 'errors': []}
        a, b = snap(before), snap(after)
        redactor = engine.Redactor([re.compile(p) for p in DEFAULT_SENSITIVE_PATTERNS], [], 256)
        bases = {'database=app': {'date': '2026-11-11', 'snapshot': a}}
        original = engine.compare(b, bases, redactor, limit)
        return detail_changes(original, b, bases, redactor, limit)

    def test_index_delete_column_type_and_add_have_names(self):
        a = {'table:app.orders': {'scope': 'database=app', 'kind': 'table',
             'columns': [{'name': 'id', 'type': 'int'}], 'indexes': {'idx_old': {'columns': ['id']}}}}
        b = copy.deepcopy(a)
        b['table:app.orders']['columns'][0]['type'] = 'bigint'
        b['table:app.orders']['columns'].append({'name': 'added', 'type': 'text'})
        b['table:app.orders']['indexes'] = {'idx_new': {'columns': ['id']}}
        section = self.compare(a, b)['scopes']['database=app']
        self.assertTrue(any('idx_old' in x['name'] for x in section['removed']))
        self.assertTrue(any('idx_new' in x['name'] for x in section['added']))
        self.assertTrue(any('added' in x['name'] for x in section['added']))
        self.assertTrue(any(x['previous'] == 'int' and x['current'] == 'bigint' for x in section['changed']))

    def test_named_list_reordering_not_false_schema_change(self):
        a = {'table:app.t': {'scope': 'database=app', 'columns': [{'name': 'a'}, {'name': 'b'}]}}
        b = copy.deepcopy(a)
        b['table:app.t']['columns'].reverse()
        self.assertFalse(self.compare(a, b)['changed'])

    def test_incomplete_scope_is_never_expanded_as_deletion(self):
        a = {'table:app.t': {'scope': 'database=app', 'columns': []}}
        result = self.compare(a, {}, complete=False)
        self.assertEqual(result['scopes'], {})
        self.assertFalse(result['changed'])

    def test_budget_and_sensitive_nested_fields(self):
        a = {'table:app.t': {'scope': 'database=app', 'password': OLD_LEAK}}
        b = {'table:app.t': {'scope': 'database=app', 'password': NEW_LEAK}}
        result = self.compare(a, b)
        self.assertNotIn('DoNotLeak', json.dumps(result))
        b['table:app.t']['indexes'] = {f'idx_{n}': {'columns': ['id']} for n in range(500)}
        a['table:app.t']['indexes'] = {}
        result = self.compare(a, b, limit=5)['scopes']['database=app']
        self.assertEqual(sum(len(result[k]) for k in ('added', 'removed', 'changed')), 5)
        self.assertEqual(result['omitted_count'], 496)


    def test_new_object_nested_sensitive_fields_are_redacted(self):
        result = self.compare({}, {'table:app.new': {'scope': 'database=app',
                              'metadata': {'password': CREATE_LEAK}}})
        self.assertNotIn('NeverExposeMeEvenOnCreate', json.dumps(result))
