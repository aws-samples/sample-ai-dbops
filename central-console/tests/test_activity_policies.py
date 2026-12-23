"""Per-action_id activity policy service tests on a temporary partial copy.
No AWS, DB, network, deployment or dispatcher is used; only files under DBOPS_TEST_TMP are written.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'central-console'))
from dbops_console import activity_policies as AP
from dbops_console import ai_bridge
from dbops_console.errors import ConsoleError
from dbops_console.service import Service
from dbops_console.store import Store

COPY = ('central-console/dbops_console', 'central-console/data', 'central-console/web',
        'ai-agent/policy', 'ai-agent/security', 'ai-agent/tools', 'ai-agent/config')
CATALOG_REL = 'central-console/data/diagnostic_action_catalog.json'
COMMON = ('ai-agent/policy/action_policy.yaml', 'ai-agent/security/allowed_actions.yaml',
          'ai-agent/security/console_policy.py', 'ai-agent/security/action_guard.py',
          'ai-agent/security/human_only_guard.py')
OVERLAY_REL = 'ai-agent/config/console_action_overrides.yaml'
ENGINE_COUNTS = {'mysql': 63, 'postgresql': 65, 'sqlserver': 63, 'oracle': 56, 'redis': 20, 'dynamodb': 19}
LINKED = {'MY-TS-002-A02': 'approval', 'MY-TS-003-A01': 'approval', 'MY-TS-006-A01': 'approval',
          'MY-TS-007-A01': 'approval', 'MY-TS-002-A03': 'approval', 'MY-TS-011-A01': 'approval',
          'MY-TS-011-A02': 'approval', 'PG-TS-010-A01': 'auto', 'PG-TS-029-A01': 'auto',
          'PG-TS-003-A02': 'approval', 'PG-TS-030-A01': 'approval', 'PG-TS-028-A01': 'approval',
          'PG-TS-032-A01': 'approval'}
EXCLUDED = ('PG-TS-002-A02', 'PG-TS-001-A01', 'PG-TS-004-A01')
USERS = {r: {'name': r, 'role': r} for r in ('viewer', 'editor', 'approver', 'admin')}
ENV_CLEAR = ('AIOPS_CONSOLE_POLICY_FILE', 'AIOPS_DIAGNOSTIC_CATALOG_FILE')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def make_copy(tmp):
    repo = tmp / ROOT.name
    for rel in COPY:
        shutil.copytree(ROOT / rel, repo / rel, ignore=shutil.ignore_patterns('__pycache__'))
    return repo


class ActivityPolicies(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in ENV_CLEAR}, clear=True)
        env.start()
        cls.addClassCleanup(env.stop)
        cls.real_config = ROOT / AP.CONFIG_REL
        cls.real_config_before = sha(cls.real_config)
        cls.tmp = tempfile.TemporaryDirectory(dir=os.environ.get('DBOPS_TEST_TMP', str(Path.home() / '.aki/tmp')))
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.repo = make_copy(cls.root)
        cls.originals = {p: p.read_bytes() for p in cls.repo.rglob('*') if p.is_file()}
        cls.store = Store(cls.root / 'state/console.sqlite3', cls.repo)
        cls.app = Service(cls.repo, cls.store)
        catalog = json.loads((ROOT / CATALOG_REL).read_text(encoding='utf-8'))
        cls.catalog_items = catalog['items']
        cls.ids = [i['action_id'] for i in catalog['items']]

    def setUp(self):
        for path in [p for p in self.repo.rglob('*') if p.is_file() and p not in self.originals]:
            path.unlink()
        for path, raw in self.originals.items():
            if not path.exists() or path.read_bytes() != raw:
                path.write_bytes(raw)
        self.common_before = {rel: sha(self.repo / rel) for rel in COMMON + (OVERLAY_REL, CATALOG_REL)}

    def tearDown(self):
        self.assertEqual(sha(self.real_config), self.real_config_before, 'real project config must not change')

    @property
    def config(self):
        return self.repo / AP.CONFIG_REL

    def read(self, role='viewer'):
        return self.app.activity_policies(USERS[role])

    def policy(self, action_id, data=None):
        data = data or self.read()['data']
        return next(i for i in data['items'] if i['action_id'] == action_id)['policy']

    def engine_of(self, action_id):
        return next(i for i in self.read()['data']['items'] if i['action_id'] == action_id)['engine_key']

    def doc(self, action_id, mode, engine=None, source_hash=None):
        state = self.read()
        engine = engine or next(i for i in state['data']['items'] if i['action_id'] == action_id)['engine_key']
        return {'section': 'activity_policies', 'base_revision': state['revision'], 'reason': 'item policy unit test',
                'payload': {'action_id': action_id, 'engine': engine, 'mode': mode,
                            'source_hash': state['data']['source_hash'] if source_hash is None else source_hash}}

    def draft(self, action_id, mode, **kw):
        return self.app.draft(USERS['editor'], self.doc(action_id, mode, **kw))

    def approve(self, change):
        return self.app.approve(USERS['approver'], change['id'], {'reason': 'reviewed unit'})

    def apply(self, change):
        return self.app.apply(USERS['admin'], change['id'], {'reason': 'apply unit'})

    def save(self, action_id, mode):
        change = self.draft(action_id, mode)
        self.approve(change)
        result = self.apply(change)
        self.assertEqual(result['status'], 'saved_local')
        self.assertEqual(result['live_status'], 'not_applied')
        self.assertIs(result['plan']['live_supported'], False)
        self.assertIn(result['plan']['runtime_status'], ('env_injection_required', 'not_applicable'))
        return result

    def records(self):
        return json.loads(self.config.read_text(encoding='utf-8'))['items']

    def refused(self, code, status, call, *args):
        with self.assertRaises(ConsoleError) as ctx:
            call(*args)
        self.assertEqual((ctx.exception.code, ctx.exception.status), (code, status), ctx.exception.message)
        return ctx.exception

    def assert_common_unchanged(self):
        self.assertEqual({rel: sha(self.repo / rel) for rel in self.common_before}, self.common_before)

    def test_all_ids_have_independent_report_only_defaults(self):
        state = self.read()
        data = state['data']
        self.assertEqual(data['status'], 'ok')
        self.assertFalse(self.config.exists())
        self.assertEqual([i['action_id'] for i in data['items']], self.ids)
        self.assertEqual(len(set(self.ids)), 286)
        self.assertEqual(data['counts']['total'], 286)
        self.assertEqual(data['counts']['by_engine_key'], ENGINE_COUNTS)
        self.assertEqual(data['counts']['by_engine'], {'MySQL': 63, 'PostgreSQL': 65, 'SQLServer': 63, 'Oracle': 56,
                                                       'Valkey_Redis': 20, 'DynamoDB': 19})
        self.assertEqual(data['counts']['by_mode'], {'report_only': 286, 'approval': 0, 'auto': 0})
        self.assertEqual(data['counts']['configured'], 0)
        self.assertRegex(data['source_hash'], r'^[0-9a-f]{64}$')
        self.assertTrue(data['notes'] and all(isinstance(n, str) for n in data['notes']))
        self.assertTrue(any('자동' in n and '활성화된 것이 아닙니다' in n for n in data['notes']))
        by_id = {i['action_id']: i for i in self.catalog_items}
        for item in data['items']:
            source = by_id[item['action_id']]
            self.assertEqual(set(item), set(AP.DC.SUMMARY_FIELDS) | {'policy'})
            self.assertEqual(item['engine'], source['engine'])
            self.assertEqual(item['case_id'], source['case_id'])
            policy = item['policy']
            self.assertEqual(set(policy), {'mode', 'configured', 'allowed_modes', 'locked_reason', 'linked_action', 'runtime_status', 'notes'})
            self.assertEqual(policy['mode'], 'report_only')
            self.assertIs(policy['configured'], False)
            self.assertEqual(policy['allowed_modes'][0], 'report_only')
            self.assertEqual(policy['runtime_status'], 'env_injection_required' if policy['linked_action'] else 'not_applicable')
            self.assertIsInstance(policy['locked_reason'], str)
            self.assertTrue(any('\uac00' <= c <= '\ud7a3' for c in policy['locked_reason']))
        self.assertEqual(state['revision'], self.store.revision())

    def test_reviewed_linkage_allowlist_and_common_caps(self):
        data = self.read()['data']
        linked = {i['action_id']: i['policy'] for i in data['items'] if i['policy']['linked_action']}
        self.assertEqual(set(linked), set(LINKED))
        self.assertEqual(data['counts']['linked'], 13)
        for action_id, cap in LINKED.items():
            expected = ['report_only', 'approval', 'auto'] if cap == 'auto' else ['report_only', 'approval']
            self.assertEqual(linked[action_id]['allowed_modes'], expected, action_id)
            self.assertIn('실행 경로 연결', ' '.join(linked[action_id]['notes']))
            self.assertEqual('data_lock_waits' in ' '.join(linked[action_id]['notes']),
                             action_id in ('MY-TS-002-A02', 'MY-TS-003-A01', 'MY-TS-006-A01', 'MY-TS-007-A01'), action_id)
        for action_id in EXCLUDED:
            policy = self.policy(action_id, data)
            self.assertEqual(policy['allowed_modes'], ['report_only'], action_id)
            self.assertIsNone(policy['linked_action'])
        others = [i for i in data['items'] if i['action_id'] not in LINKED]
        self.assertEqual(len(others), 273)
        self.assertTrue(all(i['policy']['allowed_modes'] == ['report_only'] for i in others))
        common = {(r['engine'], r['action']): r for r in ai_bridge.policy_sections(self.repo)}
        for action_id in LINKED:
            link = self.policy(action_id, data)['linked_action']
            self.assertEqual(link['common_mode'], common[(link['engine'], link['action'])]['mode'])

    def test_linkage_requires_exact_execution_path_and_engine_key(self):
        doc = json.loads((self.repo / CATALOG_REL).read_text(encoding='utf-8'))
        item = next(i for i in doc['items'] if i['action_id'] == 'MY-TS-002-A02')
        paths = item['execution_linkage']['support_evidence']['execution_path']
        item['execution_linkage']['support_evidence']['execution_path'] = [
            p for p in paths if not p.startswith('ai-agent/policy/action_policy.yaml#mysql>KILL_SESSION')]
        item['execution_linkage']['note'] = 'ai-agent/policy/action_policy.yaml#mysql>KILL_SESSION'
        (self.repo / CATALOG_REL).write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
        policy = self.policy('MY-TS-002-A02')
        self.assertEqual(policy['allowed_modes'], ['report_only'])
        self.assertIsNone(policy['linked_action'])
        item['execution_linkage']['support_evidence']['execution_path'] = paths
        item['engine_key'] = 'postgresql'
        (self.repo / CATALOG_REL).write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
        self.refused('catalog_unavailable', 503, self.read)

    def test_every_mysql_id_saves_report_only_explicitly(self):
        mysql = [i for i in self.catalog_items if i['engine'] == 'MySQL']
        self.assertEqual(len(mysql), 63)
        for index, item in enumerate(mysql, 1):
            self.save(item['action_id'], 'report_only')
            data = self.read()['data']
            self.assertEqual(data['counts']['configured'], index)
            self.assertEqual(self.policy(item['action_id'], data), {**self.policy(item['action_id'], data), 'mode': 'report_only', 'configured': True})
        records = self.records()
        self.assertEqual([r['action_id'] for r in records], sorted(i['action_id'] for i in mysql))
        self.assertTrue(all({k: v for k, v in r.items() if k != 'policy_action'} == {'action_id': r['action_id'], 'engine': 'mysql', 'mode': 'report_only'} for r in records))
        data = self.read()['data']
        self.assertTrue(all(i['policy']['configured'] is (i['engine_key'] == 'mysql') for i in data['items']))
        self.assert_common_unchanged()

    def test_saved_ids_stay_independent(self):
        common_before = ai_bridge.policy_sections(self.repo)
        self.save('MY-TS-002-A02', 'approval')
        data = self.read()['data']
        self.assertEqual(self.policy('MY-TS-002-A02', data)['mode'], 'approval')
        for other in ('MY-TS-003-A01', 'MY-TS-006-A01', 'MY-TS-007-A01'):
            self.assertEqual((self.policy(other, data)['mode'], self.policy(other, data)['configured']), ('report_only', False))
        self.save('PG-TS-010-A01', 'auto')
        data = self.read()['data']
        policy_action_pg = self.policy('PG-TS-010-A01', data)['linked_action']['action']
        self.assertEqual(self.policy('PG-TS-010-A01', data)['mode'], 'auto')
        self.assertEqual((self.policy('PG-TS-029-A01', data)['mode'], self.policy('PG-TS-029-A01', data)['configured']), ('report_only', False))
        self.assertEqual(self.policy('MY-TS-002-A02', data)['mode'], 'approval')
        self.assertEqual(data['counts']['by_mode'], {'report_only': 284, 'approval': 1, 'auto': 1})
        self.assertEqual(self.records(), [
            {'action_id': 'MY-TS-002-A02', 'engine': 'mysql', 'mode': 'approval', 'policy_action': 'KILL_SESSION'},
            {'action_id': 'PG-TS-010-A01', 'engine': 'postgresql', 'mode': 'auto', 'policy_action': policy_action_pg}])
        self.assertEqual(ai_bridge.policy_sections(self.repo), common_before)
        self.assert_common_unchanged()

    def test_revert_removes_record_and_keeps_others(self):
        self.save('MY-TS-002-A02', 'approval')
        self.save('PG-TS-010-A01', 'auto')
        self.refused('activity_not_configured', 422, self.app.draft, USERS['editor'], self.doc('MY-TS-003-A01', 'default'))
        self.save_revert('MY-TS-002-A02')
        data = self.read()['data']
        pol = self.policy('MY-TS-002-A02', data)
        self.assertEqual((pol['mode'], pol['configured']), ('report_only', False))
        self.assertEqual([r['action_id'] for r in self.records()], ['PG-TS-010-A01'])
        self.assertEqual(data['counts']['configured'], 1)
        self.save_revert('PG-TS-010-A01')
        self.assertEqual(self.records(), [])
        self.assertEqual(self.read()['data']['counts']['configured'], 0)

    def test_revert_plan_exposes_restriction_release_to_another_approver(self):
        self.save('MY-TS-002-A02', 'approval')
        before = self.config.read_bytes()
        change = self.draft('MY-TS-002-A02', 'default')
        reviewed = self.app.get_change(USERS['approver'], change['id'])
        warnings = reviewed['plan']['warnings']
        summary = ' '.join(warnings)
        self.assertIn('MY-TS-002-A02', summary)
        self.assertIn('제한 해제', summary)
        self.assertIn('승인 필수 상한이 해제될 수 있습니다', summary)
        self.assertIn('실행기에 정책 파일이 실제 주입된 경우에만', summary)
        self.assertIn('동일 엔진·조치의 다른 항목 제한과 공통 정책', summary)
        self.assertIn('자동 실행(AUTO)으로 복귀할 수 있습니다', summary)
        self.assertIn('재배포 전까지 이전 스냅샷의 제한이 유지됩니다', summary)
        self.assertEqual(self.config.read_bytes(), before)
        self.refused('approval_required', 409, self.apply, change)
        self.approve(change)
        self.assertEqual(self.app.get_change(USERS['approver'], change['id'])['plan']['warnings'], warnings)
        self.assertEqual(self.apply(change)['status'], 'saved_local')
        self.assertEqual(self.records(), [])

    def save_revert(self, action_id):
        change = self.draft(action_id, 'default')
        self.approve(change)
        self.assertEqual(self.apply(change)['status'], 'saved_local')

    def test_runtime_status_is_honest(self):
        data = self.read()['data']
        linked = [i for i in data['items'] if i['policy']['linked_action']]
        self.assertTrue(linked)
        self.assertTrue(all(i['policy']['runtime_status'] == 'env_injection_required' for i in linked))
        self.assertTrue(all(i['policy']['runtime_status'] == 'not_applicable' for i in data['items'] if not i['policy']['linked_action']))
        with patch.dict(os.environ, {AP.ACTIVITY_ENV: str(self.repo / AP.CONFIG_REL)}):
            data = self.read()['data']
            self.assertTrue(all(i['policy']['runtime_status'] == 'env_injection_required' for i in data['items'] if i['policy']['linked_action']))

    def test_legacy_record_without_policy_action_is_shown_unbound(self):
        self.save('MY-TS-002-A02', 'approval')
        doc = json.loads(self.config.read_text(encoding='utf-8'))
        for rec in doc['items']:
            rec.pop('policy_action', None)
        self.config.write_text(json.dumps(doc), encoding='utf-8')
        pol = self.policy('MY-TS-002-A02')
        self.assertEqual((pol['configured'], pol['mode'], pol['runtime_status']), (True, 'approval', 'legacy_unbound'))
        self.assertEqual(json.loads(self.config.read_text(encoding='utf-8')), doc)  # never auto-migrated
        self.save('MY-TS-002-A02', 'approval')
        self.assertEqual(self.policy('MY-TS-002-A02')['runtime_status'], 'env_injection_required')

    def test_noop_and_deploy_refused(self):
        action_id = self.ids[200]
        change = self.save(action_id, 'report_only')
        self.refused('no_change', 400, self.draft, action_id, 'report_only')
        self.refused('live_writes_disabled', 403, self.app.deploy, USERS['admin'], change['id'], {'reason': 'deploy test'})

    def test_permissions(self):
        self.refused('forbidden', 403, self.app.draft, USERS['viewer'], self.doc('MY-TS-001-A01', 'report_only'))
        self.refused('forbidden', 403, self.app.draft, USERS['approver'], self.doc('MY-TS-001-A01', 'report_only'))
        change = self.draft('MY-TS-001-A01', 'report_only')
        self.refused('forbidden', 403, self.app.approve, USERS['editor'], change['id'], {'reason': 'self approve'})
        self.refused('forbidden', 403, self.app.approve, USERS['viewer'], change['id'], {'reason': 'viewer'})
        self.refused('approval_required', 409, self.apply, change)
        self.approve(change)
        self.refused('forbidden', 403, self.app.apply, USERS['approver'], change['id'], {'reason': 'approver apply'})
        self.refused('forbidden', 403, self.app.apply, USERS['editor'], change['id'], {'reason': 'editor apply'})
        self.assertFalse(self.config.exists())
        self.apply(change)
        self.assertTrue(self.policy('MY-TS-001-A01')['configured'])
        self.refused('forbidden', 403, self.app.activity_policies, {'name': 'x', 'role': 'guest'})

    def test_invalid_payloads_are_refused_without_writing(self):
        state = self.read()
        good = {'action_id': 'MY-TS-002-A02', 'engine': 'mysql', 'mode': 'approval', 'source_hash': state['data']['source_hash']}
        cases = [
            ({**good, 'extra': 1}, 'invalid_activity_policy', 400),
            ({k: v for k, v in good.items() if k != 'mode'}, 'invalid_activity_policy', 400),
            ({**good, 'mode': 1}, 'invalid_activity_policy', 400),
            ({**good, 'action_id': '../x'}, 'invalid_activity_policy', 400),
            ({**good, 'source_hash': 'abc'}, 'invalid_activity_policy', 400),
            ({**good, 'mode': 'AUTO'}, 'invalid_activity_mode', 400),
            ({**good, 'mode': 'blocked'}, 'invalid_activity_mode', 400),
            ({**good, 'action_id': 'MY-TS-999-A99'}, 'activity_not_found', 404),
            ({**good, 'engine': 'MySQL'}, 'activity_engine_mismatch', 400),
            ({**good, 'engine': 'postgresql'}, 'activity_engine_mismatch', 400),
            ({**good, 'mode': 'auto'}, 'activity_mode_not_allowed', 422),
            ({**good, 'action_id': 'MY-TS-001-A01', 'mode': 'approval'}, 'activity_mode_not_allowed', 422),
            ({**good, 'action_id': 'PG-TS-001-A01', 'engine': 'postgresql'}, 'activity_mode_not_allowed', 422),
            ({**good, 'action_id': 'PG-TS-002-A02', 'engine': 'postgresql'}, 'activity_mode_not_allowed', 422),
            ({**good, 'source_hash': '0' * 64}, 'source_changed', 409),
        ]
        for payload, code, status in cases:
            doc = {'section': 'activity_policies', 'payload': payload, 'base_revision': state['revision'], 'reason': 'invalid case'}
            self.refused(code, status, self.app.draft, USERS['editor'], doc)
        self.refused('revision_conflict', 409, self.app.draft, USERS['editor'],
                     {'section': 'activity_policies', 'payload': good, 'base_revision': state['revision'] + 5, 'reason': 'stale revision'})
        self.assertFalse(self.config.exists())

    def test_dependency_change_after_approval_is_409(self):
        mutations = {
            'action_policy': lambda: (self.repo / COMMON[0]).write_bytes((self.repo / COMMON[0]).read_bytes() + b'\n# changed\n'),
            'overlay_created': lambda: (self.repo / OVERLAY_REL).write_text('version: 1\nengines: {}\n', encoding='utf-8'),
            'tool': lambda: (self.repo / 'ai-agent/tools/mysql_action_tools.py').write_bytes((self.repo / 'ai-agent/tools/mysql_action_tools.py').read_bytes() + b'\n# x\n'),
            'new_tool': lambda: (self.repo / 'ai-agent/tools/zz_new.py').write_text('X = 1\n', encoding='utf-8'),
            'guard': lambda: (self.repo / COMMON[3]).write_bytes((self.repo / COMMON[3]).read_bytes() + b'\n# x\n'),
            'catalog_same_size': lambda: self.same_size_catalog_change(),
            'rules_module': lambda: (self.repo / 'central-console/dbops_console/activity_policies.py').write_bytes(
                (self.repo / 'central-console/dbops_console/activity_policies.py').read_bytes() + b'\n# x\n'),
            'config_external': lambda: self.config.write_text(json.dumps({'schema': AP.SCHEMA, 'items': []}), encoding='utf-8'),
        }
        for name, mutate in mutations.items():
            with self.subTest(name):
                self.setUp()
                change = self.draft('MY-TS-002-A02', 'approval')
                self.approve(change)
                before = sha(self.config)
                mutate()
                after_mutation = sha(self.config)
                self.refused('source_changed', 409, self.apply, change)
                self.assertEqual(sha(self.config), after_mutation)
                self.assertEqual(self.app.get_change(USERS['viewer'], change['id'])['status'], 'approved')
                del before

    def same_size_catalog_change(self):
        path = self.repo / CATALOG_REL
        raw = path.read_bytes()
        stat = path.stat()
        changed = raw.replace(b'"revision": "2026-10-25"', b'"revision": "2026-10-26"', 1)
        self.assertNotEqual(changed, raw)
        self.assertEqual(len(changed), len(raw))
        path.write_bytes(changed)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    def test_source_hash_covers_dependencies(self):
        base = self.read()['data']['source_hash']
        targets = [CATALOG_REL, AP.CONFIG_REL, OVERLAY_REL, 'ai-agent/policy/policy_engine.py',
                   'central-console/dbops_console/diagnostic_catalog.py', 'central-console/dbops_console/ai_bridge.py',
                   'ai-agent/tools/db_action_tools.py', *COMMON]
        for rel in targets:
            with self.subTest(rel):
                self.setUp()
                path = self.repo / rel
                original = path.read_bytes() if path.exists() else None
                if rel == AP.CONFIG_REL:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps({'schema': AP.SCHEMA, 'items': []}), encoding='utf-8')
                elif rel == OVERLAY_REL:
                    path.write_text('version: 1\nengines: {}\n', encoding='utf-8')
                elif rel == CATALOG_REL:
                    self.same_size_catalog_change()
                else:
                    path.write_bytes(original + b'\n# hash\n')
                self.assertNotEqual(AP.current_hash(self.repo), base)
        self.setUp()
        self.assertEqual(AP.current_hash(self.repo), base)
        overlay = self.root / 'env-overlay.yaml'
        overlay.write_text('version: 1\nengines: {}\n', encoding='utf-8')
        with patch.dict(os.environ, {'AIOPS_CONSOLE_POLICY_FILE': str(overlay)}):
            self.assertNotEqual(AP.current_hash(self.repo), base)

    def test_revision_conflict_between_two_ids(self):
        first = self.draft('MY-TS-002-A02', 'approval')
        second = self.draft('PG-TS-010-A01', 'auto')
        self.approve(first)
        self.approve(second)
        self.apply(first)
        self.refused('revision_conflict', 409, self.apply, second)
        self.assertEqual([r['action_id'] for r in self.records()], ['MY-TS-002-A02'])

    def test_corrupt_config_fails_closed(self):
        valid = {'action_id': 'MY-TS-002-A02', 'engine': 'mysql', 'mode': 'approval'}
        cases = {
            'json': '{',
            'duplicate_key': '{"schema": "%s", "schema": "%s", "items": []}' % (AP.SCHEMA, AP.SCHEMA),
            'nan': '{"schema": "%s", "items": [], "x": NaN}' % AP.SCHEMA,
            'schema': json.dumps({'schema': 'other', 'items': []}),
            'extra_root': json.dumps({'schema': AP.SCHEMA, 'items': [], 'more': 1}),
            'items_type': json.dumps({'schema': AP.SCHEMA, 'items': {}}),
            'record_keys': json.dumps({'schema': AP.SCHEMA, 'items': [{**valid, 'linked_action': 'KILL_SESSION'}]}),
            'duplicate_record': json.dumps({'schema': AP.SCHEMA, 'items': [valid, valid]}),
            'unknown_id': json.dumps({'schema': AP.SCHEMA, 'items': [{**valid, 'action_id': 'MY-TS-999-A99'}]}),
            'engine_display': json.dumps({'schema': AP.SCHEMA, 'items': [{**valid, 'engine': 'MySQL'}]}),
            'mode_over_cap': json.dumps({'schema': AP.SCHEMA, 'items': [{**valid, 'mode': 'auto'}]}),
            'unlinked_approval': json.dumps({'schema': AP.SCHEMA, 'items': [{**valid, 'action_id': 'MY-TS-001-A01'}]}),
            'mode_unknown': json.dumps({'schema': AP.SCHEMA, 'items': [{**valid, 'mode': 'off'}]}),
            'utf8': b'\xff\xfe',
        }
        orphan_cases = {'unknown_id', 'engine_display'}
        for name, text in cases.items():
            with self.subTest(name):
                self.setUp()
                if name in orphan_cases:
                    self.config.parent.mkdir(parents=True, exist_ok=True)
                    self.config.write_bytes(text.encode('utf-8'))
                    data = self.read()['data']   # read-only display, never a blanket 503
                    self.assertEqual(len(data['unrecognized_records']), 1)
                    self.assertEqual(data['unrecognized_records'][0]['status'], 'legacy_unbound')
                    self.assertEqual(data['counts']['configured'], 0)
                    self.refused('activity_policies_invalid', 503, self.app.plan, 'activity_policies',
                                 {'action_id': 'MY-TS-001-A01', 'engine': 'mysql', 'mode': 'report_only',
                                  'source_hash': AP.current_hash(self.repo)})
                    self.assertEqual(self.config.read_bytes(), text.encode('utf-8'))
                    continue
                self.config.parent.mkdir(parents=True, exist_ok=True)
                raw = text if isinstance(text, bytes) else text.encode('utf-8')
                self.config.write_bytes(raw)
                self.refused('activity_policies_invalid', 503, self.read)
                self.refused('activity_policies_invalid', 503, self.app.plan, 'activity_policies',
                             {'action_id': 'MY-TS-001-A01', 'engine': 'mysql', 'mode': 'report_only',
                              'source_hash': AP.current_hash(self.repo)})
                self.assertEqual(self.config.read_bytes(), raw)

    def test_mismatched_explicit_action_is_orphan_and_blocks_save(self):
        self.save("MY-TS-002-A02", "approval")
        original = self.config.read_bytes()
        mismatched = original.replace(b"KILL_SESSION", b"ANALYZE_TABLE")
        self.config.write_bytes(mismatched)
        data = self.read()["data"]
        self.assertEqual(data["unrecognized_records"][0]["reason"], "연결 조치 불일치")
        self.assertEqual(data["unrecognized_records"][0]["runtime_effect"], "all_auto_report_only_for_engine")
        self.assertEqual(data["counts"]["configured"], 0)
        self.refused("activity_policies_invalid", 503, self.app.plan, "activity_policies",
                     {"action_id": "MY-TS-001-A01", "engine": "mysql", "mode": "report_only",
                      "source_hash": AP.current_hash(self.repo)})
        self.assertEqual(self.config.read_bytes(), mismatched)

    def test_unknown_engine_is_visible_but_save_is_blocked(self):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps({"schema": AP.SCHEMA, "items": [{"action_id": "OUTSIDE", "engine": "unmapped",
                                                           "mode": "auto", "policy_action": "ANALYZE"}]})
        self.config.write_text(raw, encoding="utf-8")
        data = self.read()["data"]
        self.assertEqual(data["unrecognized_records"][0]["runtime_effect"], "policy_file_unreadable_all_actions_blocked")
        self.refused("activity_policies_invalid", 503, self.app.plan, "activity_policies",
                     {"action_id": "MY-TS-001-A01", "engine": "mysql", "mode": "report_only",
                      "source_hash": AP.current_hash(self.repo)})

    def test_shared_runtime_classifier_displays_four_outcomes_and_blocks_orphan_save(self):
        classifier = AP.ai_bridge.console_policy_module(self.repo).classify_activity_record
        cases = [
            ({"action_id": "MY-TS-002-A02", "engine": "mysql", "mode": "approval", "policy_action": "KILL_SESSION"}, "matched", None),
            ({"action_id": "MY-TS-002-A02", "engine": "mysql", "mode": "approval", "policy_action": "invalid action!"}, "orphan", "연결 조치 형식 오류"),
            ({"action_id": "MY-TS-002-A02", "engine": "mysql", "mode": "approval", "policy_action": "ANALYZE_TABLE"}, "orphan", "연결 조치 불일치"),
            ({"action_id": "MY-TS-002-A02", "engine": "unmapped", "mode": "approval", "policy_action": "KILL_SESSION"}, "invalid_engine", "엔진 식별 불가"),
        ]
        for record, verdict, reason in cases:
            with self.subTest(verdict=verdict, record=record):
                self.setUp()
                self.assertEqual(classifier(record)[0], verdict)
                self.config.parent.mkdir(parents=True, exist_ok=True)
                self.config.write_text(json.dumps({"schema": AP.SCHEMA, "items": [record]}), encoding="utf-8")
                data = self.read()["data"]
                if verdict == "matched":
                    self.assertEqual(data["counts"]["configured"], 1)
                    self.assertEqual(data["unrecognized_records"], [])
                    continue
                self.assertEqual(data["counts"]["configured"], 0)
                orphan = data["unrecognized_records"][0]
                self.assertEqual(orphan["reason"], reason)
                self.assertEqual(orphan["runtime_effect"], "policy_file_unreadable_all_actions_blocked"
                                 if verdict == "invalid_engine" else "all_auto_report_only_for_engine")
                self.refused("activity_policies_invalid", 503, self.app.plan, "activity_policies",
                             {"action_id": "MY-TS-001-A01", "engine": "mysql", "mode": "report_only",
                              "source_hash": AP.current_hash(self.repo)})

    def test_catalog_link_drift_shows_actual_runtime_effect_before_cleanup(self):
        catalog = self.repo / CATALOG_REL
        doc = json.loads(catalog.read_text(encoding="utf-8"))
        item = next(row for row in doc["items"] if row["action_id"] == "MY-TS-002-A02")
        paths = item["execution_linkage"]["support_evidence"]["execution_path"]
        item["execution_linkage"]["support_evidence"]["execution_path"] = [
            path for path in paths if not path.startswith("ai-agent/policy/action_policy.yaml#mysql>KILL_SESSION")]
        catalog.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        cases = (
            ({"action_id": "MY-TS-002-A02", "engine": "mysql", "mode": "report_only", "policy_action": "KILL_SESSION"}, "linked_action_report_only"),
            ({"action_id": "MY-TS-002-A02", "engine": "mysql", "mode": "approval", "policy_action": "KILL_SESSION"}, "linked_action_approval_cap"),
            ({"action_id": "MY-TS-002-A02", "engine": "mysql", "mode": "auto", "policy_action": "KILL_SESSION"}, "none_beyond_report_only"),
            ({"action_id": "MY-TS-002-A02", "engine": "mysql", "mode": "report_only"}, "linked_action_report_only"),
            ({"action_id": "MY-TS-002-A02", "engine": "mysql", "mode": "approval"}, "linked_action_report_only"),
            ({"action_id": "MY-TS-002-A02", "engine": "mysql", "mode": "auto"}, "linked_action_report_only"),
        )
        self.config.parent.mkdir(parents=True, exist_ok=True)
        for record, effect in cases:
            with self.subTest(record=record):
                self.config.write_text(json.dumps({"schema": AP.SCHEMA, "items": [record]}), encoding="utf-8")
                orphan = self.read()["data"]["unrecognized_records"]
                self.assertEqual(len(orphan), 1)
                self.assertEqual(orphan[0]["reason"], "카탈로그 실행 연결 근거 불일치")
                self.assertEqual(orphan[0]["runtime_effect"], effect)
                self.refused("activity_policies_invalid", 503, self.app.plan, "activity_policies",
                             {"action_id": "MY-TS-001-A01", "engine": "mysql", "mode": "report_only",
                              "source_hash": AP.current_hash(self.repo)})
                self.assertEqual(self.records(), [record])

    def cleanup_doc(self, action_ids=None, source_hash=None):
        state = self.read()
        orphans = state["data"]["unrecognized_records"]
        return {"section": "activity_policies", "base_revision": state["revision"], "reason": "review every orphan",
                "payload": {"remove_orphans": True,
                            "action_ids": [o["action_id"] for o in orphans] if action_ids is None else action_ids,
                            "source_hash": state["data"]["source_hash"] if source_hash is None else source_hash}}

    def test_orphan_cleanup_requires_full_scope_and_reviewed_approval(self):
        known = {"action_id": "MY-TS-002-A02", "engine": "mysql", "mode": "approval", "policy_action": "KILL_SESSION"}
        orphans = [{"action_id": aid, "engine": "mysql", "mode": "auto"} for aid in ("OUTSIDE_A", "OUTSIDE_B")]
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(json.dumps({"schema": AP.SCHEMA, "items": [known, *orphans]}), encoding="utf-8")
        before = self.config.read_bytes()
        self.refused("activity_policies_invalid", 503, self.app.draft, USERS["editor"], self.doc("MY-TS-002-A02", "report_only"))
        cleanup = self.cleanup_doc()
        for bad in ([], ["OUTSIDE_A"], ["OUTSIDE_A", "OUTSIDE_A"], ["OUTSIDE_A", "OUTSIDE_B", "EXTRA"]):
            with self.subTest(action_ids=bad):
                candidate = {**cleanup, "payload": {**cleanup["payload"], "action_ids": bad}}
                with self.assertRaises(ConsoleError):
                    self.app.draft(USERS["editor"], candidate)
                self.assertEqual(self.config.read_bytes(), before)
        for extra in ({"remove_orphans": False}, {"extra": 1}, {"source_hash": "0" * 64}):
            with self.subTest(extra=extra):
                candidate = {**cleanup, "payload": {**cleanup["payload"], **extra}}
                with self.assertRaises(ConsoleError):
                    self.app.draft(USERS["editor"], candidate)
                self.assertEqual(self.config.read_bytes(), before)
        change = self.app.draft(USERS["editor"], cleanup)
        self.assertIsNone(self.store.get(change["id"])["previous_payload"])
        reviewed = self.app.get_change(USERS["approver"], change["id"])
        warnings = reviewed["plan"]["warnings"]
        summary = " ".join(warnings)
        self.assertIn("2건: 해당 엔진의 자동 실행을 보고 전용으로 묶던 제한이 해제될 수 있습니다", summary)
        self.assertIn("실행기에 정책 파일이 실제 주입된 경우에만", summary)
        self.assertIn("자동 실행(AUTO)으로 복귀할 수 있습니다", summary)
        self.assertIn("별도 재빌드·재배포", summary)
        self.assertEqual(change["status"], "draft")
        self.assertEqual(self.config.read_bytes(), before)
        self.refused("approval_required", 409, self.apply, change)
        self.approve(change)
        self.assertEqual(self.apply(change)["status"], "saved_local")
        self.assertEqual(self.records(), [known])
        self.assertEqual(self.app.get_change(USERS["approver"], change["id"])["plan"]["warnings"], warnings)
        self.assertEqual(self.read()["data"]["unrecognized_records"], [])
        self.refused("rollback_unavailable", 409, self.app.rollback, USERS["editor"], change["id"],
                     {"reason": "restore contaminated records", "base_revision": self.store.revision()})
        self.refused("live_writes_disabled", 403, self.app.deploy, USERS["admin"], change["id"],
                     {"reason": "do not publish"})
        enabled = Service(self.repo, self.store, live_enabled=True, live_writes_enabled=True,
                          runner=lambda *_args, **_kwargs: self.fail("policy cleanup must not publish"))
        self.refused("deployment_plan_required", 409, enabled.deploy, USERS["admin"], change["id"],
                     {"reason": "do not publish"})
        self.assert_common_unchanged()

    def test_orphan_cleanup_preserves_full_legacy_ids_and_never_matches_a_prefix(self):
        prefix = "OUTSIDE_" + "x" * 142
        long_a, long_b = prefix + "A", prefix + "B"
        legacy_ids = [long_a, long_b, "오래된 활동 ID", "OUTSIDE with spaces"]
        known = {"action_id": "MY-TS-002-A02", "engine": "mysql", "mode": "approval", "policy_action": "KILL_SESSION"}
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(json.dumps({"schema": AP.SCHEMA, "items": [known] + [
            {"action_id": aid, "engine": "mysql", "mode": "auto"} for aid in legacy_ids]}, ensure_ascii=False), encoding="utf-8")
        before = self.config.read_bytes()
        displayed = self.read()["data"]["unrecognized_records"]
        self.assertEqual([row["action_id"] for row in displayed], legacy_ids)
        self.assertEqual(displayed[0]["display_id"], displayed[1]["display_id"])
        self.assertEqual(displayed[0]["display_id"], long_a[:100] + "…")
        self.assertEqual([row["display_id"] for row in displayed[2:]], legacy_ids[2:])
        cleanup = self.cleanup_doc()
        for wrong in ([long_a[:100], *legacy_ids[1:]], [long_a, *legacy_ids[2:]],
                      [long_b, *legacy_ids[2:]], [long_a, long_a, *legacy_ids[2:]]):
            with self.subTest(wrong=wrong):
                candidate = {**cleanup, "payload": {**cleanup["payload"], "action_ids": wrong}}
                with self.assertRaises(ConsoleError):
                    self.app.draft(USERS["editor"], candidate)
                self.assertEqual(self.config.read_bytes(), before)
        change = self.app.draft(USERS["editor"], cleanup)
        self.assertEqual(change["status"], "draft")
        self.assertEqual(self.config.read_bytes(), before)
        self.approve(change)
        self.assertEqual(self.apply(change)["status"], "saved_local")
        self.assertEqual(self.records(), [known])
        self.assertEqual(self.read()["data"]["unrecognized_records"], [])

    def test_orphan_cleanup_refuses_source_changes_before_apply(self):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        row = {"action_id": "OUTSIDE", "engine": "postgresql", "mode": "auto"}
        self.config.write_text(json.dumps({"schema": AP.SCHEMA, "items": [row]}), encoding="utf-8")
        change = self.app.draft(USERS["editor"], self.cleanup_doc())
        self.approve(change)
        changed = {"schema": AP.SCHEMA, "items": [row, {"action_id": "NEW", "engine": "redis", "mode": "auto"}]}
        self.config.write_text(json.dumps(changed), encoding="utf-8")
        self.refused("source_changed", 409, self.apply, change)
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8")), changed)

    def test_duplicate_unknown_id_is_rejected_instead_of_overwriting_an_orphan(self):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        record = {"action_id": "OUTSIDE", "engine": "mysql", "mode": "auto"}
        self.config.write_text(json.dumps({"schema": AP.SCHEMA, "items": [record, record]}), encoding="utf-8")
        self.refused("activity_policies_invalid", 503, self.read)

    def test_catalog_problems_fail_closed(self):
        path = self.repo / CATALOG_REL
        doc = json.loads(path.read_text(encoding='utf-8'))
        def write(d):
            path.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')
        cases = {
            'missing': lambda: path.unlink(),
            'total_mismatch': lambda: write({**doc, 'counts': {**doc['counts'], 'total_entries': 285}}),
            'total_missing': lambda: write({**doc, 'counts': {k: v for k, v in doc['counts'].items() if k != 'total_entries'}}),
            'by_engine_mismatch': lambda: write({**doc, 'counts': {**doc['counts'], 'by_engine': {**doc['counts']['by_engine'], 'MySQL': 62}}}),
            'unknown_engine': lambda: write({**doc, 'items': [{**doc['items'][0], 'engine': 'Mongo'}] + doc['items'][1:]}),
            'duplicate_key': lambda: path.write_text(path.read_text(encoding='utf-8').replace('{', '{"schema": "x", ', 1), encoding='utf-8'),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                self.setUp()
                mutate()
                error = self.refused('catalog_unavailable', 503, self.read)
                self.assertNotIn(str(self.repo), error.message)

    def test_stricter_common_policy_is_preserved(self):
        (self.repo / OVERLAY_REL).write_text(
            'version: 1\nmanaged: true\ndefault_mode: report_only\nengines:\n  postgresql:\n    ANALYZE: approval\n', encoding='utf-8')
        data = self.read()['data']
        self.assertEqual(self.policy('PG-TS-010-A01', data)['allowed_modes'], ['report_only', 'approval'])
        self.assertEqual(self.policy('MY-TS-002-A02', data)['allowed_modes'], ['report_only'])
        self.assertEqual(self.policy('PG-TS-003-A02', data)['allowed_modes'], ['report_only'])
        (self.repo / OVERLAY_REL).write_text('version: 1\nengines: [\n', encoding='utf-8')
        data = self.read()['data']
        self.assertTrue(all(i['policy']['allowed_modes'] == ['report_only'] for i in data['items']))
        (self.repo / OVERLAY_REL).unlink()
        self.save('MY-TS-002-A02', 'approval')
        (self.repo / OVERLAY_REL).write_text('version: 1\nengines:\n  mysql:\n    KILL_SESSION: report_only\n', encoding='utf-8')
        error = self.refused('activity_policies_invalid', 503, self.read)
        self.assertIn('MY-TS-002-A02', error.message)
        self.assertIn('report_only', error.message)
        self.refused('activity_policies_invalid', 503, self.app.plan, 'activity_policies',
                     {'action_id': 'MY-TS-001-A01', 'engine': 'mysql', 'mode': 'report_only',
                      'source_hash': AP.current_hash(self.repo)})

    def test_common_policy_unreadable_fails_closed(self):
        (self.repo / COMMON[0]).unlink()
        self.refused('common_policy_unavailable', 503, self.read)

    def test_rollback(self):
        first = self.save('MY-TS-002-A02', 'approval')
        self.refused('rollback_unavailable', 409, self.app.rollback, USERS['editor'], first['id'],
                     {'reason': 'rollback new record', 'base_revision': self.store.revision()})
        second = self.save('MY-TS-002-A02', 'report_only')
        restore = self.app.rollback(USERS['editor'], second['id'], {'reason': 'rollback test', 'base_revision': self.store.revision()})
        self.assertEqual(restore['plan']['mode'], 'approval')
        self.approve(restore)
        self.apply(restore)
        self.assertEqual(self.policy('MY-TS-002-A02')['mode'], 'approval')
        self.assertEqual(self.records(), [{'action_id': 'MY-TS-002-A02', 'engine': 'mysql', 'mode': 'approval', 'policy_action': 'KILL_SESSION'}])


if __name__ == '__main__':
    unittest.main()
