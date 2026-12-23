"""Localhost HTTP contract: environment/policies/action-reports reach their real consumers. Copied repo only; no AWS or DB."""
from pathlib import Path
import fnmatch
import http.client
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'central-console'))
import yaml
from dbops_console.action_reports import ActionReports
from dbops_console.auth import Auth, password_hash
from dbops_console.server import Server
from dbops_console.service import Service
from dbops_console.store import Store

LOGIN_PW = 'Local-test-password-123'
LEAKED_DB_PW = 'hunter2'                      # fake values the report reader must redact
FAKE_AWS_KEY_ID = 'AKIA' + 'ABCDEFGHIJKLMNOP'
HUB_ROLE = 'arn:aws:iam::%s:role/dbops-discovery'
WS_HUB = '111111111111'
WS_REGION = 'ap-northeast-2'


def load_file_module(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SettingsContractHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(dir=os.environ.get('DBOPS_TEST_TMP'))
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.repo = cls.root / ROOT.name
        shutil.copytree(ROOT, cls.repo, ignore=shutil.ignore_patterns('node_modules', '.git', '__pycache__', '.pytest_cache', 'private-state', 'dist'))
        cls.store = Store(cls.root / 'state/console.sqlite3', cls.repo)
        hashed = password_hash(LOGIN_PW)
        with cls.store.transaction() as db:
            for role in ('admin', 'viewer'):
                db.execute('INSERT INTO users VALUES(?,?,?)', (role, role, hashed))
        cls.app = Service(cls.repo, cls.store)
        cls.server = Server(('127.0.0.1', 0), cls.app, Auth(cls.store), cls.repo / 'central-console/web', 'http://127.0.0.1')
        cls.port = cls.server.server_address[1]
        cls.origin = 'http://127.0.0.1:' + str(cls.port)
        cls.server.origin = cls.origin
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.stop)

    @classmethod
    def stop(cls):
        cls.server.shutdown(); cls.server.server_close(); cls.thread.join(3)

    def setUp(self):
        self.cookie = ''; self.csrf = ''; self.login('admin')

    def request(self, method, path, doc=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=30)
        headers = {'Origin': self.origin, 'Content-Type': 'application/json', 'Cookie': self.cookie, 'X-CSRF-Token': self.csrf}
        conn.request(method, path, json.dumps(doc) if doc is not None else None, headers)
        res = conn.getresponse(); status = res.status; hdr = dict(res.getheaders()); body = res.read(); conn.close()
        if 'application/json' in hdr.get('Content-Type', ''):
            body = json.loads(body)
        return status, body, hdr

    def login(self, role):
        status, result, headers = self.request('POST', '/api/login', {'username': role, 'password': LOGIN_PW})
        self.assertEqual(status, 200, result)
        self.cookie = headers['Set-Cookie'].split(';')[0]; self.csrf = result['csrf_token']

    def read(self, path='/api/environment'):
        status, data, _ = self.request('GET', path); self.assertEqual(status, 200, data); return data

    def env(self):
        return self.read()['data']

    def propose(self, section, payload):
        doc = {'section': section, 'payload': payload, 'base_revision': self.read()['revision'], 'reason': 'contract localhost test'}
        return self.request('POST', '/api/changes', doc)

    def rejected(self, section, payload):
        status, body, _ = self.propose(section, payload)
        self.assertEqual(status, 400, (payload, body))

    def save(self, section, payload):
        status, result, _ = self.propose(section, payload)
        self.assertEqual(status, 201, result)
        change = result['change']
        for step in ('approve', 'apply'):
            status, result, _ = self.request('POST', '/api/changes/%s/%s' % (change['id'], step), {'reason': 'reviewed contract localhost test'})
            self.assertEqual(status, 200, result)
        self.assertEqual(result['change']['status'], 'saved_local')
        self.assertEqual(result['change']['live_status'], 'not_applied')
        return result['change']

    def yaml_file(self, rel):
        return yaml.safe_load((self.repo / rel).read_text(encoding='utf-8')) or {}

    def production(self):
        return self.env()['variant'] == 'production'

    def test_01_monitoring_engines_and_exclusions_reach_deploy_input(self):
        if self.env()['monitoring']['supported'] is False:
            data = self.env()['monitoring']
            self.assertFalse(data['supported']); self.assertTrue(data['reason'])
            self.rejected('environment', {'kind': 'monitoring', 'engines': ['mysql']})
            return
        self.save('environment', {'kind': 'monitoring', 'engines': ['sqlserver', 'mysql', 'postgresql'], 'excluded_identifiers': ['legacy-db-1', '111111111111:ap-northeast-2:scoped-db']})
        mon = self.env()['monitoring']
        self.assertEqual({e['engine'] for e in mon['engines'] if e['enabled']}, {'mysql', 'postgresql', 'sqlserver'})
        self.assertEqual(mon['excluded_identifiers']['items'], ['legacy-db-1', '111111111111:ap-northeast-2:scoped-db'])
        if self.production():
            node = self.yaml_file('config.yaml')['monitoring']['auto_discovery']
            self.assertEqual(node['enabled_engines'], ['mysql', 'postgresql', 'sqlserver'])
            self.assertEqual(node['excluded_identifiers'], ['legacy-db-1', '111111111111:ap-northeast-2:scoped-db'])
            source = self.repo / 'config.yaml'
        else:
            scope = self.workshop_scope()
            env = dict(scope.render_env(scope.load(self.repo, WS_HUB), WS_HUB, WS_REGION))
            self.assertEqual(env['DISCOVERY_ENABLED_ENGINES'], 'mysql,postgresql,sqlserver')
            self.assertEqual(env['DISCOVERY_EXCLUDED_IDENTIFIERS'], ','.join(['legacy-db-1', '111111111111:ap-northeast-2:scoped-db']))
            source = self.repo / scope.SCOPE_REL
        before = source.read_bytes()
        for bad in ({'engines': []}, {'engines': ['oracle']}, {'engines': ['mysql', 'mysql']},
                    {'excluded_identifiers': ['bad id']}, {'excluded_identifiers': ['a', 'a']}, {'engines': ['mysql'], 'extra': 1}):
            self.rejected('environment', dict(bad, kind='monitoring'))
        self.assertEqual(source.read_bytes(), before)

    def test_02_scope_accounts_regions_saved_for_discovery(self):
        if self.env()['scope']['supported'] is False:
            self.assertTrue(self.env()['scope']['reason'])
            self.rejected('environment', {'kind': 'scope', 'accounts': [{'account_id': '111111111111', 'role_arn': HUB_ROLE % '111111111111', 'regions': ['ap-northeast-2']}]})
            return
        accounts = [
            {'account_id': '111111111111', 'name': 'hub-test', 'role_arn': HUB_ROLE % '111111111111', 'regions': ['ap-northeast-2', 'us-east-1']},
            {'account_id': '222222222222', 'name': 'member-test', 'role_arn': HUB_ROLE % '222222222222', 'regions': ['eu-west-1'], 'enabled': True},
        ]
        if self.production():
            self.assertEqual(self.accounts_in_config(), [])
        first = self.save('environment', {'kind': 'scope', 'accounts': accounts})
        read = self.env()['scope']['accounts']
        self.assertEqual([(a['account_id'], a['name'], a['regions'], a['enabled']) for a in read],
                         [('111111111111', 'hub-test', ['ap-northeast-2', 'us-east-1'], True), ('222222222222', 'member-test', ['eu-west-1'], True)])
        if self.production():
            rendered = self.yaml_file('config.yaml')['monitoring']['auto_discovery']['accounts']
            self.assertEqual([(a['account_id'], a['role_arn'], a['regions'], a['description']) for a in rendered],
                             [(a['account_id'], a['role_arn'], a['regions'], a['name']) for a in accounts])
        else:
            scope = self.workshop_scope()
            doc = scope.load(self.repo, WS_HUB)
            self.assertEqual([(a['account_id'], a['name'], a['role_arn'], a['regions']) for a in doc['accounts']],
                             [(a['account_id'], a['name'], a['role_arn'], a['regions']) for a in accounts])
            env = dict(scope.render_env(doc, WS_HUB, WS_REGION))
            targets = [row.split('|') for row in env['DISCOVERY_TARGETS'].split(';')]
            self.assertEqual([(t[0], t[1]) for t in targets],
                             [('111111111111', 'ap-northeast-2'), ('111111111111', 'us-east-1'), ('222222222222', 'eu-west-1')])
            self.assertEqual(targets[0][3], '')
            self.assertTrue(all(t[3] for t in targets[1:]))
        good = accounts[1]
        for bad in (dict(good, enabled=False), dict(good, account_id='12345'), dict(good, role_arn=HUB_ROLE % '333333333333'),
                    dict(good, regions=['Seoul']), dict(good, regions=[]), dict(good, name='bad"name')):
            self.rejected('environment', {'kind': 'scope', 'accounts': [bad]})
        self.rejected('environment', {'kind': 'scope', 'accounts': [good, good]})
        self.rejected('environment', {'kind': 'scope', 'accounts': 'none'})
        if self.production():
            self.assert_production_empty_accounts_save_and_rollback(first, accounts)

    def accounts_in_config(self):
        return self.yaml_file('config.yaml')['monitoring']['auto_discovery']['accounts']

    def rollback_saved(self, change):
        status, result, _ = self.request('POST', '/api/changes/%s/rollback' % change['id'],
                                         {'reason': 'contract rollback localhost test', 'base_revision': self.read()['revision']})
        self.assertEqual(status, 200, result)
        draft = result['change']
        for step in ('approve', 'apply'):
            status, result, _ = self.request('POST', '/api/changes/%s/%s' % (draft['id'], step), {'reason': 'reviewed contract localhost test'})
            self.assertEqual(status, 200, result)
        self.assertEqual(result['change']['status'], 'saved_local')

    def assert_production_empty_accounts_save_and_rollback(self, first, accounts):
        # First save started from accounts: [] -> its rollback must restore [] (hub-only render in deploy.sh).
        self.rollback_saved(first)
        self.assertEqual(self.accounts_in_config(), [])
        self.assertEqual(self.env()['scope']['accounts'], [])
        self.save('environment', {'kind': 'scope', 'accounts': accounts})
        saved = self.accounts_in_config()
        cleared = self.save('environment', {'kind': 'scope', 'accounts': []})
        self.assertEqual(self.accounts_in_config(), [])
        self.assertIn('accounts: []', (self.repo / 'config.yaml').read_text(encoding='utf-8'))
        self.assertTrue(any('AWS_ACCOUNT_ID/AWS_REGION' in n for n in cleared['plan']['notes']), cleared['plan'])
        self.rollback_saved(cleared)
        self.assertEqual(self.accounts_in_config(), saved)

    def test_03_engine_interval_override_reaches_interval_consumer(self):
        schedules = self.env()['schedules']
        self.assertTrue(schedules['per_engine']['supported'])
        common = schedules['tiers']
        target = common['standard']['value'] + 1 if common['standard']['value'] < common['standard']['max'] else common['standard']['value'] - 1
        self.save('environment', {'kind': 'schedules', 'engine': 'postgresql', 'tiers': {'standard': target}})
        rows = {r['engine']: r for r in self.env()['schedules']['per_engine']['items']}
        self.assertEqual(rows['postgresql']['tiers']['standard']['override'], target)
        self.assertFalse(rows['postgresql']['tiers']['standard']['inherited'])
        self.assertTrue(rows['mysql']['tiers']['standard']['inherited'])
        self.assertTrue(rows['redis']['supported'])
        daily_supported = rows['postgresql']['daily'].get('supported') is True
        self.assertEqual(self.yaml_file('custom-metrics/monitoring-config.yaml')['engine_tiers'], {'postgresql': {'standard': target}})
        sys.path.insert(0, str(self.repo / 'scripts/lib'))
        try:
            for name in [m for m in sys.modules if m.startswith('dbops_intervals')]:
                del sys.modules[name]
            from dbops_intervals import config as intervals
            cfg = str(self.repo / 'custom-metrics/monitoring-config.yaml')
            unit = 60 if common['standard']['unit'].startswith('min') else 1
            self.assertEqual(intervals.tier_interval('standard', cfg, engine='postgresql').seconds, target * unit)
            self.assertEqual(intervals.tier_interval('standard', cfg, engine='mysql').seconds, common['standard']['value'] * unit)
        finally:
            sys.path.remove(str(self.repo / 'scripts/lib'))
            for name in [m for m in sys.modules if m.startswith('dbops_intervals')]:
                del sys.modules[name]
        self.rejected('environment', {'kind': 'schedules', 'engine': 'redis', 'tiers': {'standard': 2}})
        if not daily_supported:
            self.rejected('environment', {'kind': 'schedules', 'engine': 'mysql', 'tiers': {'standard': 2}, 'daily': {'enabled': False}})
        self.rejected('environment', {'kind': 'schedules', 'engine': 'mysql', 'tiers': {'standard': common['standard']['max'] + 1}})
        if common['realtime']['value'] > common['realtime']['min']:
            self.rejected('environment', {'kind': 'schedules', 'engine': 'mysql', 'tiers': {'realtime': common['realtime']['value'] - 1}})
        self.save('environment', {'kind': 'schedules', 'engine': 'postgresql', 'tiers': {'standard': None}})
        rows = {r['engine']: r for r in self.env()['schedules']['per_engine']['items']}
        self.assertTrue(rows['postgresql']['tiers']['standard']['inherited'])
        self.assertFalse(self.yaml_file('custom-metrics/monitoring-config.yaml').get('engine_tiers'))

    def test_04_instance_rules_resolve_like_deploy_custom_metrics(self):
        rules = [{'pattern': 'prod-*', 'grade': 'gold'}, {'pattern': 'prod-batch-?', 'grade': 'bronze'}, {'pattern': '*', 'grade': 'silver'}]
        self.save('environment', {'kind': 'assignments', 'instance_rules': rules})
        self.assertEqual(self.env()['assignments']['instance_rules']['items'], rules)
        instances = self.yaml_file('custom-metrics/monitoring-config.yaml').get('instances', [])
        self.assertEqual(instances, rules)

        def resolve(name):
            name = name.split('-exporter-', 1)[-1].split('-sqlexporter-', 1)[-1]
            return next((r.get('grade', 'none') for r in instances if fnmatch.fnmatch(name, r.get('pattern', ''))), 'none')
        self.assertEqual(resolve('postgres-exporter-prod-batch-1'), 'gold')
        self.assertEqual(resolve('dev-1'), 'silver')
        for bad in ([{'pattern': 'a b', 'grade': 'gold'}], [{'pattern': 'x', 'grade': 'platinum'}], [{'pattern': 'x', 'grade': 'gold', 'tier': 'deep'}]):
            self.rejected('environment', {'kind': 'assignments', 'instance_rules': bad})

    def test_05_script_assignments_reach_generator(self):
        scripts = self.env()['assignments']['scripts']
        if scripts.get('supported') is False and 'items' not in scripts:
            self.skipTest('script_assignments 미지원: %s' % scripts.get('reason'))
        rows = [r for r in scripts['items'] if r['engine'] == 'postgresql' and r['supported'] and r['source_tier'] == 'standard']
        if len(rows) < 2:
            self.skipTest('postgresql standard 블록이 2개 미만')
        off, moved = rows[0], rows[1]
        old_hash = scripts['source_hash']
        ui_rows = [r for r in scripts['items'] if r['engine'] == 'postgresql' and r['supported'] is not False]
        for row in ui_rows:
            if row['script_id'] == off['script_id']:
                row['enabled'] = False
            if row['script_id'] == moved['script_id']:
                row['tier'] = 'deep'
        ui_payload = self.ui_assignments_payload(old_hash, ui_rows)
        self.save('environment', ui_payload)
        after = {r['script_id']: r for r in self.env()['assignments']['scripts']['items'] if r['engine'] == 'postgresql'}
        self.assertFalse(after[off['script_id']]['enabled'])
        self.assertEqual(after[moved['script_id']]['tier'], 'deep')
        gen = load_file_module(self.repo / 'scripts/lib/dbops_assignments.py', '_contract_dbops_assignments')
        cm = str(self.repo / 'custom-metrics')
        self.assertEqual(gen.load_config(cm)['postgresql'], {off['script_id']: {'tier': 'standard', 'enabled': False}, moved['script_id']: {'tier': 'deep', 'enabled': True}})
        standard, disabled = gen.pg_blocks(cm, 'standard')
        names = [name for name, _, _ in standard]
        self.assertNotIn(off['label'], names); self.assertNotIn(moved['label'], names); self.assertTrue(disabled)
        self.assertIn(moved['label'], [name for name, _, _ in gen.pg_blocks(cm, 'deep')[0]])
        self.rejected('environment', self.ui_assignments_payload(old_hash, [dict(off, enabled=True)]))
        fresh = self.env()['assignments']['scripts']['source_hash']
        for item in ({'engine': 'redis', 'script_id': 'lua/redis-custom-metrics', 'tier': 'standard', 'enabled': True},
                     {'engine': 'postgresql', 'script_id': 'standard/__missing__', 'tier': 'deep', 'enabled': True},
                     {'engine': 'postgresql', 'script_id': off['script_id'], 'tier': 'hourly', 'enabled': True}):
            self.rejected('environment', self.ui_assignments_payload(fresh, [item]))
        self.rejected('environment', {'kind': 'assignments', 'items': [], 'source_hash': fresh})
        self.rejected('environment', {'kind': 'assignments', 'items': [dict(item, engine='postgresql', script_id=off['script_id'], tier='standard', enabled=True)]})

    @staticmethod
    def ui_assignments_payload(source_hash, rows):
        """Settings.jsx 배치 화면이 onDraft 로 보내는 모양 그대로(top-level items/source_hash)."""
        return {'kind': 'assignments', 'source_hash': source_hash,
                'items': [{'engine': r['engine'], 'script_id': r['script_id'], 'tier': r['tier'], 'enabled': r['enabled']} for r in rows]}

    def test_06_policy_display_contract_and_runtime_overlay(self):
        data = self.read('/api/policies')['data']
        overlay = data['runtime']['policy_overlay']
        self.assertEqual(overlay['env_var'], 'AIOPS_CONSOLE_POLICY_FILE')
        self.assertTrue(overlay['restriction_only'])
        for row in data['items']:
            for key in ('mode_labels', 'requires_internal_approval', 'default_mode', 'runtime_enforced_by', 'allowed_modes', 'locked_reason'):
                self.assertIn(key, row)
            self.assertEqual(set(row['mode_labels']), set(row['allowed_modes']))
            self.assertIsInstance(row['requires_internal_approval'], bool)
            if 'mandatory_approval' in row:
                self.assertIsInstance(row['mandatory_approval'], bool)
                self.assertIn('base_mode', row)
                if row['mandatory_approval'] or row['base_mode'] == 'approval':
                    self.assertTrue(row['requires_internal_approval'], row)
            elif row['mode'] == 'approval':
                self.assertTrue(row['requires_internal_approval'], row)
        row = next(x for x in data['items'] if {'report_only', 'approval'} <= set(x['allowed_modes']))
        key = (row['engine'], row['action'])
        cp = load_file_module(self.repo / overlay['file'].replace('config/console_action_overrides.yaml', 'security/console_policy.py'), '_contract_console_policy')
        for mode in ('approval', 'report_only'):
            if self.current_mode(key) != mode:
                change = self.save('policies', {'engine': row['engine'], 'action': row['action'], 'mode': mode})
                self.assertTrue(change.get('plan', {}).get('requires_redeploy', True))
            current = next(x for x in self.read('/api/policies')['data']['items'] if (x['engine'], x['action']) == key)
            self.assertEqual(current['mode'], mode)
            if 'mandatory_approval' in current:
                required = current['mandatory_approval'] or current['base_mode'] == 'approval'
                self.assertEqual(current['requires_internal_approval'], required or self.MODE_APPROVAL_COUNTS and mode == 'approval')
            elif mode == 'approval':
                self.assertTrue(current['requires_internal_approval'])
            self.assertEqual(cp.load_overlay(self.repo / overlay['file']).get(key), mode)
        locked = [x for x in data['items'] if not x['allowed_modes']]
        self.assertTrue(locked)
        self.assertEqual(locked[0]['mode_labels'], {})
        self.rejected('policies', {'engine': locked[0]['engine'], 'action': locked[0]['action'], 'mode': 'report_only'})
        self.rejected('policies', {'engine': row['engine'], 'action': row['action'], 'mode': 'yolo'})

    MODE_APPROVAL_COUNTS = True

    def test_08_engine_daily_schedule_reaches_daily_consumer(self):
        rows = {r['engine']: r for r in self.env()['schedules']['per_engine']['items']}
        if rows['postgresql']['daily'].get('supported') is not True:
            self.skipTest('엔진별 daily 가 environment 에 아직 연결되지 않음: %s' % rows['postgresql']['daily'].get('reason'))
        self.assertEqual(set(rows), {'mysql', 'postgresql', 'sqlserver', 'oracle', 'redis'})
        common = self.env()['schedules']['daily']
        self.save('environment', {'kind': 'schedules', 'engine': 'postgresql', 'daily': {'time': '04:30', 'timezone': 'UTC'}})
        rows = {r['engine']: r for r in self.env()['schedules']['per_engine']['items']}
        pg = rows['postgresql']['daily']
        self.assertEqual((pg['time'], pg['timezone']), ('04:30', 'UTC'))
        self.assertEqual(pg['override'], {'time': '04:30', 'timezone': 'UTC'})
        self.assertEqual(pg['enabled'], common['enabled'])
        self.assertEqual(pg['cron']['timeZone'], 'UTC')
        self.assertEqual((rows['mysql']['daily']['time'], rows['mysql']['daily']['timezone']), (common['time'], common['timezone']))
        self.assertFalse(rows['mysql']['daily']['override'])
        doc = self.yaml_file('custom-metrics/monitoring-config.yaml')
        self.assertEqual(doc['daily']['engine_schedules']['postgresql'], {'time': '04:30', 'timezone': 'UTC'})
        sys.path.insert(0, str(self.repo / 'scripts/lib'))
        try:
            for name in [m for m in sys.modules if m.startswith('dbops_daily')]:
                del sys.modules[name]
            from dbops_daily import config as daily
            cfg = daily.validate(doc)
            self.assertEqual(daily.schedule(cfg, 'postgresql'), {'time': '04:30', 'timezone': 'UTC', 'source': {'time': 'engine', 'timezone': 'engine'}})
            self.assertEqual(daily.schedule(cfg, 'mysql')['source'], {'time': 'common', 'timezone': 'common'})
        finally:
            sys.path.remove(str(self.repo / 'scripts/lib'))
            for name in [m for m in sys.modules if m.startswith('dbops_daily')]:
                del sys.modules[name]
        for bad in ({'time': '24:00'}, {'timezone': 'Mars/Base'}, {'enabled': True}, {'time': '04:30', 'extra': 1}):
            self.rejected('environment', {'kind': 'schedules', 'engine': 'postgresql', 'daily': bad})
        self.rejected('environment', {'kind': 'schedules', 'engine': 'dynamodb', 'daily': {'time': '04:30'}})
        self.save('environment', {'kind': 'schedules', 'engine': 'postgresql', 'daily': {'time': None, 'timezone': None}})
        self.assertFalse(self.yaml_file('custom-metrics/monitoring-config.yaml')['daily'].get('engine_schedules', {}).get('postgresql'))
        self.assertEqual(self.env()['schedules']['daily']['time'], common['time'])

    def workshop_scope(self):
        return load_file_module(self.repo / 'scripts/lib/dbops_discovery_scope.py', '_contract_discovery_scope')

    def current_mode(self, key):
        return next(x['mode'] for x in self.read('/api/policies')['data']['items'] if (x['engine'], x['action']) == key)

    def write_report(self, directory, identifier, doc):
        (directory / (identifier + '.json')).write_text(json.dumps(doc), encoding='utf-8')

    def test_07_action_reports_read_only_contract(self):
        ids = ['a' * 32, 'b' * 32, 'c' * 32]
        self.cookie = ''
        self.assertEqual(self.request('GET', '/api/action-reports')[0], 401)
        self.login('admin')
        self.app.action_reports = None
        status, body, _ = self.request('GET', '/api/action-reports')
        self.assertEqual((status, body['error']['code']), (503, 'reports_not_connected'))
        self.app.action_reports = ActionReports(self.root / 'missing-reports')
        status, body, _ = self.request('GET', '/api/action-reports')
        self.assertEqual((status, body['error']['code']), (503, 'reports_unavailable'))
        directory = self.root / 'action-reports'
        directory.mkdir()
        self.app.action_reports = ActionReports(directory)
        self.addCleanup(setattr, self.app, 'action_reports', None)
        self.write_report(directory, ids[0], {
            'schema': 'aiops.action_report/v1', 'report_id': ids[0], 'engine': 'mysql', 'action': 'kill_session',
            'target': 'test-db', 'status': 'completed', 'complete': True, 'opened_at': '2026-11-11T01:00:00Z',
            'closed_at': '2026-11-11T01:01:00Z', 'verification': {'ok': True, 'ratio': float('nan')},
            'db_password': LEAKED_DB_PW, 'notes': 'dsn mysql://admin:pw@db.local/x key ' + FAKE_AWS_KEY_ID + ' token=abc123'})
        self.write_report(directory, ids[1], {'schema': 'aiops.action_report/v1', 'report_id': ids[1], 'opened_at': '2026-11-11T02:00:00Z', 'status': 'opened'})
        self.write_report(directory, ids[2], {'schema': 'other/v0', 'report_id': ids[2]})
        (directory / 'notes.json').write_text('{}', encoding='utf-8')
        status, listing, _ = self.request('GET', '/api/action-reports')
        self.assertEqual(status, 200, listing)
        self.assertEqual([r['report_id'] for r in listing['items']], [ids[1], ids[0]])
        self.assertEqual(listing['unreadable'], 1)
        self.assertFalse(listing['truncated'])
        self.assertEqual(listing['source']['state'], 'configured')
        self.assertFalse(listing['source']['runtime_verified'])
        self.assertNotIn('db_password', listing['items'][1])
        self.login('viewer')
        status, detail, _ = self.request('GET', '/api/action-reports/' + ids[0])
        self.assertEqual(status, 200, detail)
        report = detail['report']
        text = json.dumps(report)
        self.assertEqual(report['db_password'], '<redacted>')
        self.assertIsNone(report['verification']['ratio'])
        for secret in (LEAKED_DB_PW, 'admin:pw', FAKE_AWS_KEY_ID, 'abc123'):
            self.assertNotIn(secret, text)
        for path, code in (('/api/action-reports/' + 'd' * 32, 404), ('/api/action-reports/' + ids[2], 503),
                           ('/api/action-reports/' + 'A' * 32, 400), ('/api/action-reports/..%2Fconfig', 400),
                           ('/api/action-reports?limit=5', 400), ('/api/action-reports/' + ids[0] + '?raw=1', 400)):
            self.assertEqual(self.request('GET', path)[0], code, path)
        self.assertIn(self.request('POST', '/api/action-reports', {})[0], (403, 404, 405))
        self.assertEqual(sorted(p.name for p in directory.iterdir()), sorted([i + '.json' for i in ids] + ['notes.json']))


if __name__ == '__main__':
    unittest.main(verbosity=2)
