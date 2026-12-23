"""Offline contract tests for declared CloudWatch metric scope and installer wiring."""
import copy
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
RELEASE_BUILDER = ROOT / 'installer/console/host/build-release.py'
LIB = ROOT / 'installer/scripts/lib'
sys.path.insert(0, str(ROOT / 'scripts/lib'))
sys.path.insert(0, str(LIB))
import dbops_cloudwatch_scope as scope
import dbops_scrape_publication as publication
from test_target_exclusions import extract_shell_function, relabel

ACCOUNT = '111122223333'
REGION = 'ap-northeast-2'
BASE = {'aws_account_id': ACCOUNT, 'aws_region': REGION,
        'monitoring': {'cloudwatch': {'mode': 'exclusive'}},
        'databases': {'aurora_mysql': [], 'rds_sqlserver': [], 'elasticache_redis': [], 'dynamodb': []}}


def _run_command(argv, **kwargs):
    """Run a test command from a list-form argv (never a shell string) with subprocess.run's own semantics."""
    if not isinstance(argv, list):
        raise TypeError('argv must be a list')
    call = [argv]
    return subprocess.run(*call, **kwargs)


def _completed(returncode, stdout, stderr):
    """Fake subprocess.run result with empty args, as the AWS CLI wrapper would receive."""
    fields = [[], returncode, stdout, stderr]
    return subprocess.CompletedProcess(*fields)


