"""Localhost HTTP login->GET->draft->approve->apply->readback for per-action_id policies on a temporary copy.
Only loopback sockets are used; external DNS lookups fail the test. No AWS, DB or deployment.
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
from dbops_console import activity_policies as AP
from dbops_console.auth import Auth, password_hash
from dbops_console.server import Server
from dbops_console.service import Service
from dbops_console.store import Store

COPY = ('central-console/dbops_console', 'central-console/data', 'central-console/web',
        'ai-agent/policy', 'ai-agent/security', 'ai-agent/tools', 'ai-agent/config')
POLICY_REL = 'ai-agent/policy/action_policy.yaml'
LOGIN_PW = 'Local-test-password-123'
LOOPBACK = {'127.0.0.1', 'localhost', '::1'}
ENV_CLEAR = ('AIOPS_CONSOLE_POLICY_FILE', 'AIOPS_DIAGNOSTIC_CATALOG_FILE')


class ActivityPoliciesHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in ENV_CLEAR}, clear=True)
        env.start()
        cls.addClassCleanup(env.stop)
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
        cls.real_config = ROOT / AP.CONFIG_REL
        cls.real_config_exists = cls.real_config.exists()
        cls.tmp = tempfile.TemporaryDirectory(dir=os.environ.get('DBOPS_TEST_TMP', str(Path.home() / '.aki/tmp')))
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.repo = cls.root / ROOT.name
        for rel in COPY:
            shutil.copytree(ROOT / rel, cls.repo / rel, ignore=shutil.ignore_patterns('__pycache__'))
        cls.policy_bytes = (cls.repo / POLICY_REL).read_bytes()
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

    @property
    def config(self):
        return self.repo / AP.CONFIG_REL

    def setUp(self):
        self.cookie, self.csrf = '', ''
        if self.config.exists():
            self.config.unlink()
        (self.repo / POLICY_REL).write_bytes(self.policy_bytes)
        self.login('admin')

    def tearDown(self):
        self.assertEqual(self.external, [])
        self.assertEqual(self.real_config.exists(), self.real_config_exists)

    def request(self, method, path, doc=None, overrides=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
        headers = {'Origin': self.origin, 'Content-Type': 'application/json', 'Cookie': self.cookie, 'X-CSRF-Token': self.csrf}
        headers.update(overrides or {})
        headers = {k: v for k, v in headers.items() if v is not None}
        conn.request(method, path, json.dumps(doc) if doc is not None else None, headers)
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

    def policies(self):
        status, body, _ = self.request('GET', '/api/activity-policies')
        self.assertEqual(status, 200, body)
        return body

    def change_doc(self, action_id, engine, mode, source_hash=None):
        current = self.policies()
        return {'section': 'activity_policies', 'base_revision': current['revision'], 'reason': 'localhost item policy test',
                'payload': {'action_id': action_id, 'engine': engine, 'mode': mode,
                            'source_hash': current['data']['source_hash'] if source_hash is None else source_hash}}

    def step(self, role, change, action, expected=200):
        self.login(role)
        status, body, _ = self.request('POST', '/api/changes/%s/%s' % (change['id'], action), {'reason': 'reviewed localhost test'})
        self.assertEqual(status, expected, body)
        return body

    def draft(self, action_id, engine, mode, expected=201):
        self.login('editor')
        status, body, _ = self.request('POST', '/api/changes', self.change_doc(action_id, engine, mode))
        self.assertEqual(status, expected, body)
        return body.get('change') or body

    def test_read_contract_and_boundary(self):
        self.login('viewer')
        body = self.policies()
        self.assertEqual(set(body), {'revision', 'data'})
        self.assertEqual(set(body['data']), {'status', 'items', 'source_hash', 'notes', 'counts', 'unrecognized_records'})
        self.assertEqual(body['data']['unrecognized_records'], [])
        self.assertEqual(body['data']['status'], 'ok')
        self.assertEqual(len(body['data']['items']), 286)
        self.assertEqual(body['data']['counts']['by_engine_key']['mysql'], 63)
        item = next(i for i in body['data']['items'] if i['action_id'] == 'PG-TS-010-A01')
        self.assertEqual(item['policy']['allowed_modes'], ['report_only', 'approval', 'auto'])
        self.assertEqual(item['policy']['linked_action']['action'], 'ANALYZE')
        self.assertEqual(self.request('GET', '/api/activity-policies?engine=mysql')[0], 400)
        self.assertEqual(self.request('GET', '/api/activity-policies', overrides={'Cookie': ''})[0], 401)
        self.assertEqual(self.request('GET', '/api/activity-policies', overrides={'Origin': 'http://evil.invalid'})[0], 403)
        self.assertEqual(self.request('POST', '/api/activity-policies', {})[0], 404)
        status, body, _ = self.request('PUT', '/api/activity-policies')
        self.assertEqual((status, body['error']['code']), (405, 'method_not_allowed'))

    def test_save_flow_csrf_roles_and_readback(self):
        doc = self.change_doc('MY-TS-002-A02', 'mysql', 'approval')
        self.login('editor')
        self.assertEqual(self.request('POST', '/api/changes', doc, {'X-CSRF-Token': 'wrong'})[0], 403)
        assert_header_refused(self, '/api/changes', doc, {'Origin': None}, unchanged_paths=(self.config, self.repo / POLICY_REL))
        self.login('viewer')
        self.assertEqual(self.request('POST', '/api/changes', doc)[0], 403)
        change = self.draft('MY-TS-002-A02', 'mysql', 'approval')
        self.assertFalse(self.config.exists())
        self.step('editor', change, 'approve', 403)
        self.step('approver', change, 'approve')
        self.step('approver', change, 'apply', 403)
        result = self.step('admin', change, 'apply')['change']
        self.assertEqual((result['status'], result['live_status']), ('saved_local', 'not_applied'))
        self.assertIs(result['plan']['live_supported'], False)
        self.step('admin', change, 'deploy', 403)
        self.login('viewer')
        data = self.policies()['data']
        policies = {i['action_id']: i['policy'] for i in data['items']}
        self.assertEqual((policies['MY-TS-002-A02']['mode'], policies['MY-TS-002-A02']['configured']), ('approval', True))
        self.assertEqual((policies['MY-TS-003-A01']['mode'], policies['MY-TS-003-A01']['configured']), ('report_only', False))
        self.assertEqual(data['counts']['configured'], 1)
        self.assertEqual(json.loads(self.config.read_text(encoding='utf-8'))['items'],
                         [{'action_id': 'MY-TS-002-A02', 'engine': 'mysql', 'mode': 'approval', 'policy_action': 'KILL_SESSION'}])
        self.assertEqual((self.repo / POLICY_REL).read_bytes(), self.policy_bytes)

    def test_refusals(self):
        body = self.draft('MY-TS-001-A01', 'mysql', 'auto', 422)
        self.assertEqual(body['error']['code'], 'activity_mode_not_allowed')
        body = self.draft('MY-TS-001-A01', 'MySQL', 'report_only', 400)
        self.assertEqual(body['error']['code'], 'activity_engine_mismatch')
        self.login('editor')
        status, body, _ = self.request('POST', '/api/changes', self.change_doc('MY-TS-001-A01', 'mysql', 'report_only', '0' * 64))
        self.assertEqual((status, body['error']['code']), (409, 'source_changed'))
        change = self.draft('PG-TS-029-A01', 'postgresql', 'auto')
        self.step('approver', change, 'approve')
        (self.repo / POLICY_REL).write_bytes(self.policy_bytes + b'\n# after approval\n')
        body = self.step('admin', change, 'apply', 409)
        self.assertEqual(body['error']['code'], 'source_changed')
        self.assertFalse(self.config.exists())

    def test_corrupt_config_is_error_not_empty_ok(self):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text('{"schema": "%s", "items": [{"action_id": "MY-TS-001-A01", "engine": "mysql", "mode": "auto"}]}' % AP.SCHEMA, encoding='utf-8')
        status, body, _ = self.request('GET', '/api/activity-policies')
        self.assertEqual(status, 503)
        self.assertEqual(set(body), {'error'})
        self.assertEqual(body['error']['code'], 'activity_policies_invalid')
        self.assertNotIn(str(self.repo), json.dumps(body, ensure_ascii=False))


if __name__ == '__main__':
    unittest.main()
