"""AI 분석 임계치 화면의 대상 추가·삭제·자동 분석 사용 여부와 실행 상태 조회.

실제 localhost 서버에 로그인해 변경안 → 승인 → 저장을 거치고, 저장된 파일을 **실제 트리거의 설정 적재기**
(ai-agent/trigger/config.py load)로 다시 읽는다. AWS·Bedrock·DB·Kubernetes 를 부르지 않는다.
"""
import re
import sys
sys.dont_write_bytecode = True
from pathlib import Path
import http.client
import importlib
import json
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'central-console'))
from dbops_console import ai_thresholds
from dbops_console.auth import Auth, password_hash
from dbops_console.collection import ConfigError
from dbops_console.server import Server
from dbops_console.service import Service
from dbops_console.store import Store

RULES_REL = 'ai-agent/config/ai-trigger-rules.yaml'
LOGIN_PW = 'Local-test-password-123'
STRAY_FIELD_VALUE = 'x'   # unknown status field that must not be passed through
ACCOUNT, REGION = '123456789012', 'ap-northeast-2'
MYSQL = {'type': 'add_target', 'engine': 'mysql', 'account_id': ACCOUNT, 'region': REGION,
         'identifier': 'demo-mysql-cluster'}
SERVER_ID = '%s/%s/demo-mysql-cluster' % (ACCOUNT, REGION)


def trigger_load(config_dir):
    """실행되는 트리거가 쓰는 load(). 실패하면 그 트리거는 이 파일로 시작하지 못한다."""
    sys.path.insert(0, str(ROOT / 'ai-agent'))
    try:
        return importlib.import_module('trigger.config').load(config_dir)
    finally:
        sys.path.remove(str(ROOT / 'ai-agent'))