def _resolve_bash():
    """Locate the test shell: bash on PATH, else Git for Windows under %LOCALAPPDATA%."""
    return shutil.which('bash') or str(Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs/Git/bin/bash.exe')


def config(**databases):
    result = copy.deepcopy(BASE)
    result['databases'].update(databases)
    return result


def arn(service, resource):
    return 'arn:aws:%s:%s:%s:%s' % (service, REGION, ACCOUNT, resource)


class FakeAws:
    def __init__(self, **rows):
        self.rows = rows
        self.calls = []
        self.identity = {'Account': ACCOUNT, 'Arn': 'arn:aws:sts::%s:assumed-role/offline/test' % ACCOUNT}

    def caller_identity(self):
        self.calls.append(('get-caller-identity', None))
        if isinstance(self.identity, Exception):
            raise self.identity
        return self.identity

    def __call__(self, service, operation, key, identifier, result):
        self.calls.append((operation, identifier))
        answer = self.rows.get((operation, identifier), [])
        if isinstance(answer, Exception):
            raise answer
        return answer


class ScopeTests(unittest.TestCase):
    def test_rds_cluster_members_and_info_survive_foreign_db_drops(self):
        aws = FakeAws()
        aws.rows['describe-db-clusters', 'ours'] = [{
            'DBClusterIdentifier': 'ours', 'Endpoint': 'ours.cluster-abc.ap-northeast-2.rds.amazonaws.com', 'DBClusterMembers': [
                {'DBInstanceIdentifier': 'ours-writer'}, {'DBInstanceIdentifier': 'ours-reader'}]}]
        cfg = config(aurora_mysql=[{'name': 'label-is-not-id', 'endpoint': 'ours.cluster-abc.ap-northeast-2.rds.amazonaws.com'}],
                     dynamodb=[{'table_name': 'Orders'}])
        rules = scope.resolve(cfg, aws=aws, log=lambda message: None)
        for name in [arn('rds', 'db:ours-writer'), arn('rds', 'db:ours-reader'),
                     arn('rds', 'cluster:ours'), arn('dynamodb', 'table/Orders')]:
            self.assertEqual(relabel(rules, {'name': name})['name'], name)
        for name in [arn('rds', 'db:m1db-apg-1'), arn('rds', 'db:m1db-mysql'),
                     arn('rds', 'db:m1db-pg17'), arn('dynamodb', 'table/Other')]:
            self.assertIsNone(relabel(rules, {'name': name}))
        self.assertIsNone(relabel(rules, {'name': 'arn:aws:dynamodb:ap-northeast-2:444455556666:table/Orders'}))
        for labels in (
                       {'aws_dynamodb_account_metric': '1'}, {'name': 'yace_aws_api_requests_total'},
                       {'__name__': 'yace_aws_api_requests_total'}):
            self.assertEqual(relabel(rules, labels), labels)
        self.assertTrue(scope.valid_metric_rules(rules))
        self.assertTrue(publication._platform_owned({'job_name': 'cloudwatch', 'static_configs': [
            {'targets': ['cloudwatch-exporter:5000']}], 'metric_relabel_configs': rules},
            {'account_id': ACCOUNT, 'region': REGION}))

    def test_instance_endpoint_keeps_cluster_info_but_not_siblings(self):
        aws = FakeAws()
        aws.rows['describe-db-instances', 'ours-reader'] = [{
            'DBInstanceIdentifier': 'ours-reader', 'DBClusterIdentifier': 'ours',
            'Endpoint': {'Address': 'ours-reader.abc.ap-northeast-2.rds.amazonaws.com'}}]
        rules = scope.resolve(config(aurora_mysql=[{'name': 'alias',
            'endpoint': 'ours-reader.abc.ap-northeast-2.rds.amazonaws.com'}]), aws=aws, log=lambda m: None)
        self.assertIsNotNone(relabel(rules, {'name': arn('rds', 'cluster:ours')}))
        self.assertIsNotNone(relabel(rules, {'name': arn('rds', 'db:ours-reader')}))
        self.assertIsNone(relabel(rules, {'name': arn('rds', 'db:ours-writer')}))
        self.assertEqual(aws.calls, [('get-caller-identity', None), ('describe-db-instances', 'ours-reader')])

    def test_missing_endpoint_does_not_use_the_name_label_as_an_aws_identifier(self):
        aws = FakeAws()
        aws.rows['describe-db-instances', 'other'] = [{'DBInstanceIdentifier': 'other'}]
        warnings = []
        rules = scope.resolve(config(rds_sqlserver=[{'name': 'other'}]), aws=aws, log=warnings.append)
        self.assertEqual(aws.calls, [('get-caller-identity', None)])
        self.assertIsNone(relabel(rules, {'name': arn('rds', 'db:other')}))
        self.assertTrue(any('no CloudWatch metrics' in warning for warning in warnings))

    def test_elasticache_node_endpoint_uses_parent_replication_members(self):
        aws = FakeAws()
        host = 'dbops-e2e-valkey-001.abc.ap-northeast-2.cache.amazonaws.com'
        aws.rows['describe-replication-groups', 'dbops-e2e-valkey'] = [{
            'ReplicationGroupId': 'dbops-e2e-valkey', 'MemberClusters': [
                'dbops-e2e-valkey-001', 'dbops-e2e-valkey-002'], 'NodeGroups': [{
                'NodeGroupMembers': [{'Endpoint': {'Address': host}}]}]}]
        rules = scope.resolve(config(elasticache_redis=[{'name': 'alias', 'endpoint': host}]),
                              aws=aws, log=lambda m: None)
        for member in ('001', '002'):
            self.assertIsNotNone(relabel(rules, {'name': arn('elasticache', 'cluster:dbops-e2e-valkey-' + member)}))
        self.assertIsNone(relabel(rules, {'name': arn('elasticache', 'cluster:m1db-cache-001')}))
        self.assertEqual(aws.calls, [('get-caller-identity', None), ('describe-replication-groups', 'dbops-e2e-valkey-001'), ('describe-replication-groups', 'dbops-e2e-valkey')])

    def test_elasticache_master_and_replica_endpoints(self):
        for prefix in ('master', 'clustercfg', 'replica'):
            aws = FakeAws()
            host = prefix + '.group.abc.apn2.cache.amazonaws.com'
            aws.rows['describe-replication-groups', 'group'] = [{
                'ReplicationGroupId': 'group', 'MemberClusters': ['group-001'],
                'ConfigurationEndpoint': {'Address': host}}]
            rules = scope.resolve(config(elasticache_redis=[{'name': 'alias', 'endpoint': host}]),
                                  aws=aws, log=lambda m: None)
            self.assertIsNotNone(relabel(rules, {'name': arn('elasticache', 'cluster:group-001')}))
        aws = FakeAws()
        aws.rows['describe-replication-groups', 'single'] = [
            {'ReplicationGroupId': 'single', 'MemberClusters': ['single']}]
        rules = scope.resolve(config(elasticache_redis=[{'name': 'single'}]), aws=aws, log=lambda m: None)
        self.assertIsNone(relabel(rules, {'name': arn('elasticache', 'cluster:single')}))
        self.assertEqual(aws.calls, [('get-caller-identity', None)])

    def test_aws_endpoint_mismatch_and_region_reject_keep(self):
        aws = FakeAws()
        host = 'ours.cluster-abc.ap-northeast-2.rds.amazonaws.com'
        aws.rows['describe-db-clusters', 'ours'] = [{
            'DBClusterIdentifier': 'ours', 'Endpoint': 'other.cluster-abc.ap-northeast-2.rds.amazonaws.com',
            'DBClusterMembers': [{'DBInstanceIdentifier': 'ours-writer'}]}]
        warnings = []
        rules = scope.resolve(config(aurora_mysql=[{'name': 'ours', 'endpoint': host}]), aws=aws, log=warnings.append)
        self.assertIsNone(relabel(rules, {'name': arn('rds', 'db:ours-writer')}))
        self.assertEqual(len([m for m in warnings if 'WARNING:' in m]), 1)
        self.assertIn('console draft: monitoring.cloudwatch_scope: account, no UI selector', warnings[0])
        aws.calls.clear()
        wrong_region = host.replace(REGION, 'us-east-1')
        scope.resolve(config(aurora_mysql=[{'name': 'ours', 'endpoint': wrong_region}]), aws=aws, log=lambda m: None)
        self.assertEqual(aws.calls, [('get-caller-identity', None)])
        aws.rows['describe-db-clusters', 'ours'][0]['Endpoint'] = host.upper() + '.'
        rules = scope.resolve(config(aurora_mysql=[{'name': 'ours', 'endpoint': host}]), aws=aws, log=lambda m: None)
        self.assertIsNotNone(relabel(rules, {'name': arn('rds', 'db:ours-writer')}))

    def test_cross_partition_account_region_drop_and_publication_binding(self):
        for region, part in (('ap-northeast-2', 'aws'), ('cn-north-1', 'aws-cn'), ('us-gov-west-1', 'aws-us-gov')):
            cfg = config(dynamodb=[{'table_name': 'Orders'}])
            cfg['aws_region'] = region
            aws = FakeAws()
            aws.identity['Arn'] = 'arn:%s:sts::%s:assumed-role/offline/test' % (part, ACCOUNT)
            rules = scope.resolve(cfg, aws=aws, log=lambda m: None)
            owned = 'arn:%s:dynamodb:%s:%s:table/Orders' % (part, region, ACCOUNT)
            self.assertIsNotNone(relabel(rules, {'name': owned}))
            for foreign in ('arn:aws:dynamodb:%s:%s:table/Orders' % (region, ACCOUNT),
                            'arn:aws-cn:dynamodb:%s:%s:table/Orders' % (region, ACCOUNT),
                            'arn:aws-us-gov:dynamodb:%s:%s:table/Orders' % (region, ACCOUNT),
                            'arn:%s:dynamodb:%s:444455556666:table/Orders' % (part, region),
                            'arn:%s:dynamodb:us-east-1:%s:table/Orders' % (part, ACCOUNT),
                            'arn:%s:rds:%s:%s:db:foreign' % (part, region, ACCOUNT),
                            'arn:%s:elasticache:%s:%s:cluster:foreign' % (part, region, ACCOUNT)):
                if foreign != owned:
                    self.assertIsNone(relabel(rules, {'name': foreign}), foreign)
            self.assertTrue(scope.valid_metric_rules(rules, ACCOUNT, region))
            self.assertFalse(scope.valid_metric_rules(rules, ACCOUNT, 'us-west-2'))

    def test_cache_response_mismatch_does_not_keep_config_name(self):
        aws = FakeAws()
        host = 'master.group.abc.apn2.cache.amazonaws.com'
        aws.rows['describe-replication-groups', 'group'] = [{
            'ReplicationGroupId': 'group', 'MemberClusters': ['group-001'],
            'ConfigurationEndpoint': {'Address': 'master.foreign.abc.apn2.cache.amazonaws.com'}}]
        warnings = []
        rules = scope.resolve(config(elasticache_redis=[{'name': 'group', 'endpoint': host}]),
                              aws=aws, log=warnings.append)
        self.assertIsNone(relabel(rules, {'name': arn('elasticache', 'cluster:group-001')}))
        self.assertEqual(len([m for m in warnings if 'WARNING:' in m]), 1)
        self.assertEqual(aws.calls, [('get-caller-identity', None), ('describe-replication-groups', 'group')])

    def test_elasticache_reader_node_and_cme_candidates_are_bounded(self):
        cases = (
            ('db-ro.abc.apn2.cache.amazonaws.com', 'db', 'ReaderEndpoint'),
            ('db-012.abc.apn2.cache.amazonaws.com', 'db', 'PrimaryEndpoint'),
            ('db-0001-012.abc.apn2.cache.amazonaws.com', 'db', 'PrimaryEndpoint'),
            ('master.db.abc.apn2.cache.amazonaws.com', 'db', 'PrimaryEndpoint'),
        )
        for host, group_id, endpoint_kind in cases:
            with self.subTest(host=host):
                aws = FakeAws()
                aws.rows['describe-replication-groups', group_id] = [{
                    'ReplicationGroupId': group_id, 'MemberClusters': ['db-001'],
                    'NodeGroups': [{endpoint_kind: {'Address': host}}]}]
                rules = scope.resolve(config(elasticache_redis=[{'endpoint': host}]), aws=aws, log=lambda m: None)
                self.assertIsNotNone(relabel(rules, {'name': arn('elasticache', 'cluster:db-001')}))
                calls = [candidate for operation, candidate in aws.calls if operation == 'describe-replication-groups']
                self.assertLessEqual(len(calls), 4)
                self.assertEqual(len(calls), len(set(calls)))
                self.assertEqual(calls[0], host.split('.')[0] if host.startswith('db-') else 'db')
                self.assertIn(group_id, calls)

    def test_elasticache_mismatch_not_found_and_ambiguous_drop(self):
        host = 'db-ro.abc.apn2.cache.amazonaws.com'
        aws = FakeAws()
        warnings = []
        cfg = config(elasticache_redis=[{'endpoint': host}])
        rules = scope.resolve(cfg, aws=aws, log=warnings.append)
        self.assertIsNone(relabel(rules, {'name': arn('elasticache', 'cluster:db-001')}))
        self.assertEqual(len([line for line in warnings if 'WARNING:' in line]), 1)
        aws.rows['describe-replication-groups', 'db-ro'] = [{
            'ReplicationGroupId': 'db-ro', 'MemberClusters': ['db-ro-001'],
            'ConfigurationEndpoint': {'Address': host}}]
        aws.rows['describe-replication-groups', 'db'] = [{
            'ReplicationGroupId': 'db', 'MemberClusters': ['db-001'],
            'NodeGroups': [{'ReaderEndpoint': {'Address': host}}]}]
        warnings.clear()
        rules = scope.resolve(cfg, aws=aws, log=warnings.append)
        self.assertIsNone(relabel(rules, {'name': arn('elasticache', 'cluster:db-001')}))
        self.assertIsNone(relabel(rules, {'name': arn('elasticache', 'cluster:db-ro-001')}))
        self.assertTrue(any('ambiguous' in line for line in warnings))
        aws.rows['describe-replication-groups', 'db'][0]['NodeGroups'][0]['ReaderEndpoint']['Address'] = 'other.abc.apn2.cache.amazonaws.com'
        rules = scope.resolve(cfg, aws=aws, log=lambda m: None)
        self.assertIsNone(relabel(rules, {'name': arn('elasticache', 'cluster:db-001')}))
        self.assertIsNotNone(relabel(rules, {'name': arn('elasticache', 'cluster:db-ro-001')}))

    def test_sts_caller_account_partition_and_timeout_fail_closed(self):
        cfg = config(dynamodb=[{'table_name': 'Orders'}])
        aws = FakeAws()
        self.assertIsNotNone(relabel(scope.resolve(cfg, aws=aws, log=lambda m: None),
                                      {'name': arn('dynamodb', 'table/Orders')}))
        self.assertEqual(aws.calls[0], ('get-caller-identity', None))
        aws.identity = {'Account': '999900001111', 'Arn': 'arn:aws:sts::999900001111:assumed-role/offline/test'}
        with self.assertRaisesRegex(scope.ScopeError, '111122223333.*999900001111'):
            scope.resolve(cfg, aws=aws, log=lambda m: None)
        aws.identity = {'Account': ACCOUNT, 'Arn': 'arn:aws-cn:sts::%s:assumed-role/offline/test' % ACCOUNT}
        with self.assertRaisesRegex(scope.ScopeError, 'partition'):
            scope.resolve(cfg, aws=aws, log=lambda m: None)
        aws.identity = scope.ScopeError('timed out')
        with self.assertRaisesRegex(scope.ScopeError, 'timed out'):
            scope.resolve(cfg, aws=aws, log=lambda m: None)
        cfg['aws_account_id'] = ''
        aws.identity = {'Account': ACCOUNT, 'Arn': 'arn:aws:sts::%s:assumed-role/offline/test' % ACCOUNT}
        messages = []
        rules = scope.resolve(cfg, aws=aws, log=messages.append)
        self.assertTrue(any('bound to caller' in line for line in messages))
        self.assertIsNotNone(relabel(rules, {'name': arn('dynamodb', 'table/Orders')}))
        aws.calls.clear()
        cfg['monitoring']['cloudwatch']['scope'] = 'account'
        self.assertEqual(scope.resolve(cfg, aws=aws, log=lambda m: None), [])
        self.assertFalse(aws.calls)
        aws.calls.clear()
        cfg['monitoring']['cloudwatch'].pop('scope')
        cfg['aws_account_id'] = ACCOUNT
        cfg['monitoring']['auto_discovery'] = {'enabled': True}
        scope.resolve(cfg, aws=aws, log=lambda m: None)
        self.assertFalse(aws.calls)

    def test_sts_cli_timeout_uses_same_deadline(self):
        cli = scope.AwsCli(REGION)
        cli.deadline = 0
        with patch.object(scope.subprocess, 'run') as run:
            with self.assertRaisesRegex(scope.ScopeError, 'timed out'):
                cli.caller_identity()
            run.assert_not_called()
        cli.deadline = scope.time.monotonic() + 90
        with patch.object(scope.subprocess, 'run', side_effect=subprocess.TimeoutExpired('aws', 8)):
            with self.assertRaisesRegex(scope.ScopeError, 'timed out'):
                cli.caller_identity()

    def test_aws_cli_bounded_attempts_and_deadline(self):
        cli = scope.AwsCli(REGION)
        with patch.object(scope.subprocess, 'run', return_value=_completed(0, '{"DBInstances":[]}', '')) as run:
            self.assertEqual(cli('rds', 'describe-db-instances', 'db-instance-identifier', 'ours', 'DBInstances'), [])
            args, kwargs = run.call_args
            self.assertEqual(args[0][args[0].index('--region') + 1], REGION)
            self.assertIn('--cli-connect-timeout', args[0])
            self.assertIn('--cli-read-timeout', args[0])
            self.assertEqual(kwargs['env']['AWS_MAX_ATTEMPTS'], '2')
            self.assertLessEqual(kwargs['timeout'], 25)
        cli.deadline = 0
        with patch.object(scope.subprocess, 'run') as run:
            with self.assertRaisesRegex(scope.ScopeError, 'timed out'):
                cli('rds', 'describe-db-instances', 'db-instance-identifier', 'ours', 'DBInstances')
            run.assert_not_called()
        cli.deadline = scope.time.monotonic() + 90
        with patch.object(scope.subprocess, 'run', side_effect=subprocess.TimeoutExpired('aws', 8)):
            with self.assertRaisesRegex(scope.ScopeError, 'timed out'):
                cli('rds', 'describe-db-instances', 'db-instance-identifier', 'ours', 'DBInstances')

    def test_not_found_warning_empty_scope_but_access_denied_fails(self):
        aws = FakeAws()
        warnings = []
        rules = scope.resolve(config(aurora_mysql=[{'name': 'missing', 'endpoint': 'missing.abc.ap-northeast-2.rds.amazonaws.com'}]), aws=aws, log=warnings.append)
        self.assertTrue(any('not found' in line for line in warnings))
        self.assertIsNone(relabel(rules, {'name': arn('rds', 'db:missing')}))
        aws.rows['describe-db-instances', 'missing'] = scope.ScopeError('AccessDenied')
        with self.assertRaisesRegex(scope.ScopeError, 'AccessDenied'):
            scope.resolve(config(aurora_mysql=[{'name': 'missing', 'endpoint': 'missing.abc.ap-northeast-2.rds.amazonaws.com'}]), aws=aws)

    def test_star_tables_and_auto_discovery_keep_other_resources(self):
        cfg = config(dynamodb=[{'table_name': '*'}])
        rules = scope.resolve(cfg, aws=FakeAws(), log=lambda m: None)
        self.assertIsNotNone(relabel(rules, {'name': arn('dynamodb', 'table/Other')}))
        self.assertIsNone(relabel(rules, {'name': arn('rds', 'db:m1db-apg-1')}))
        cfg['databases']['dynamodb'] = [{'table_name': 'Orders'}]
        cfg['monitoring']['auto_discovery'] = {'enabled': True}
        aws = FakeAws()
        rules = scope.resolve(cfg, aws=aws, log=lambda m: None)
        self.assertFalse(aws.calls)
        self.assertIsNotNone(relabel(rules, {'name': arn('rds', 'db:m1db-apg-1')}))
        self.assertIsNotNone(relabel(rules, {'name': arn('elasticache', 'cluster:m1db-cache-001')}))
        self.assertIsNone(relabel(rules, {'name': arn('dynamodb', 'table/Other')}))
        cfg['databases']['dynamodb'] = [{'table_name': '*'}]
        self.assertEqual(scope.resolve(cfg, aws=aws, log=lambda m: None), [])

    def test_scope_validation_and_shape_negatives(self):
        self.assertEqual(scope.resolve({**config(), 'monitoring': {'cloudwatch': {'scope': 'account'}}}), [])
        for value in ('all', '', None, 0):
            cfg = config()
            cfg['monitoring']['cloudwatch']['scope'] = value
            with self.assertRaises(scope.ScopeError):
                scope.scope_mode(cfg)
        rules = scope.metric_rules([arn('rds', 'db:ours')])
        for invalid in ([],
                        [dict(rules[0], regex='.*')] + rules[1:],
                        rules[:2] + [{'action': 'drop', 'regex': '.*'}] + rules[3:],
                        rules[:3] + [{'action': 'labeldrop', 'regex': '.*'}]):
            self.assertFalse(scope.valid_metric_rules(invalid))

    def test_numeric_account_id_and_invalid_settings(self):
        cfg = config(dynamodb=[{'table_name': 'Orders'}])
        cfg['aws_account_id'] = int(ACCOUNT)
        rules = scope.resolve(cfg, aws=FakeAws(), log=lambda m: None)
        self.assertIsNotNone(relabel(rules, {'name': arn('dynamodb', 'table/Orders')}))
        for monitoring in ('invalid', {'cloudwatch': 'invalid'}):
            with self.assertRaises(scope.ScopeError):
                scope.scope_mode({'monitoring': monitoring})
        for key, value in (('databases', 'invalid'), ('monitoring', {'auto_discovery': 'invalid'})):
            with self.assertRaises(scope.ScopeError):
                scope.resolve({**config(), key: value}, aws=FakeAws())
        for databases in ({'aurora_mysql': ['invalid']}, {'dynamodb': ['invalid']}):
            with self.assertRaises(scope.ScopeError):
                scope.resolve(config(**databases), aws=FakeAws())

    def test_aws_cli_not_found_and_access_denied(self):
        cli = scope.AwsCli(REGION)
        with patch.object(scope.subprocess, 'run', return_value=_completed(255, '',
            'An error occurred (DBClusterNotFoundFault) when calling the DescribeDBClusters operation')):
            self.assertEqual(cli('rds', 'describe-db-clusters', 'db-cluster-identifier', 'none', 'DBClusters'), [])
        with patch.object(scope.subprocess, 'run', return_value=_completed(255, '',
            'An error occurred (AccessDenied) when calling the DescribeDBClusters operation')):
            with self.assertRaisesRegex(scope.ScopeError, 'AccessDenied'):
                cli('rds', 'describe-db-clusters', 'db-cluster-identifier', 'none', 'DBClusters')


class WiringTests(unittest.TestCase):
    def test_installer_only_release_package_and_root_consumers_use_one_library(self):
        spec = importlib.util.spec_from_file_location('offline_installer_release_builder', RELEASE_BUILDER)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        self.assertTrue(builder.eligible('scripts/cloudwatch-scope.py'))
        self.assertTrue(builder.eligible('scripts/lib/dbops_cloudwatch_scope.py'))
        archive, names = builder.package(ROOT / 'installer')
        self.assertGreater(len(archive), 0)
        self.assertIn('scripts/cloudwatch-scope.py', names)
        self.assertIn('scripts/lib/dbops_cloudwatch_scope.py', names)
        self.assertFalse((ROOT / 'scripts/lib/dbops_cloudwatch_scope.py').exists())
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            installed = base / 'installer'
            (installed / 'scripts/lib').mkdir(parents=True)
            for relative in ('scripts/cloudwatch-scope.py', 'scripts/lib/dbops_cloudwatch_scope.py'):
                shutil.copy2(ROOT / 'installer' / relative, installed / relative)
            cfg = base / 'config.yaml'
            cfg.write_text(yaml.safe_dump(config(dynamodb=[{'table_name': 'Orders'}])), encoding='utf-8')
            result = _run_command([sys.executable, '-I', '-B', str(installed / 'scripts/cloudwatch-scope.py'),
                                     '--config', str(cfg), '--validate'], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            account_cfg = config(dynamodb=[{'table_name': 'Orders'}])
            account_cfg['monitoring']['cloudwatch']['scope'] = 'account'
            cfg.write_text(yaml.safe_dump(account_cfg), encoding='utf-8')
            result = _run_command([sys.executable, '-I', '-B', str(installed / 'scripts/cloudwatch-scope.py'),
                                     '--config', str(cfg)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        root_cli = (ROOT / 'scripts/cloudwatch-scope.py').read_text(encoding='utf-8')
        self.assertIn('installer/scripts/lib/dbops_cloudwatch_scope.py', root_cli)
        self.assertEqual(publication.cloudwatch_scope.__file__, str(LIB / 'dbops_cloudwatch_scope.py'))

    def test_summary_explains_default_transition_and_repeats_target_warnings(self):
        bash = shutil.which('bash')
        if not bash:
            self.skipTest('bash unavailable')
        deploy = (ROOT / 'installer/deploy.sh').read_text(encoding='utf-8')
        script = ("CYAN= NC= YELLOW= EKS_CLUSTER_NAME=fixture BACKEND=eks EKS_PROM_RETENTION=15d "
                  "EKS_PROM_STORAGE=100Gi NAMESPACE=db-monitoring ALERTING_ENABLED=false LOG_FILE=offline CONFIG_FILE=unused\n"
                  # the notice is printed where CloudWatch metrics are collected (2026-12-06): this fixture is such an installation
                  "yq(){ echo 0; }\ncloudwatch_exporter_expected(){ return 0; }\n"
                  "CLOUDWATCH_SCOPE_WARNINGS=('unverified fixture endpoint')\n" +
                  extract_shell_function(deploy, 'print_summary') + "\nprint_summary\n")
        result = _run_command([bash, '-c', script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for expected in ('기본값 변경', 'declared', 'Describe/STS', 'monitoring.cloudwatch_scope',
                         'YACE', 'unverified fixture endpoint'):
            self.assertIn(expected, result.stdout)

    def test_generated_jobs_all_modes_and_existing_file_unchanged_on_failure(self):
        bash = _resolve_bash()
        if not Path(bash).is_file():
            self.skipTest('bash unavailable')
        deploy = (ROOT / 'installer/deploy.sh').read_text(encoding='utf-8')
        functions = ''.join(extract_shell_function(deploy, name) for name in ('generate_prometheus_scrape_config',))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            installer = root / 'installer'
            (installer / 'scripts').mkdir(parents=True)
            (installer / '.generated').mkdir()
            shutil.copy2(ROOT / 'installer/scripts/cloudwatch-scope.py', installer / 'scripts/cloudwatch-scope.py')
            shutil.copy2(ROOT / 'installer/scripts/dbops_redis_scrape.py', installer / 'scripts/dbops_redis_scrape.py')
            (installer / 'scripts/lib').mkdir(parents=True)
            shutil.copy2(LIB / 'dbops_cloudwatch_scope.py', installer / 'scripts/lib/dbops_cloudwatch_scope.py')
            cfg = config(aurora_mysql=[{'name': 'ours', 'endpoint': 'ours.cluster-abc.ap-northeast-2.rds.amazonaws.com'}],
                         dynamodb=[{'table_name': 'Orders'}])
            script = root / 'run.sh'
            script.write_text('''set -euo pipefail
SCRIPT_DIR="%s"
CONFIG_FILE="%s"
_exporter_scrape_block(){ printf '      static_configs:\\n        - targets: ["dummy:9100"]\\n'; }
_sidecar_scrape_block(){ :; }
cloudwatch_exporter_expected(){ return 0; }
log_error(){ printf "error: %%s\\n" "$*" >&2; }
log_info(){ printf "info: %%s\\n" "$*" >&2; }
log_warn(){ printf "warn: %%s\\n" "$*" >&2; }
python3(){ "%s" "$@"; }
yq(){ if [[ "$1" == *dynamodb* ]]; then "%s" -c 'import sys,yaml;print(len(yaml.safe_load(open(sys.argv[1]))["databases"]["dynamodb"]))' "$2"; else echo 0; fi; }
%s
generate_prometheus_scrape_config
''' % (installer.as_posix(), (root / 'config.yaml').as_posix(), sys.executable.replace('\\', '/'),
            sys.executable.replace('\\', '/'), functions), encoding='utf-8')
            bin_path = root / 'bin'
            bin_path.mkdir()
            fake_aws = bin_path / 'sitecustomize.py'
            fake_aws.write_text("""import os, subprocess
_run = subprocess.run
def offline_run(args, *a, **kw):
    if isinstance(args, list) and args and args[0] == 'aws':
        if args[1:3] == ['sts', 'get-caller-identity']:
            if os.environ.get('CWSCOPE_AWS_WRONG_ACCOUNT') == '1':
                return subprocess.CompletedProcess(args, 0, '{"Account":"999900001111","Arn":"arn:aws:sts::999900001111:assumed-role/offline/test"}', '')
            return subprocess.CompletedProcess(args, 0, '{"Account":"111122223333","Arn":"arn:aws:sts::111122223333:assumed-role/offline/test"}', '')
        if os.environ.get('CWSCOPE_AWS_DENY') == '1':
            return subprocess.CompletedProcess(args, 255, '', 'An error occurred (AccessDenied) when calling the DescribeDBClusters operation')
        return subprocess.CompletedProcess(args, 0, '{"DBClusters":[{"DBClusterIdentifier":"ours","Endpoint":"ours.cluster-abc.ap-northeast-2.rds.amazonaws.com","DBClusterMembers":[{"DBInstanceIdentifier":"ours-writer"}]}]}', '')
    return _run(args, *a, **kw)
subprocess.run = offline_run
""", encoding='utf-8')
            env = dict(os.environ, PYTHONPATH=str(bin_path) + os.pathsep + os.environ.get('PYTHONPATH', ''))
            target_file = installer / '.generated/extra-scrape-configs.yaml'
            for mode, auto, table in ((None, False, 'Orders'), ('account', False, 'Orders'),
                                      (None, True, 'Orders'), (None, False, '*')):
                cfg['monitoring']['cloudwatch'].pop('scope', None)
                if mode:
                    cfg['monitoring']['cloudwatch']['scope'] = mode
                cfg['monitoring']['auto_discovery'] = {'enabled': auto}
                cfg['databases']['dynamodb'] = [{'table_name': table}]
                (root / 'config.yaml').write_text(yaml.safe_dump(cfg), encoding='utf-8')
                result = _run_command([bash, str(script)], capture_output=True, text=True, env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                jobs = yaml.safe_load(target_file.read_text(encoding='utf-8'))
                ddb = next(job for job in jobs if job['job_name'] == 'dynamodb')
                self.assertEqual('metric_relabel_configs' in ddb, mode != 'account' and not (auto and table == '*'))
                if auto:
                    rules = ddb.get('metric_relabel_configs', [])
                    self.assertFalse(any('rds:' in rule.get('regex', '') for rule in rules))
                self.assertTrue(publication._platform_owned(ddb, {'account_id': ACCOUNT, 'region': REGION}))
            cfg['monitoring']['auto_discovery'] = {'enabled': False}
            cfg['databases']['dynamodb'] = []
            (root / 'config.yaml').write_text(yaml.safe_dump(cfg), encoding='utf-8')
            result = _run_command([bash, str(script)], capture_output=True, text=True, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            cloudwatch = next(job for job in yaml.safe_load(target_file.read_text()) if job['job_name'] == 'cloudwatch')
            self.assertIn('metric_relabel_configs', cloudwatch)
            self.assertTrue(publication._platform_owned(cloudwatch, {'account_id': ACCOUNT, 'region': REGION}))
            cfg['databases']['aurora_mysql'] = [
                {'name': 'ours', 'endpoint': 'ours.cluster-abc.ap-northeast-2.rds.amazonaws.com'},
                {'name': 'unknown', 'endpoint': 'missing.not-aws.internal'}]
            (root / 'config.yaml').write_text(yaml.safe_dump(cfg), encoding='utf-8')
            result = _run_command([bash, str(script)], capture_output=True, text=True, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('warn: [CloudWatch scope] WARNING: aurora_mysql unknown', result.stderr)
            self.assertTrue(any(job['job_name'] == 'cloudwatch' for job in yaml.safe_load(target_file.read_text())))
            original = target_file.read_bytes()
            env['CWSCOPE_AWS_WRONG_ACCOUNT'] = '1'
            result = _run_command([bash, str(script)], capture_output=True, text=True, env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(target_file.read_bytes(), original)
            self.assertIn('configured account ' + ACCOUNT + ' differs from caller account', result.stderr)
            env.pop('CWSCOPE_AWS_WRONG_ACCOUNT')
            env['CWSCOPE_AWS_DENY'] = '1'
            result = _run_command([bash, str(script)], capture_output=True, text=True, env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(target_file.read_bytes(), original)
            self.assertIn('error: CloudWatch scope 렌더 실패', result.stderr)


if __name__ == '__main__':
    unittest.main()
