"""Actual localhost login->draft->approve->save->readback for new custom script registration on a temporary copy.
No AWS, DB, K8s, Bedrock or external DNS is used; credentials are test-only and never printed.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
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

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'central-console'))
from dbops_console import script_assignments as SA
from dbops_console.auth import Auth, password_hash
from dbops_console.server import Server
from dbops_console.service import Service
from dbops_console.store import Store

LOGIN_PW = 'Local-test-password-123'
LOOPBACK = {'127.0.0.1', 'localhost', '::1'}
ENDPOINT = '/api/script-registration'
CONFIG = 'custom-metrics/script-assignments.yaml'
GENERATOR = 'scripts/lib/dbops_assignments.py'
VALIDATOR = 'central-console/dbops_console/custom_scripts.py'
IGNORE = shutil.ignore_patterns('node_modules', '.git', '__pycache__', '.pytest_cache', 'private-state', 'dist')


def metric(column, usage):
    return {'column': column, 'usage': usage, 'description': 'localhost registration test column'}


CASES = {
    'mysql': ('standard', 'aki_http_mysql_threads',
              "SELECT VARIABLE_NAME AS reg_name, VARIABLE_VALUE AS reg_value FROM performance_schema.global_status "
              "WHERE VARIABLE_NAME = 'Threads_connected'", [metric('reg_name', 'LABEL'), metric('reg_value', 'GAUGE')]),
    'postgresql': ('deep', 'aki_http_pg_commits',
                   'WITH s AS (SELECT datname, xact_commit FROM pg_stat_database WHERE datname IS NOT NULL) '
                   'SELECT datname AS reg_db, xact_commit AS reg_commits FROM s',
                   [metric('reg_db', 'LABEL'), metric('reg_commits', 'COUNTER')]),
    'sqlserver': ('realtime', 'aki_http_mssql_sessions',
                  'SELECT status AS reg_status, COUNT(*) AS reg_sessions FROM sys.dm_exec_sessions '
                  'WHERE is_user_process = 1 GROUP BY status', [metric('reg_status', 'LABEL'), metric('reg_sessions', 'GAUGE')]),
    'oracle': ('standard', 'aki_http_ora_waits',
               "SELECT wait_class AS reg_class, COUNT(*) AS reg_waiting FROM v$session WHERE type = 'USER' GROUP BY wait_class",
               [metric('reg_class', 'LABEL'), metric('reg_waiting', 'GAUGE')]),
}


def digest_tree(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(root).rglob('*')) if p.is_file()}


class ScriptRegistrationHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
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
        cls.original_sources = digest_tree(ROOT / 'custom-metrics')
        cls.original_config_exists = (ROOT / CONFIG).exists()
        cls.tmp = tempfile.TemporaryDirectory(dir=os.environ.get('DBOPS_TEST_TMP', str(Path.home() / '.aki/tmp')))
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.repo = cls.root / ROOT.name
        shutil.copytree(ROOT, cls.repo, ignore=IGNORE)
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
        for rel in ('custom-metrics', 'scripts'):
            shutil.rmtree(self.repo / rel)
            shutil.copytree(ROOT / rel, self.repo / rel, ignore=IGNORE)
        self.cookie, self.csrf = '', ''
        self.login('admin')

    def tearDown(self):
        self.assertEqual(self.external, [], 'no external DNS lookup may happen')

    def request(self, method, path, doc=None, overrides=None, raw=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
        headers = {'Origin': self.origin, 'Content-Type': 'application/json', 'Cookie': self.cookie, 'X-CSRF-Token': self.csrf}
        headers.update(overrides or {})
        headers = {k: v for k, v in headers.items() if v is not None}
        body = raw if raw is not None else (json.dumps(doc) if doc is not None else None)
        conn.request(method, path, body, headers)
        res = conn.getresponse(); status = res.status; hdr = dict(res.getheaders()); data = res.read(); conn.close()
        self.assertNotIn(LOGIN_PW.encode(), data, 'responses must never echo credentials')
        if 'application/json' in hdr.get('Content-Type', ''):
            data = json.loads(data)
        return status, data, hdr

    def login(self, role):
        if role not in self.sessions:
            status, result, headers = self.request('POST', '/api/login', {'username': role, 'password': LOGIN_PW},
                                                   {'Cookie': None, 'X-CSRF-Token': None})
            self.assertEqual(status, 200, result)
            self.sessions[role] = (headers['Set-Cookie'].split(';')[0], result['csrf_token'])
        self.cookie, self.csrf = self.sessions[role]

    def registration(self):
        status, body, _ = self.request('GET', ENDPOINT)
        self.assertEqual(status, 200, body)
        self.assertEqual(set(body), {'revision', 'data'})
        return body

    def payload(self, engine, **override):
        tier, name, query, metrics = CASES[engine]
        doc = {'engine': engine, 'tier': tier, 'name': name, 'query': query, 'metrics': [dict(x) for x in metrics],
               'enabled': False, 'source_hash': self.registration()['data']['source_hash']}
        doc.update(override)
        return doc

    def change_doc(self, payload, revision=None):
        return {'section': 'script_registration', 'payload': payload,
                'base_revision': self.registration()['revision'] if revision is None else revision,
                'reason': 'localhost script registration integration test'}

    def draft(self, payload, expected=201):
        status, body, _ = self.request('POST', '/api/changes', self.change_doc(payload))
        self.assertEqual(status, expected, body)
        return body.get('change') if expected == 201 else body

    def step(self, change, action, expected=200):
        status, body, _ = self.request('POST', '/api/changes/%s/%s' % (change['id'], action),
                                       {'reason': 'reviewed localhost registration test'})
        self.assertEqual(status, expected, body)
        return body

    def save(self, change):
        self.step(change, 'approve')
        result = self.step(change, 'apply')['change']
        self.assertEqual(result['status'], 'saved_local')
        self.assertEqual(result['live_status'], 'not_applied')
        return result

    def rejected(self, payload, expected=400):
        before = digest_tree(self.repo / 'custom-metrics')
        status, body, _ = self.request('POST', '/api/changes', self.change_doc(payload))
        self.assertEqual(status, expected, (str(payload)[:200], body))
        self.assertEqual(digest_tree(self.repo / 'custom-metrics'), before)
        return body

    def labels(self, engine):
        return [i for i in SA.read(self.repo)['items'] if i['engine'] == engine and i['label'].startswith(CASES[engine][1])]

    def test_00_read_contract_and_boundaries(self):
        self.login('viewer')
        revision, audits = self.store.revision(), len(self.store.audits())
        body = self.registration()
        data = body['data']
        self.assertRegex(data['source_hash'], r'^[0-9a-f]{64}$')
        engines = {row['engine']: row for row in data['engines']}
        for engine in CASES:
            self.assertIs(engines[engine]['supported'], True)
        self.assertTrue(all(row['supported'] is False and row['reason'] for e, row in engines.items() if e not in CASES))
        self.assertTrue(data['notes'])
        self.assertEqual(self.request('GET', ENDPOINT + '?engine=mysql')[0], 400)
        self.assertEqual(self.request('GET', ENDPOINT, overrides={'Cookie': ''})[0], 401)
        self.assertEqual(self.request('GET', ENDPOINT, overrides={'Origin': 'http://evil.invalid'})[0], 403)
        self.assertEqual((revision, audits), (self.store.revision(), len(self.store.audits())), 'read must not mutate')

    def test_01_four_engines_default_disabled_save_and_refresh(self):
        for engine, (tier, name, _, _) in CASES.items():
            with self.subTest(engine=engine):
                before_hash = self.registration()['data']['source_hash']
                before = digest_tree(self.repo / 'custom-metrics')
                change = self.draft(self.payload(engine))
                self.assertIs(change['plan'].get('live_supported'), False)
                self.assertEqual(digest_tree(self.repo / 'custom-metrics'), before, 'draft must not write')
                stored = self.store.get(change['id'])
                paths = {f['path'] for f in stored['files']}
                self.assertIn(SA._gen(self.repo).tier_source(engine, tier)[0], paths)
                self.assertIn(CONFIG, paths)
                self.save(change)
                after_hash = self.registration()['data']['source_hash']
                self.assertNotEqual(after_hash, before_hash)
                items = self.labels(engine)
                self.assertTrue(items)
                self.assertTrue(all((i['source_tier'], i['tier'], i['enabled']) == (tier, tier, False) for i in items))
                for f in stored['files']:
                    self.assertEqual((self.repo / f['path']).read_text(encoding='utf-8'), f['after_text'])
                self.rejected(self.payload(engine))
        status, scripts, _ = self.request('GET', '/api/scripts')
        self.assertEqual(status, 200, scripts)

    def test_02_enabled_mysql_regenerates_output_and_preserves_others(self):
        snapshot = digest_tree(self.repo / 'custom-metrics')
        change = self.save(self.draft(self.payload('mysql', enabled=True)))
        files = {f['path']: f for f in self.store.get(change['id'])['files']}
        self.assertIn('custom-metrics/mysql/standard.yaml', files)
        self.assertIn('custom-metrics/mysql/sql-exporter/standard.yaml', files)
        self.assertNotIn(CONFIG, files)
        generated = (self.repo / 'custom-metrics/mysql/sql-exporter/standard.yaml').read_text(encoding='utf-8')
        self.assertIn('aki_http_mysql_threads_reg_value', generated)
        source = files['custom-metrics/mysql/standard.yaml']
        old = [l for l in source['before_text'].splitlines() if l.strip()]
        it = iter(source['after_text'].splitlines())
        self.assertTrue(all(any(l == o for o in it) for l in old), 'existing lines/comments preserved')
        after = digest_tree(self.repo / 'custom-metrics')
        touched = {p[len('custom-metrics/'):] for p in files}
        self.assertEqual({k: v for k, v in after.items() if k not in touched},
                         {k: v for k, v in snapshot.items() if k not in touched})
        self.assertEqual([(i['tier'], i['enabled']) for i in self.labels('mysql')], [('standard', True)])

    def test_03_role_boundaries(self):
        payload = self.payload('sqlserver')
        for role in ('viewer', 'approver'):
            self.login(role)
            self.assertEqual(self.request('POST', '/api/changes', self.change_doc(payload))[0], 403, role)
        self.login('editor')
        change = self.draft(payload)
        self.step(change, 'approve', 403)
        self.step(change, 'apply', 403)
        self.login('viewer')
        self.step(change, 'approve', 403)
        self.login('approver')
        self.step(change, 'approve')
        self.step(change, 'apply', 403)
        self.login('editor')
        self.step(change, 'apply', 403)
        self.assertEqual(self.labels('sqlserver'), [])
        self.login('admin')
        self.step(change, 'apply')
        self.assertTrue(self.labels('sqlserver'))

    def test_04_csrf_and_origin_are_enforced(self):
        doc = self.change_doc(self.payload('oracle'))
        sources = digest_tree(self.repo / 'custom-metrics')
        before = (self.store.revision(), self.store.changes(), self.store.audits())
        for overrides in ({'X-CSRF-Token': 'wrong'}, {'X-CSRF-Token': None}, {'Cookie': ''}):
            status, body, _ = self.request('POST', '/api/changes', doc, overrides)
            expected = (401, 'unauthorized') if 'Cookie' in overrides else (403, 'csrf_refused')
            self.assertEqual((status, body['error']['code']), expected, overrides)
        self.assertEqual((self.store.revision(), self.store.changes(), self.store.audits()), before)
        for overrides in ({'Origin': 'http://evil.invalid'}, {'Origin': None}, {'Sec-Fetch-Site': 'cross-site'}):
            assert_header_refused(self, '/api/changes', doc, overrides)
        self.assertEqual(digest_tree(self.repo / 'custom-metrics'), sources)
        change = self.draft(self.payload('oracle'))
        before_change = self.store.get(change['id'])
        for action in ('approve', 'apply'):
            path = '/api/changes/%s/%s' % (change['id'], action)
            status, body, _ = self.request('POST', path, {'reason': 'forged request attempt'}, {'X-CSRF-Token': 'wrong'})
            self.assertEqual((status, body['error']['code']), (403, 'csrf_refused'), action)
            assert_header_refused(self, path, {'reason': 'forged request attempt'}, {'Origin': 'http://evil.invalid'})
            self.assertEqual(self.store.get(change['id']), before_change)
        self.assertEqual(digest_tree(self.repo / 'custom-metrics'), sources)
        self.assertEqual(self.labels('oracle'), [])

    def test_05_invalid_payloads_are_400_not_500(self):
        base = self.payload('mysql')
        cases = [
            {**base, 'engine': 'redis'}, {**base, 'engine': 'dynamodb'}, {**base, 'engine': '../mysql'},
            {**base, 'engine': ['mysql']}, {**base, 'engine': {'name': 'mysql'}}, {**base, 'engine': None},
            {**base, 'tier': 'hourly'}, {**base, 'tier': ['standard']}, {**base, 'tier': {'a': 1}},
            {**base, 'name': '../evil'}, {**base, 'name': 'a' * 51}, {**base, 'name': ['x']}, {**base, 'name': {'x': 1}},
            {**base, 'name': 12}, {**base, 'query': 'DELETE FROM t'}, {**base, 'query': 'SHOW STATUS'},
            {**base, 'query': 'SELECT 1 AS reg_value; SELECT 2 AS reg_name'}, {**base, 'query': ['SELECT 1']},
            {**base, 'query': {'sql': 'SELECT 1'}}, {**base, 'query': 1},
            {**base, 'metrics': []}, {**base, 'metrics': 'reg_value'}, {**base, 'metrics': {'reg_value': 'GAUGE'}},
            {**base, 'metrics': [None]}, {**base, 'metrics': [['reg_value', 'GAUGE']]}, {**base, 'metrics': [1]},
            {**base, 'metrics': [{'column': ['x'], 'usage': 'GAUGE', 'description': 'd'}]},
            {**base, 'metrics': [{'column': 'reg_value', 'usage': ['GAUGE'], 'description': 'd'}]},
            {**base, 'metrics': [{'column': 'reg_value', 'usage': 'GAUGE', 'description': {'x': 1}}]},
            {**base, 'metrics': [metric('reg_name', 'LABEL')]}, {**base, 'metrics': [metric('reg_value', 'HISTOGRAM')]},
            {**base, 'metrics': [metric('c%02d' % i, 'GAUGE') for i in range(17)]},
            {**base, 'metrics': [metric('c' * 65, 'GAUGE')]},
            {**base, 'name': 'aki_name\n'}, {**base, 'name': 'Aki_name'},
            {**base, 'metrics': [metric('reg_name', 'LABEL'), metric('reg_value\n', 'GAUGE')]},
            {**base, 'metrics': [metric('reg_name', 'LABEL'), {**metric('reg_value', 'GAUGE'), 'description': 'd' * 201}]},
            {**base, 'enabled': 'false'}, {**base, 'enabled': 0}, {**base, 'enabled': None}, {**base, 'enabled': []},
            {**base, 'source_hash': ['x']}, {**base, 'source_hash': None}, {**base, 'source_hash': ''},
            {**base, 'path': 'custom-metrics/mysql/standard.yaml'}, {**base, 'command': 'id'},
            {k: v for k, v in base.items() if k != 'enabled'}, {k: v for k, v in base.items() if k != 'tier'},
            {k: v for k, v in base.items() if k != 'metrics'}, {},
        ]
        for payload in cases:
            body = self.rejected(payload)
            self.assertIn('error', body)
        for raw_payload in ('[]', '"x"', '1', 'null'):
            raw = json.dumps(self.change_doc({})).replace('"payload": {}', '"payload": %s' % raw_payload)
            self.assertEqual(self.request('POST', '/api/changes', raw=raw)[0], 400, raw_payload)
        self.assertEqual(self.labels('mysql'), [])

    def test_06_duplicate_emitted_names_are_rejected(self):
        self.save(self.draft(self.payload('mysql', name='aki_foo_bar', query='SELECT 1 AS value',
                                          metrics=[metric('value', 'GAUGE')], enabled=True)))
        for tier in ('standard', 'deep', 'realtime'):
            self.rejected(self.payload('mysql', name='aki_foo', tier=tier, query='SELECT 1 AS bar_value',
                                       metrics=[metric('bar_value', 'GAUGE')]))
            self.rejected(self.payload('mysql', name='aki_foo_bar', tier=tier, query='SELECT 2 AS other',
                                       metrics=[metric('other', 'GAUGE')]))
        self.rejected(self.payload('mysql', name='mysql_rt_active_sessions', query='SELECT 1 AS total_active_sessions',
                                   metrics=[metric('total_active_sessions', 'GAUGE')]))

    def test_07_stale_hash_and_drift_before_draft(self):
        self.rejected(self.payload('postgresql', source_hash='0' * 64), 409)
        payload = self.payload('postgresql')
        path = self.repo / 'custom-metrics/postgresql/deep.yaml'
        drifted = path.read_bytes() + b'\n# external edit after read\n'
        path.write_bytes(drifted)
        self.rejected(payload, 409)
        self.assertEqual(path.read_bytes(), drifted)

    def test_08_source_or_validator_change_after_approval_blocks_save(self):
        for rel in ('custom-metrics/postgresql/deep.yaml', 'custom-metrics/postgresql/standard.yaml', GENERATOR,
                    VALIDATOR):
            with self.subTest(rel=rel):
                self.setUp()
                path = self.repo / rel
                self.assertTrue(path.is_file(), rel)
                original = path.read_bytes()
                try:
                    change = self.draft(self.payload('postgresql'))
                    self.step(change, 'approve')
                    changed = original + b'\n# changed after approval\n'
                    path.write_bytes(changed)
                    body = self.step(change, 'apply', 409)
                    self.assertIn(body['error']['code'], ('plan_changed', 'source_changed'))
                    self.assertEqual(path.read_bytes(), changed)
                    self.assertEqual(self.labels('postgresql'), [])
                    self.assertFalse((self.repo / CONFIG).exists())
                    self.assertEqual(self.store.get(change['id'])['status'], 'approved')
                finally:
                    path.write_bytes(original)

    def test_09_saved_change_is_not_deployed(self):
        change = self.save(self.draft(self.payload('sqlserver')))
        path = '/api/changes/%s/deploy' % change['id']
        status, body, _ = self.request('POST', path, {'reason': 'must not deploy from console'})
        self.assertEqual(status, 403, body)
        self.assertEqual(body['error']['code'], 'live_writes_disabled')
        calls = []
        def runner(*args, **kwargs):
            calls.append(1)
            raise AssertionError('runner must not be called for script_registration')
        saved = (self.app.live_enabled, self.app.live_writes_enabled, self.app.runner)
        self.app.live_enabled, self.app.live_writes_enabled, self.app.runner = True, True, runner
        try:
            status, body, _ = self.request('POST', path, {'reason': 'live gate open but section has no deploy plan'})
        finally:
            self.app.live_enabled, self.app.live_writes_enabled, self.app.runner = saved
        self.assertEqual(status, 409, body)
        self.assertEqual(body['error']['code'], 'deployment_plan_required')
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get(change['id'])['status'], 'saved_local')

    def test_99_real_sources_untouched(self):
        self.assertEqual(digest_tree(ROOT / 'custom-metrics'), self.original_sources)
        self.assertEqual((ROOT / CONFIG).exists(), self.original_config_exists)


if __name__ == '__main__':
    unittest.main(verbosity=2)