class DefaultTargets(unittest.TestCase):
    def test_every_engine_default_passes_the_trigger_loader(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ('ai-analysis-exclusions.yaml', 'ai-deep-dive.yaml'):
                shutil.copyfile(ROOT / 'ai-agent/config' / name, Path(tmp) / name)
            targets = [ai_thresholds.default_target(engine, ACCOUNT, REGION, 'demo-%s-db' % engine)
                       for engine in ai_thresholds.ENGINES]
            (Path(tmp) / 'ai-trigger-rules.yaml').write_text(
                yaml.safe_dump({'version': 1, 'enabled': True, 'targets': targets}), encoding='utf-8')
            cfg, _, _ = trigger_load(tmp)
        self.assertEqual([t['db_identifier'] for t in cfg['targets']], ['demo-mysql-db', 'demo-postgresql-db', 'demo-sqlserver-db'])
        for target in cfg['targets']:
            self.assertTrue(target['ha_canonical'])
            self.assertIn('account_id="%s",region="%s",instance="%s"' % (ACCOUNT, REGION, target['db_identifier']),
                          target['context_selector'])
            for metric in target['metrics']:
                # 조회식은 정규 계열만 읽고 신원 라벨을 남긴다. 원본 시각은 :observed_at 이다
                self.assertRegex(metric['query'], r'^(max|sum) by \(account_id, region, instance\) \(dbha:[a-z0-9_]+:(max|rate5m)\{')
                self.assertRegex(metric['timestamp_query'], r'^min by \(account_id, region, instance\) \(dbha:[a-z0-9_]+:observed_at\{')
                self.assertGreater(metric['rule']['cooldown_seconds'], 0)

    def test_default_series_exist_in_the_shipped_recording_rules(self):
        """기본 지표가 가리키는 정규 계열 이름이 저장소의 기록 규칙에 실제로 있다(오타로 영영 안 걸리는 규칙 방지)."""
        recorded = set()
        for relative in ('prometheus/recording-rules-ha-canonical.yaml', 'installer/prometheus/recording-rules-ha-canonical.yaml'):
            text = (ROOT / relative).read_text(encoding='utf-8')
            names = {line.split('record:', 1)[1].strip() for line in text.splitlines() if 'record:' in line}
            recorded = names if not recorded else recorded & names
        for engine, spec in ai_thresholds.ENGINES.items():
            for metric_id, _label, _aggregate, series, kind, _rule in spec['metrics']:
                self.assertIn('dbha:%s:%s' % (series, kind), recorded, (engine, metric_id))
                self.assertIn('dbha:%s:observed_at' % series, recorded, (engine, metric_id))


class TargetBlockRewrite(unittest.TestCase):
    def test_cumulative_counters_are_only_read_as_rates(self):
        """A counter read through :max is its running total, so any absolute threshold is crossed at once
        (live: SQL Server batch requests = 4.4e7 started an analysis the moment the target was added)."""
        counters = re.compile(r"(_total$|_requests$|_queries$|_commit$|_rollback$|_deadlocks$|_bytes_(sent|received)$|_slow_queries$)")
        for engine, spec in ai_thresholds.ENGINES.items():
            for metric_id, _label, _fold, series, suffix, _rule in spec["metrics"]:
                if counters.search(series):
                    self.assertEqual(suffix, "rate5m", f"{engine}/{metric_id} reads counter {series} as :{suffix}")

    def test_only_the_targets_block_changes_and_comments_around_it_stay(self):
        original = (ROOT / RULES_REL).read_text(encoding='utf-8')
        target = ai_thresholds.default_target('mysql', ACCOUNT, REGION, 'demo-mysql-cluster')
        added = ai_thresholds._replace_targets(original, [target])
        self.assertEqual(yaml.safe_load(added)['targets'], [target])
        before, after = original.split('\ntargets: []\n'), added.split('\ntargets:\n')
        self.assertEqual(after[0], before[0])
        self.assertTrue(after[1].endswith(before[1]))
        self.assertEqual(ai_thresholds._replace_targets(added, []), original)

    def test_existing_hand_written_block_with_blank_lines_is_replaced_whole(self):
        text = ('version: 1\nenabled: true\ntargets:\n  # note\n  - server_id: "%s/%s/a"\n    db_identifier: a\n\n'
                '    context_selector: \'{instance="a"}\'\n    metrics: []\n\n# trailing comment\nmax_workers: 2\n' % (ACCOUNT, REGION))
        out = ai_thresholds._replace_targets(text, [])
        self.assertEqual(out, 'version: 1\nenabled: true\ntargets: []\n\n# trailing comment\nmax_workers: 2\n')

    def test_two_top_level_targets_keys_are_refused(self):
        with self.assertRaises(ConfigError):
            ai_thresholds._replace_targets('targets: []\ntargets: []\n', [])


class RuntimeStatus(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'status.json'

    def now(self, delta=0):
        return (datetime.now(timezone.utc) + timedelta(seconds=delta)).strftime('%Y-%m-%dT%H:%M:%SZ')

    def test_not_connected_and_not_written_yet_are_distinct(self):
        self.assertEqual(ai_thresholds.runtime_status(None)['configured'], False)
        status = ai_thresholds.runtime_status(self.path)
        self.assertEqual((status['configured'], status['state']), (True, 'unknown'))
        self.assertIn('아직 상태를 기록하지 않았습니다', status['reasons'][0])

    def test_running_status_is_passed_through_with_known_fields_only(self):
        self.path.write_text(json.dumps({
            'schema': 1, 'updated_at': self.now(), 'state': 'running', 'reasons': [], 'pid': 77, 'secret': STRAY_FIELD_VALUE,
            'started_at': self.now(-60), 'heartbeat_at': self.now(-3), 'config': {'enabled': True, 'targets': 1, 'hash': 'h'},
            'dispatch': {'kind': 'workflow', 'state_machine': 'demo-incident', 'resolved': True, 'notify_topic': False},
            'metrics': {'kind': 'prometheus', 'endpoint': 'http://127.0.0.1:19090'},
            'last_trigger': {'at': self.now(-30), 'server_id': SERVER_ID, 'db_identifier': 'demo-mysql-cluster',
                             'metrics': [{'id': 'threads_running', 'types': ['absolute'], 'x': 1}],
                             'execution_arn': 'arn:aws:states:test', 'symptom': 's', 'error': None, 'extra': 1},
            'last_exit': {'code': 1, 'at': self.now(-600), 'log_tail': ['a', 'b']}, 'log_file': '/var/x/trigger.log'}),
            encoding='utf-8')
        status = ai_thresholds.runtime_status(self.path)
        self.assertEqual((status['state'], status['stale'], status['reasons']), ('running', False, []))
        self.assertNotIn('secret', status)
        self.assertNotIn('pid', status)
        self.assertEqual(status['config'], {'enabled': True, 'targets': 1})
        self.assertEqual(status['metrics'], {'kind': 'prometheus', 'endpoint': 'http://127.0.0.1:19090'})
        self.assertEqual(status['last_trigger']['metrics'], [{'id': 'threads_running', 'types': ['absolute']}])
        self.assertNotIn('extra', status['last_trigger'])
        self.assertEqual(status['last_exit'], {'code': 1, 'at': status['last_exit']['at'], 'log_tail': ['a', 'b']})

    def test_stale_running_status_is_not_reported_as_running(self):
        self.path.write_text(json.dumps({'updated_at': self.now(-600), 'state': 'running', 'reasons': []}), encoding='utf-8')
        status = ai_thresholds.runtime_status(self.path)
        self.assertEqual((status['state'], status['stale']), ('unknown', True))
        self.assertIn('갱신되지 않았습니다', status['reasons'][0])

    def test_malformed_or_oversized_file_is_unknown(self):
        for content in ('not json', '[1]', 'x' * (ai_thresholds.STATUS_MAX_BYTES + 1)):
            self.path.write_text(content, encoding='utf-8')
            self.assertEqual(ai_thresholds.runtime_status(self.path)['state'], 'unknown')


class TargetChangeFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.repo = cls.root / ROOT.name
        shutil.copytree(ROOT, cls.repo, ignore=shutil.ignore_patterns(
            'node_modules', '.git', '__pycache__', '.pytest_cache', 'private-state', 'dist'))
        cls.rules = cls.repo / RULES_REL
        cls.original = cls.rules.read_bytes()
        cls.exclusions = cls.repo / 'ai-agent/config/ai-analysis-exclusions.yaml'
        cls.exclusions_original = cls.exclusions.read_bytes()
        cls.store = Store(cls.root / 'state/console.sqlite3', cls.repo)
        hashed = password_hash(LOGIN_PW)
        with cls.store.transaction() as db:
            for role in ('admin', 'viewer', 'editor'):
                db.execute('INSERT INTO users VALUES(?,?,?)', (role, role, hashed))
        cls.app = Service(cls.repo, cls.store)
        cls.status_file = cls.root / 'status.json'
        cls.app.ai_trigger_status_file = cls.status_file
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
        self.rules.write_bytes(self.original)
        self.exclusions.write_bytes(self.exclusions_original)
        self.status_file.unlink(missing_ok=True)
        self.login('admin')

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
            status, result, headers = self.request('POST', '/api/login', {'username': role, 'password': LOGIN_PW},
                                                   {'Cookie': None, 'X-CSRF-Token': None})
            self.assertEqual(status, 200, result)
            self.sessions[role] = (headers['Set-Cookie'].split(';')[0], result['csrf_token'])
        self.cookie, self.csrf = self.sessions[role]

    def thresholds(self):
        status, body, _ = self.request('GET', '/api/ai-thresholds')
        self.assertEqual(status, 200, body)
        return body

    def post(self, payload_extra, source_hash=None):
        current = self.thresholds()
        return self.request('POST', '/api/changes', {
            'section': 'ai_thresholds', 'base_revision': current['revision'], 'reason': 'localhost AI target test',
            'payload': {'source_hash': source_hash or current['data']['source_hash'], **payload_extra}})

    def save(self, payload_extra):
        status, body, _ = self.post(payload_extra)
        self.assertEqual(status, 201, body)
        change = body['change']
        for action in ('approve', 'apply'):
            status, body, _ = self.request('POST', '/api/changes/%s/%s' % (change['id'], action), {'reason': 'reviewed target test'})
            self.assertEqual(status, 200, body)
        self.assertEqual(body['change']['status'], 'saved_local')
        return change

    def refused(self, payload_extra, expected=400, needle=None):
        before = self.rules.read_bytes()
        status, body, _ = self.post(payload_extra)
        self.assertEqual(status, expected, (payload_extra, body))
        if needle:
            self.assertIn(needle, json.dumps(body, ensure_ascii=False))
        self.assertEqual(self.rules.read_bytes(), before)

    def loaded(self):
        return trigger_load(self.rules.parent)[0]

    # ── 읽기 ──
    def test_read_offers_engines_defaults_and_runtime(self):
        data = self.thresholds()['data']
        self.assertEqual([e['value'] for e in data['engines']], ['mysql', 'postgresql', 'sqlserver'])
        self.assertEqual([m['id'] for m in data['engines'][0]['metrics']], ['threads_running', 'slow_queries_rate', 'queries_rate'])
        self.assertEqual(set(data['defaults']), {'account_id', 'region'})
        self.assertEqual((data['enabled'], data['targets']), (False, []))
        self.assertEqual((data['runtime']['configured'], data['runtime']['state']), (True, 'unknown'))

    def test_status_endpoint_reads_the_supervisor_file_and_keeps_the_boundary(self):
        self.status_file.write_text(json.dumps({
            'updated_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), 'state': 'stopped',
            'reasons': ['자동 분석 사용이 꺼져 있습니다 (ai-trigger-rules.yaml 의 enabled: false).']}), encoding='utf-8')
        status, body, _ = self.request('GET', '/api/ai-thresholds/status')
        self.assertEqual(status, 200, body)
        self.assertEqual(body['runtime']['state'], 'stopped')
        self.assertIn('enabled: false', body['runtime']['reasons'][0])
        self.assertEqual(self.request('GET', '/api/ai-thresholds/status?x=1')[0], 400)
        self.assertEqual(self.request('GET', '/api/ai-thresholds/status', overrides={'Cookie': ''})[0], 401)

    # ── 대상 추가 → 임계치 수정 → 끄기 → 삭제 ──
    def test_add_edit_disable_remove_round_trip(self):
        change = self.save({'action': {**MYSQL, 'enable': True}})
        self.assertEqual([f['path'] for f in change['diff']], [RULES_REL])
        self.assertIn('대상 추가: ' + SERVER_ID, ' '.join(change['plan']['notes']))
        self.assertIn('자동 분석 사용: 켬', ' '.join(change['plan']['notes']))
        self.assertFalse(change['plan']['live_supported'])
        cfg = self.loaded()
        self.assertTrue(cfg['enabled'])
        self.assertEqual([t['server_id'] for t in cfg['targets']], [SERVER_ID])
        self.assertEqual(cfg['targets'][0], ai_thresholds.default_target('mysql', ACCOUNT, REGION, 'demo-mysql-cluster'))

        data = self.thresholds()['data']
        self.assertTrue(data['enabled'])
        fields = {f['name']: f for f in data['targets'][0]['metrics'][0]['fields']}
        self.assertEqual((fields['absolute']['value'], fields['absolute']['editable']), (30, True))
        self.assertFalse(fields['decrease_percent']['declared'])

        # 화면의 기존 임계치 편집이 생성된 블록에서도 그대로 동작한다
        self.save({'values': {fields['absolute']['key']: 3, fields['cooldown_seconds']['key']: 600}})
        rule = self.loaded()['targets'][0]['metrics'][0]['rule']
        self.assertEqual((rule['absolute'], rule['cooldown_seconds'], rule['min']), (3, 600, 10))

        self.save({'action': {'type': 'set_enabled', 'enabled': False}})
        self.assertFalse(self.loaded()['enabled'])
        self.refused({'action': {'type': 'set_enabled', 'enabled': False}}, needle='변경된 값이 없습니다')

        change = self.save({'action': {'type': 'remove_target', 'server_id': SERVER_ID}})
        self.assertIn('대상 삭제: ' + SERVER_ID, ' '.join(change['plan']['notes']))
        self.assertEqual(self.rules.read_bytes(), self.original)        # 주석까지 처음 그대로

    def test_removing_the_last_target_turns_analysis_off(self):
        self.save({'action': {**MYSQL, 'enable': True}})
        change = self.save({'action': {'type': 'remove_target', 'server_id': SERVER_ID}})
        self.assertIn('자동 분석 사용: 끔 (남은 대상 없음)', ' '.join(change['plan']['notes']))
        doc = yaml.safe_load(self.rules.read_text(encoding='utf-8'))
        self.assertEqual((doc['enabled'], doc['targets']), (False, []))

    def test_second_engine_is_appended_and_first_is_untouched(self):
        self.save({'action': MYSQL})
        self.save({'action': {'type': 'add_target', 'engine': 'postgresql', 'account_id': ACCOUNT, 'region': REGION,
                              'identifier': 'demo-pg-cluster'}})
        doc = yaml.safe_load(self.rules.read_text(encoding='utf-8'))
        self.assertFalse(doc['enabled'])                     # enable 을 주지 않으면 켜지 않는다
        self.assertEqual([t['db_identifier'] for t in doc['targets']], ['demo-mysql-cluster', 'demo-pg-cluster'])
        self.assertEqual(doc['targets'][0], ai_thresholds.default_target('mysql', ACCOUNT, REGION, 'demo-mysql-cluster'))
        self.save({'action': {'type': 'set_enabled', 'enabled': True}})
        self.assertEqual(len(self.loaded()['targets']), 2)

    # ── 거부 ──
    def test_invalid_requests_are_refused_and_nothing_is_written(self):
        self.refused({'action': {**MYSQL, 'account_id': '1234'}}, needle='12자리')
        self.refused({'action': {**MYSQL, 'region': 'seoul'}}, needle='리전')
        self.refused({'action': {**MYSQL, 'identifier': 'bad name!'}}, needle='식별자')
        self.refused({'action': {**MYSQL, 'identifier': '9starts-with-digit'}}, needle='식별자')
        self.refused({'action': {**MYSQL, 'engine': 'oracle'}}, needle='엔진')
        self.refused({'action': {**MYSQL, 'query': 'up'}}, needle='허용되지 않는 입력')
        self.refused({'action': {**MYSQL, 'enable': 'yes'}}, needle='true/false')
        self.refused({'action': {'type': 'drop_everything'}}, needle='지원하지 않는 변경')
        self.refused({'action': {'type': 'remove_target', 'server_id': SERVER_ID}}, needle='등록되지 않은 대상')
        self.refused({'action': {'type': 'set_enabled', 'enabled': True}}, needle='대상이 없으면')
        self.refused({'action': MYSQL, 'values': {}})
        status, body, _ = self.post({'action': MYSQL}, source_hash='0' * 64)
        self.assertEqual(status, 409, body)

    def test_duplicate_target_is_refused(self):
        self.save({'action': MYSQL})
        self.refused({'action': MYSQL}, needle='이미 등록된 대상')

    def test_target_referenced_by_a_schedule_cannot_be_removed(self):
        self.save({'action': MYSQL})
        doc = yaml.safe_load(self.exclusions_original.decode('utf-8'))
        doc['servers'] = [{'server_id': SERVER_ID, 'windows': [{'days': ['daily'], 'start': '02:00', 'end': '03:00'}]}]
        self.exclusions.write_text(yaml.safe_dump(doc), encoding='utf-8')
        trigger_load(self.rules.parent)          # 전제: 제외 시간대가 등록된 상태로 유효하다
        self.refused({'action': {'type': 'remove_target', 'server_id': SERVER_ID}}, needle='트리거 설정 검증에 실패')

    def test_viewer_cannot_create_a_target_change(self):
        self.login('viewer')
        status, body, _ = self.post({'action': MYSQL})
        self.assertEqual(status, 403, body)
        self.assertEqual(self.rules.read_bytes(), self.original)


if __name__ == '__main__':
    unittest.main()
