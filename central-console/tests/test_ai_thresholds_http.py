"""Actual localhost login->draft->approve->save->readback for AI thresholds on a temporary copy.
The real ai-trigger-rules.yaml keeps targets: []. No Bedrock, AWS, DB, K8s or external DNS is used.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
import copy
import hashlib
import http.client
from http_boundary_assertions import assert_header_refused
import json
import os
import shutil
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'central-console'))
from dbops_console import ai_thresholds
from dbops_console.auth import Auth, password_hash
from dbops_console.server import Server
from dbops_console.service import Service
from dbops_console.store import Store

RULES_REL = 'ai-agent/config/ai-trigger-rules.yaml'
VALIDATOR_REL = 'ai-agent/trigger/rules.py'
LOGIN_PW = 'Local-test-password-123'
LOOPBACK = {'127.0.0.1', 'localhost', '::1'}
ACCOUNT, REGION = '123456789012', 'ap-northeast-2'


def metric(identifier, series, rule_lines):
    labels = 'account_id="%s",region="%s",instance="{db}"' % (ACCOUNT, REGION)
    return ("      - id: %s\n"
            "        query: 'max by (account_id, region, instance) (%s{%s})'\n"
            "        timestamp_query: 'min by (account_id, region, instance) (%s_observed_at{%s})'\n"
            "        max_age_seconds: 120\n"
            "        comparison: previous_1m_average\n"
            "        rule:\n" % (identifier, series, labels, series, labels)
            + "".join("          %s\n" % line for line in rule_lines))


def target(db, metrics):
    block = ("  # TEST-ONLY target %s; never part of the real configuration\n"
             "  - server_id: \"%s/%s/%s\"\n"
             "    db_identifier: %s\n"
             "    context_selector: '{account_id=\"%s\",region=\"%s\",instance=\"%s\"}'\n"
             "    metrics:\n" % (db, ACCOUNT, REGION, db, db, ACCOUNT, REGION, db))
    return (block + "".join(metrics)).replace('{db}', db)


TARGET_A = target('test-db-a', [
    metric('cpu', 'test_cpu_percent', [
        'min: 10  # cpu upward gate', 'absolute: 70  # cpu absolute call threshold',
        'increase_percent: 500  # deliberately high so only absolute decides',
        'decrease_percent: 90', 'cooldown_seconds: 600', 'max: 95  # independent SNS alert only']),
    metric('connections', 'test_connections_count', [
        'min: 5', 'absolute: 800', 'increase_percent: 300', 'cooldown_seconds: 900',
        'max: 900  # connections SNS']),
    metric('qps', 'test_queries_rate', [
        'min: 100', 'absolute: 5000', 'increase_percent: 300', 'decrease_percent: 80',
        'cooldown_seconds: 3600  # qps cooldown']),
])
TARGET_B = target('test-db-b', [
    metric('cpu', 'test_cpu_percent', ['min: 10', 'absolute: 80', 'increase_percent: 400']),
    metric('connections', 'test_connections_count', ['absolute: 700', 'max: 950']),
    metric('qps', 'test_queries_rate', [
        'min: 50', 'increase_percent: 30  # qps rise', 'decrease_percent: 30  # qps drop',
        'cooldown_seconds: 1200']),
])

SIX = {
    'ai_trigger.targets[0].metrics[0].rule.min': 12.5,
    'ai_trigger.targets[0].metrics[0].rule.absolute': 50.5,
    'ai_trigger.targets[0].metrics[1].rule.max': 950.75,
    'ai_trigger.targets[0].metrics[2].rule.cooldown_seconds': 1800.5,
    'ai_trigger.targets[1].metrics[2].rule.increase_percent': 42.5,
    'ai_trigger.targets[1].metrics[2].rule.decrease_percent': 27.25,
}


def rule_path(key):
    i, j, name = ai_thresholds.KEY.fullmatch(key).groups()
    return int(i), int(j), name


class AIThresholdsHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original_bytes = (ROOT / RULES_REL).read_bytes()
        cls.external = []
        real_getaddrinfo = socket.getaddrinfo
        def guarded(host, *args, **kwargs):
            if str(host) not in LOOPBACK:
                cls.external.append(str(host))
                raise OSError('external name resolution is forbidden in this test')
            return real_getaddrinfo(host, *args, **kwargs)
        guard = patch('socket.getaddrinfo', guarded)
        guard.start()
        cls.addClassCleanup(guard.stop)
        cls.tmp = tempfile.TemporaryDirectory(dir=os.environ.get('DBOPS_TEST_TMP', str(Path.home() / '.aki/tmp')))
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.repo = cls.root / ROOT.name
        shutil.copytree(ROOT, cls.repo, ignore=shutil.ignore_patterns(
            'node_modules', '.git', '__pycache__', '.pytest_cache', 'private-state', 'dist'))
        original = cls.original_bytes.decode('utf-8')
        if original.count('\ntargets: []\n') != 1:
            raise AssertionError('real AI rules file is expected to declare exactly one empty targets list')
        cls.fixture_text = original.replace('\ntargets: []\n', '\ntargets:\n' + TARGET_A + TARGET_B, 1)
        cls.reordered_text = original.replace('\ntargets: []\n', '\ntargets:\n' + TARGET_B + TARGET_A, 1)
        cls.fixture_bytes = cls.fixture_text.encode('utf-8')
        cls.rules = cls.repo / RULES_REL
        cls.validator = cls.repo / VALIDATOR_REL
        cls.validator_bytes = cls.validator.read_bytes()
        cls.store = Store(cls.root / 'state/console.sqlite3', cls.repo)
        hashed = password_hash(LOGIN_PW)
        with cls.store.transaction() as db:
            for role in ('admin', 'viewer', 'editor', 'approver'):
                db.execute('INSERT INTO users VALUES(?,?,?)', (role, role, hashed))
        cls.app = Service(cls.repo, cls.store)
        cls.server = Server(('127.0.0.1', 0), cls.app, Auth(cls.store), cls.repo / 'central-console/web', 'http://127.0.0.1')
        cls.port = cls.server.server_address[1]
        cls.origin = 'http://127.0.0.1:' + str(cls.port)
        cls.server.origin = cls.origin
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.stop)
        cls.sessions = {}

    @classmethod
    def stop(cls):
        cls.server.shutdown(); cls.server.server_close(); cls.thread.join(3)

    def setUp(self):
        self.cookie, self.csrf = '', ''
        self.rules.write_bytes(self.fixture_bytes)
        self.validator.write_bytes(self.validator_bytes)
        self.login('admin')

    def tearDown(self):
        self.assertEqual(self.external, [], 'no external DNS lookup may happen')

    def request(self, method, path, doc=None, overrides=None, raw=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=30)
        headers = {'Origin': self.origin, 'Content-Type': 'application/json', 'Cookie': self.cookie, 'X-CSRF-Token': self.csrf}
        headers.update(overrides or {})
        headers = {k: v for k, v in headers.items() if v is not None}
        body = raw if raw is not None else (json.dumps(doc) if doc is not None else None)
        conn.request(method, path, body, headers)
        res = conn.getresponse(); status = res.status; hdr = dict(res.getheaders()); data = res.read(); conn.close()
        if 'application/json' in hdr.get('Content-Type', ''):
            data = json.loads(data)
        return status, data, hdr

    def login(self, role):
        if role not in self.sessions:
            status, result, headers = self.request('POST', '/api/login', {'username': role, 'password': LOGIN_PW}, {'Cookie': None, 'X-CSRF-Token': None})
            self.assertEqual(status, 200, result)
            self.sessions[role] = (headers['Set-Cookie'].split(';')[0], result['csrf_token'])
        self.cookie, self.csrf = self.sessions[role]

    def thresholds(self):
        status, body, _ = self.request('GET', '/api/ai-thresholds')
        self.assertEqual(status, 200, body)
        return body

    def change_doc(self, values, source_hash=None, revision=None):
        current = self.thresholds()
        return {'section': 'ai_thresholds',
                'payload': {'source_hash': current['data']['source_hash'] if source_hash is None else source_hash, 'values': values},
                'base_revision': current['revision'] if revision is None else revision,
                'reason': 'localhost AI threshold integration test'}

    def draft(self, values):
        status, body, _ = self.request('POST', '/api/changes', self.change_doc(values))
        self.assertEqual(status, 201, body)
        return body['change']

    def step(self, change, action, expected=200):
        status, body, _ = self.request('POST', '/api/changes/%s/%s' % (change['id'], action), {'reason': 'reviewed localhost AI threshold test'})
        self.assertEqual(status, expected, body)
        return body

    def save(self, change):
        self.step(change, 'approve')
        result = self.step(change, 'apply')['change']
        self.assertEqual(result['status'], 'saved_local')
        self.assertEqual(result['live_status'], 'not_applied')
        return result

    def rejected(self, values, expected=400):
        status, body, _ = self.request('POST', '/api/changes', self.change_doc(values))
        self.assertEqual(status, expected, (values, body))
        self.assertEqual(self.rules.read_bytes(), self.fixture_bytes)
        return body

    def field(self, data, key):
        i, j, name = rule_path(key)
        return next(f for f in data['targets'][i]['metrics'][j]['fields'] if f['name'] == name)

    def load_trigger_config(self, directory):
        sys.path.insert(0, str(self.repo / 'ai-agent'))
        try:
            from trigger import config
            from trigger.service import Service as TriggerService
            from trigger.store import Store as TriggerStore
        finally:
            sys.path.remove(str(self.repo / 'ai-agent'))
        return config.load(directory), TriggerService, TriggerStore

    def dispatch(self, label):
        """Run the saved YAML through config.load and the existing trigger Service.work with a fake runtime."""
        (cfg, exclusions, deep), TriggerService, TriggerStore = self.load_trigger_config(self.rules.parent)
        self.assertIs(cfg['enabled'], False)
        class FakeRuntime:
            def __init__(self):
                self.analyzed, self.notified = [], []
            def analyze(self, target, summary):
                self.analyzed.append((target['server_id'], summary))
                return {'fingerprint': 'test', 'findings': []}
            def notify(self, notice):
                self.notified.append(notice)
        runtime = FakeRuntime()
        sid = '%s/%s/test-db-a' % (ACCOUNT, REGION)
        t0 = 1800000000
        now = [t0]
        store = TriggerStore(self.root / ('trigger-%s.sqlite3' % label))
        service = TriggerService(cfg, exclusions, deep, store, None, runtime, clock=lambda: now[0])
        try:
            def frame(t, cpu):
                return {'server_id': sid, 'timestamp': t, 'values': {'cpu': cpu}, 'observed_at': {'cpu': t},
                        'raw_ref': {'selector': '{instance="test-db-a"}', 'start': t - 5, 'end': t}}
            self.assertEqual(service.engine.ingest(frame(t0, 40), t0), [])
            now[0] = t0 + 30
            self.assertEqual(service.engine.ingest(frame(t0 + 30, 60), t0 + 30), [])
            pending = (store.read(sid).get('pending') or {}).get('reasons', {})
            service.work(next(t for t in cfg['targets'] if t['server_id'] == sid))
            return runtime, pending
        finally:
            service.close()
            store.close()

    def test_00_real_configuration_has_no_targets(self):
        doc = yaml.safe_load(self.original_bytes.decode('utf-8'))
        self.assertEqual(doc['targets'], [])
        self.assertIs(doc['enabled'], False)
        (cfg, _, _), _, _ = self.load_trigger_config(ROOT / 'ai-agent/config')
        self.assertEqual(cfg['targets'], [])
        self.rules.write_bytes(self.original_bytes)
        data = self.thresholds()['data']
        self.assertEqual(data['targets'], [])
        self.assertIs(data['enabled'], False)

    def test_01_read_requires_session_and_rejects_query(self):
        self.login('viewer')
        data = self.thresholds()['data']
        self.assertEqual(len(data['targets']), 2)
        self.assertEqual(self.request('GET', '/api/ai-thresholds?target=0')[0], 400)
        self.assertEqual(self.request('GET', '/api/ai-thresholds', overrides={'Cookie': ''})[0], 401)
        self.assertEqual(self.request('GET', '/api/ai-thresholds', overrides={'Origin': 'http://evil.invalid'})[0], 403)

    def test_02_fixture_loads_and_exposes_only_declared_rule_fields(self):
        (cfg, _, _), _, _ = self.load_trigger_config(self.rules.parent)
        self.assertEqual([t['db_identifier'] for t in cfg['targets']], ['test-db-a', 'test-db-b'])
        self.assertIs(cfg['enabled'], False)
        data = self.thresholds()['data']
        self.assertEqual(data['source'], RULES_REL)
        self.assertEqual(data['source_hash'], hashlib.sha256(self.fixture_bytes).hexdigest())
        self.assertIs(data['enabled'], False)
        self.assertEqual(data['runtime_status'], 'unverified')
        self.assertEqual([[m['id'] for m in t['metrics']] for t in data['targets']], [['cpu', 'connections', 'qps']] * 2)
        doc = yaml.safe_load(self.fixture_text)
        for i, t in enumerate(data['targets']):
            for j, m in enumerate(t['metrics']):
                rule = doc['targets'][i]['metrics'][j]['rule']
                self.assertEqual(m['query'], doc['targets'][i]['metrics'][j]['query'])
                self.assertEqual([f['name'] for f in m['fields']], list(ai_thresholds.LABELS))
                for f in m['fields']:
                    self.assertEqual(f['declared'], f['name'] in rule, f['key'])
                    self.assertEqual(f['editable'], f['name'] in rule, f['key'])
                    self.assertEqual(f['value'], rule.get(f['name']))
        cpu = data['targets'][0]['metrics'][0]['fields']
        units = {f['name']: f['unit'] for f in cpu}
        self.assertEqual(units['absolute'], '조회 결과 단위')
        self.assertEqual(units['max'], '조회 결과 단위')
        self.assertEqual(units['increase_percent'], '%')
        self.assertIn('SNS', next(f for f in cpu if f['name'] == 'max')['description'])
        self.assertIn('Bedrock을 호출하지 않습니다', next(f for f in cpu if f['name'] == 'max')['description'])

    def test_03_six_decimal_fields_roundtrip_preserve_everything_else(self):
        before_doc = yaml.safe_load(self.fixture_text)
        change = self.draft(SIX)
        self.assertEqual(change['plan']['live_supported'], False)
        self.assertEqual(change['plan']['requires_redeploy'], True)
        self.assertEqual([f['path'] for f in self.store.get(change['id'])['files']], [RULES_REL])
        self.assertEqual(self.rules.read_bytes(), self.fixture_bytes, 'draft must not write')
        self.save(change)
        after_text = self.rules.read_bytes().decode('utf-8')
        expected = copy.deepcopy(before_doc)
        for key, value in SIX.items():
            i, j, name = rule_path(key)
            expected['targets'][i]['metrics'][j]['rule'][name] = value
        self.assertEqual(yaml.safe_load(after_text), expected)
        before_lines, after_lines = self.fixture_text.split('\n'), after_text.split('\n')
        self.assertEqual(len(before_lines), len(after_lines))
        changed = [n for n, (a, b) in enumerate(zip(before_lines, after_lines)) if a != b]
        self.assertEqual(len(changed), 6)
        for n in changed:
            a, b = before_lines[n], after_lines[n]
            self.assertEqual(a.split(':')[0], b.split(':')[0])
            if '#' in a:
                self.assertEqual(a[a.index('#'):], b[b.index('#'):])
        self.assertEqual([l for l in before_lines if l.lstrip().startswith('#')], [l for l in after_lines if l.lstrip().startswith('#')])
        self.assertIn('enabled: false', after_lines)
        data = self.thresholds()['data']
        for key, value in SIX.items():
            self.assertEqual(self.field(data, key)['value'], value)
        self.assertIs(data['enabled'], False)
        (cfg, _, _), _, _ = self.load_trigger_config(self.rules.parent)
        self.assertEqual(cfg['targets'][0]['metrics'][0]['rule']['absolute'], 50.5)

    def test_04_saved_yaml_changes_trigger_service_analyze_call(self):
        runtime, pending = self.dispatch('before')
        self.assertEqual(pending, {})
        self.assertEqual(runtime.analyzed, [])
        self.save(self.draft({'ai_trigger.targets[0].metrics[0].rule.absolute': 50}))
        runtime, pending = self.dispatch('after')
        self.assertEqual(sorted(pending), ['cpu'])
        self.assertEqual(pending['cpu']['types'], ['absolute'])
        self.assertEqual(len(runtime.analyzed), 1)
        self.assertEqual(runtime.analyzed[0][0], '%s/%s/test-db-a' % (ACCOUNT, REGION))
        self.assertFalse(any(n.get('kind') == 'max' for n in runtime.notified))
        self.assertIs(yaml.safe_load(self.rules.read_text(encoding='utf-8'))['enabled'], False)

    def test_05_role_boundaries(self):
        values = {'ai_trigger.targets[0].metrics[0].rule.absolute': 65.5}
        self.login('viewer')
        self.assertEqual(self.request('POST', '/api/changes', self.change_doc(values))[0], 403)
        self.login('approver')
        self.assertEqual(self.request('POST', '/api/changes', self.change_doc(values))[0], 403)
        self.login('editor')
        change = self.draft(values)
        self.step(change, 'approve', 403)
        self.step(change, 'apply', 403)
        self.login('viewer')
        self.step(change, 'approve', 403)
        self.login('approver')
        self.step(change, 'approve')
        self.step(change, 'apply', 403)
        self.login('editor')
        self.step(change, 'apply', 403)
        self.assertEqual(self.rules.read_bytes(), self.fixture_bytes)
        self.login('admin')
        self.step(change, 'apply')
        self.assertEqual(self.field(self.thresholds()['data'], 'ai_trigger.targets[0].metrics[0].rule.absolute')['value'], 65.5)

    def test_06_csrf_and_origin_are_enforced(self):
        doc = self.change_doc({'ai_trigger.targets[0].metrics[0].rule.absolute': 60})
        before = (self.store.revision(), self.store.changes(), self.store.audits(), self.rules.read_bytes())
        for overrides in ({'X-CSRF-Token': 'wrong'}, {'X-CSRF-Token': None}):
            status, body, _ = self.request('POST', '/api/changes', doc, overrides)
            self.assertEqual((status, body['error']['code']), (403, 'csrf_refused'), overrides)
        self.assertEqual((self.store.revision(), self.store.changes(), self.store.audits(), self.rules.read_bytes()), before)
        for overrides in ({'Origin': 'http://evil.invalid'}, {'Origin': None}, {'Sec-Fetch-Site': 'cross-site'}):
            assert_header_refused(self, '/api/changes', doc, overrides, unchanged_paths=(self.rules,))
        change = self.draft({'ai_trigger.targets[0].metrics[0].rule.absolute': 60})
        path = '/api/changes/%s/approve' % change['id']
        before_change = self.store.get(change['id'])
        status, body, _ = self.request('POST', path, {'reason': 'forged approval attempt'}, {'X-CSRF-Token': 'wrong'})
        self.assertEqual((status, body['error']['code']), (403, 'csrf_refused'))
        assert_header_refused(self, path, {'reason': 'forged approval attempt'}, {'Origin': 'http://evil.invalid'}, unchanged_paths=(self.rules,))
        self.assertEqual(self.store.get(change['id']), before_change)
        self.assertEqual(self.rules.read_bytes(), self.fixture_bytes)

    def test_07_invalid_values_and_keys_are_blocked(self):
        key = 'ai_trigger.targets[0].metrics[0].rule.'
        for values in ({key + 'absolute': True}, {key + 'absolute': -1}, {key + 'min': -0.5},
                       {key + 'increase_percent': 0}, {key + 'decrease_percent': 0}, {key + 'absolute': '50'},
                       {key + 'absolute': None}, {key + 'absolute': [50]},
                       {'ai_trigger.targets[1].metrics[0].rule.max': 90},
                       {'ai_trigger.targets[1].metrics[1].rule.min': 1},
                       {'ai_trigger.targets[0].metrics[0].query': 'up'},
                       {'ai_trigger.targets[0].metrics[0].rule.foo': 1},
                       {'ai_trigger.targets[0].server_id': 'x'},
                       {'ai_trigger.targets[0].metrics[0].max_age_seconds': 60},
                       {'ai_trigger.enabled': True},
                       {'ai_trigger.poll_seconds': 10},
                       {'ai_trigger.targets[2].metrics[0].rule.absolute': 50},
                       {'ai_trigger.targets[0].metrics[3].rule.absolute': 50},
                       {'ai_trigger.targets[-1].metrics[0].rule.absolute': 50},
                       {}):
            self.rejected(values)
        for raw_value in ('NaN', 'Infinity', '-Infinity'):
            doc = self.change_doc({})
            raw = json.dumps(doc).replace('"values": {}', '"values": {"%sabsolute": %s}' % (key, raw_value))
            self.assertEqual(self.request('POST', '/api/changes', raw=raw)[0], 400, raw_value)
        digest = hashlib.sha256(self.fixture_bytes).hexdigest()
        for value in (float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                ai_thresholds.plan(self.repo, {'source_hash': digest, 'values': {key + 'absolute': value}})
        for payload in ({'source_hash': digest}, {'source_hash': digest, 'values': {key + 'absolute': 50}, 'enabled': True},
                        {'source_hash': digest, 'values': {key + 'absolute': 50}, 'target': {'server_id': 'x'}}):
            status, _, _ = self.request('POST', '/api/changes', {**self.change_doc({}), 'payload': payload})
            self.assertEqual(status, 400, payload)
        self.assertEqual(self.rules.read_bytes(), self.fixture_bytes)
        self.assertEqual(len(self.thresholds()['data']['targets']), 2)

    def test_08_stale_hash_and_source_drift_before_draft(self):
        values = {'ai_trigger.targets[0].metrics[0].rule.absolute': 55}
        self.assertEqual(self.request('POST', '/api/changes', self.change_doc(values, source_hash='0' * 64))[0], 409)
        doc = self.change_doc(values)
        drifted = self.fixture_bytes + b'# external edit after read\n'
        self.rules.write_bytes(drifted)
        self.assertEqual(self.request('POST', '/api/changes', doc)[0], 409)
        self.assertEqual(self.rules.read_bytes(), drifted)

    def test_09_target_reorder_after_read_is_rejected(self):
        doc = self.change_doc({'ai_trigger.targets[0].metrics[0].rule.absolute': 55})
        reordered = self.reordered_text.encode('utf-8')
        self.rules.write_bytes(reordered)
        self.assertEqual(self.request('POST', '/api/changes', doc)[0], 409)
        self.assertEqual(self.rules.read_bytes(), reordered)
        self.assertEqual(self.thresholds()['data']['targets'][0]['db_identifier'], 'test-db-b')

    def test_10_drift_or_reorder_after_approval_blocks_save(self):
        for replacement in (self.fixture_bytes + b'# edited after approval\n', self.reordered_text.encode('utf-8')):
            self.rules.write_bytes(self.fixture_bytes)
            change = self.draft({'ai_trigger.targets[0].metrics[0].rule.absolute': 55})
            self.step(change, 'approve')
            self.rules.write_bytes(replacement)
            self.step(change, 'apply', 409)
            self.assertEqual(self.rules.read_bytes(), replacement)

    def test_11_validator_change_after_approval_blocks_save(self):
        change = self.draft({'ai_trigger.targets[0].metrics[0].rule.absolute': 55})
        self.step(change, 'approve')
        self.validator.write_bytes(self.validator_bytes + b'\n# validator changed after approval\n')
        body = self.step(change, 'apply', 409)
        self.assertEqual(body['error']['code'], 'plan_changed')
        self.assertEqual(self.rules.read_bytes(), self.fixture_bytes)

    def test_12_crlf_is_preserved(self):
        crlf = self.fixture_text.replace('\n', '\r\n').encode('utf-8')
        self.rules.write_bytes(crlf)
        self.save(self.draft({'ai_trigger.targets[0].metrics[0].rule.absolute': 66.5}))
        saved = self.rules.read_bytes()
        self.assertEqual(saved.count(b'\r\n'), crlf.count(b'\r\n'))
        self.assertEqual(saved.replace(b'\r\n', b'').count(b'\n'), 0)
        self.assertEqual(saved.replace(b'66.5', b'70'), crlf)

    def test_13_saved_change_is_not_deployed(self):
        change = self.save(self.draft({'ai_trigger.targets[0].metrics[0].rule.absolute': 58.5}))
        path = '/api/changes/%s/deploy' % change['id']
        status, body, _ = self.request('POST', path, {'reason': 'must not deploy from console'})
        self.assertEqual(status, 403, body)
        self.assertEqual(body['error']['code'], 'live_writes_disabled')
        calls = []
        def runner(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError('runner must not be called for ai_thresholds')
        saved = (self.app.live_enabled, self.app.live_writes_enabled, self.app.runner)
        self.app.live_enabled, self.app.live_writes_enabled, self.app.runner = True, True, runner
        try:
            status, body, _ = self.request('POST', path, {'reason': 'live gate open but section has no deploy plan'})
        finally:
            self.app.live_enabled, self.app.live_writes_enabled, self.app.runner = saved
        self.assertEqual(status, 409, body)
        self.assertEqual(body['error']['code'], 'deployment_plan_required')
        self.assertEqual(calls, [])
        stored = self.store.get(change['id'])
        self.assertEqual(stored['status'], 'saved_local')
        self.assertEqual(stored['live_status'], 'not_applied')
        self.assertFalse(self.app.live_enabled)
        self.assertFalse(self.app.live_writes_enabled)

    def test_99_real_configuration_untouched(self):
        self.assertEqual((ROOT / RULES_REL).read_bytes(), self.original_bytes)
        self.assertEqual(yaml.safe_load(self.original_bytes.decode('utf-8'))['targets'], [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
