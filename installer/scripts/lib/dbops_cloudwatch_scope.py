"""Resolve declared CloudWatch resources and render a bounded metric relabel scope."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import yaml

RDS_ENGINES = ('aurora_mysql', 'aurora_postgresql', 'rds_sqlserver', 'rds_oracle')
RESOURCE_PATTERNS = (
    r'arn:[^:]+:rds:[^:]+:[0-9]{12}:(db|cluster):.+',
    r'arn:[^:]+:elasticache:[^:]+:[0-9]{12}:cluster:.+',
    r'arn:[^:]+:dynamodb:[^:]+:[0-9]{12}:table/.+',
)
ARN_RE = re.compile(r'arn:(?:aws|aws-cn|aws-us-gov):(?:rds:[a-z0-9-]+:[0-9]{12}:(?:db|cluster):[A-Za-z0-9-]+|'
                    r'elasticache:[a-z0-9-]+:[0-9]{12}:cluster:[A-Za-z0-9-]+|'
                    r'dynamodb:[a-z0-9-]+:[0-9]{12}:table/[A-Za-z0-9_.-]+)')


def partition(region):
    return 'aws-cn' if region.startswith('cn-') else 'aws-us-gov' if region.startswith('us-gov-') else 'aws'


NOT_FOUND = {'DBClusterNotFoundFault', 'DBInstanceNotFound', 'DBInstanceNotFoundFault',
             'ReplicationGroupNotFoundFault', 'CacheClusterNotFound', 'CacheClusterNotFoundFault'}


class ScopeError(ValueError):
    pass


def metric_rules(arns, filter_databases=True, filter_tables=True):
    patterns = list(RESOURCE_PATTERNS[:2]) if filter_databases else []
    if filter_tables:
        patterns.append(RESOURCE_PATTERNS[2])
    if any(not isinstance(arn, str) or not ARN_RE.fullmatch(arn) for arn in arns):
        raise ScopeError('invalid scope ARN')
    if not patterns:
        return []
    return [
        {'source_labels': ['name'], 'regex': '|'.join(re.escape(a) for a in sorted(set(arns))),
         'target_label': '__tmp_cw_scope', 'replacement': 'keep'},
        {'source_labels': ['name'], 'regex': '|'.join(patterns),
         'target_label': '__tmp_cw_res', 'replacement': '1'},
        {'source_labels': ['__tmp_cw_res', '__tmp_cw_scope'], 'regex': '1;', 'action': 'drop'},
        {'regex': '__tmp_cw_(scope|res)', 'action': 'labeldrop'},
    ]


def valid_metric_rules(rules, account=None, region=None):
    if not isinstance(rules, list) or len(rules) != 4 or not isinstance(rules[0], dict):
        return False
    regex = rules[0].get('regex')
    if not isinstance(regex, str):
        return False
    arns = [re.sub(r'\\([.\-])', r'\1', part) for part in regex.split('|')] if regex else []
    if account is not None or region is not None:
        if not isinstance(account, str) or not re.fullmatch(r'[0-9]{12}', account) \
                or not isinstance(region, str) or not re.fullmatch(r'[a-z0-9-]+', region):
            return False
        if any(not arn.startswith('arn:%s:' % partition(region)) or
               arn.split(':')[3:5] != [region, account] for arn in arns):
            return False
    try:
        return any(rules == metric_rules(arns, databases, tables)
                   for databases, tables in ((True, True), (True, False), (False, True)))
    except ScopeError:
        return False


def scope_mode(config):
    monitoring = config.get('monitoring') or {}
    if not isinstance(monitoring, dict):
        raise ScopeError('invalid monitoring settings')
    cloudwatch = monitoring.get('cloudwatch') or {}
    if not isinstance(cloudwatch, dict):
        raise ScopeError('invalid monitoring.cloudwatch settings')
    scope = cloudwatch.get('scope', 'declared')
    if scope not in ('declared', 'account'):
        raise ScopeError('monitoring.cloudwatch.scope must be declared or account')
    return scope


class AwsCli:
    def __init__(self, region):
        self.region = region
        self.deadline = time.monotonic() + 90

    def _run(self, arguments):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ScopeError('AWS CloudWatch scope lookup timed out')
        try:
            return subprocess.run(['aws', *arguments, '--region', self.region,
                                   '--cli-connect-timeout', '4', '--cli-read-timeout', '8', '--output', 'json'],
                                  capture_output=True, text=True, encoding='utf-8',
                                  timeout=min(25, remaining),
                                  env={**os.environ, 'AWS_MAX_ATTEMPTS': '2', 'AWS_RETRY_MODE': 'standard'})
        except subprocess.TimeoutExpired:
            raise ScopeError('AWS CloudWatch scope lookup timed out') from None
        except (OSError, subprocess.SubprocessError):
            raise ScopeError('AWS CloudWatch scope lookup unavailable') from None

    def caller_identity(self):
        proc = self._run(['sts', 'get-caller-identity'])
        if proc.returncode:
            raise ScopeError('sts get-caller-identity failed')
        try:
            identity = json.loads(proc.stdout)
            if not isinstance(identity, dict):
                raise ValueError()
            return identity
        except (ValueError, TypeError):
            raise ScopeError('sts get-caller-identity returned invalid JSON') from None

    def __call__(self, service, operation, key, identifier, result):
        proc = self._run([service, operation, '--' + key, identifier])
        if proc.returncode:
            match = re.search(r'\(([^()]+)\) when calling', proc.stderr)
            code = match.group(1) if match else 'AWS CLI failure'
            if code in NOT_FOUND:
                return []
            raise ScopeError('%s %s failed (%s)' % (service, operation, code))
        try:
            rows = json.loads(proc.stdout)[result]
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ValueError()
            return rows
        except (ValueError, KeyError, TypeError):
            raise ScopeError('%s %s returned invalid JSON' % (service, operation)) from None


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9-]+', value):
        raise ScopeError('invalid AWS database identifier')
    return value


def _lookup(aws, family, identifier):
    service, operation, key, result, identity_key = {
        'cluster': ('rds', 'describe-db-clusters', 'db-cluster-identifier', 'DBClusters', 'DBClusterIdentifier'),
        'instance': ('rds', 'describe-db-instances', 'db-instance-identifier', 'DBInstances', 'DBInstanceIdentifier'),
        'replication': ('elasticache', 'describe-replication-groups', 'replication-group-id', 'ReplicationGroups', 'ReplicationGroupId'),
    }[family]
    rows = aws(service, operation, key, _identifier(identifier), result)
    if len(rows) > 1:
        raise ScopeError('ambiguous declared database lookup')
    row = rows[0] if rows else None
    if row is not None and row.get(identity_key) != identifier:
        return None
    return row


def _address(value):
    if isinstance(value, dict):
        value = value.get('Address')
    return value.lower().rstrip('.') if isinstance(value, str) else None


def _rds_endpoints(row, family):
    if family == 'instance':
        return [_address(row.get('Endpoint'))]
    endpoints = [row.get('Endpoint'), row.get('ReaderEndpoint')]
    custom = row.get('CustomEndpoints') or []
    if not isinstance(custom, list):
        raise ScopeError('invalid RDS custom endpoint response')
    endpoints += custom
    return [_address(endpoint) for endpoint in endpoints]


def rds_resources(target, aws, region):
    host = _address(target.get('endpoint'))
    if not host or not (host.endswith('.rds.amazonaws.com') or host.endswith('.rds.amazonaws.com.cn')):
        return []
    labels = host.split('.')
    offset = -5 if host.endswith('.amazonaws.com.cn') else -4
    region_label = labels[offset] if len(labels) >= (7 if offset == -5 else 6) else None
    if region_label != region or len(labels) < 6 or labels[1].startswith('proxy-'):
        return []
    identifier = labels[0]
    if not re.fullmatch(r'[A-Za-z0-9-]+', identifier):
        return []
    family = 'cluster' if labels[1].startswith(('cluster-', 'cluster-ro-', 'cluster-custom-')) else 'instance'
    row = _lookup(aws, family, identifier)
    if row is None or host not in _rds_endpoints(row, family):
        return []
    if family == 'cluster':
        members = row.get('DBClusterMembers')
        if not isinstance(members, list) or any(not isinstance(member, dict) for member in members):
            raise ScopeError('RDS cluster response is missing members')
        return [('rds', 'cluster:' + _identifier(identifier))] + [
            ('rds', 'db:' + _identifier(member['DBInstanceIdentifier'])) for member in members]
    resources = [('rds', 'db:' + _identifier(identifier))]
    if row.get('DBClusterIdentifier'):
        resources.append(('rds', 'cluster:' + _identifier(row['DBClusterIdentifier'])))
    return resources


def _cache_candidates(first_label):
    candidates = (first_label, re.sub(r'-ro$', '', first_label),
                  re.sub(r'-[0-9]{3}$', '', first_label),
                  re.sub(r'-[0-9]{4}-[0-9]{3}$', '', first_label))
    return list(dict.fromkeys(candidate for candidate in candidates if re.fullmatch(r'[A-Za-z0-9-]+', candidate)))


def _cache_endpoints(group):
    endpoints = [group.get('ConfigurationEndpoint')]
    node_groups = group.get('NodeGroups') or []
    if not isinstance(node_groups, list) or any(not isinstance(item, dict) for item in node_groups):
        raise ScopeError('invalid ElastiCache node groups')
    for node_group in node_groups:
        endpoints.extend((node_group.get('PrimaryEndpoint'), node_group.get('ReaderEndpoint')))
        members = node_group.get('NodeGroupMembers') or []
        if not isinstance(members, list) or any(not isinstance(item, dict) for item in members):
            raise ScopeError('invalid ElastiCache node group members')
        for member in members:
            endpoints.extend((member.get('Endpoint'), member.get('ReadEndpoint')))
    return [_address(endpoint) for endpoint in endpoints]


def cache_resources(target, aws, region, log=None):
    host = _address(target.get('endpoint'))
    if not host or not (host.endswith('.cache.amazonaws.com') or host.endswith('.cache.amazonaws.com.cn')):
        return []
    labels = host.split('.')
    if len(labels) < (7 if host.endswith('.amazonaws.com.cn') else 6):
        return []
    first_label = labels[1] if labels[0] in ('master', 'clustercfg', 'replica') else labels[0]
    matches = []
    for candidate in _cache_candidates(first_label):
        group = _lookup(aws, 'replication', candidate)
        if group is not None and host in _cache_endpoints(group):
            matches.append(group)
    if len(matches) > 1:
        if log:
            log('[CloudWatch scope] WARNING: ambiguous ElastiCache endpoint; no CloudWatch metrics')
        return []
    if not matches:
        return []
    members = matches[0].get('MemberClusters')
    if not isinstance(members, list):
        raise ScopeError('ElastiCache response is missing members')
    return [('elasticache', 'cluster:' + _identifier(member)) for member in members]


def resolve(config, aws=None, log=None):
    log = log or (lambda message: print(message, file=sys.stderr))
    if scope_mode(config) == 'account':
        log('[CloudWatch scope] account: resource filtering disabled')
        return []
    account, region = str(config.get('aws_account_id') or ''), config.get('aws_region')
    if account and not re.fullmatch(r'[0-9]{12}', account):
        raise ScopeError('invalid aws_account_id for CloudWatch scope')
    if not isinstance(region, str) or not re.fullmatch(r'[a-z0-9-]+', region):
        raise ScopeError('invalid aws_region for CloudWatch scope')
    monitoring = config.get('monitoring') or {}
    discovery_settings = monitoring.get('auto_discovery') or {}
    if not isinstance(discovery_settings, dict):
        raise ScopeError('invalid monitoring.auto_discovery settings')
    discovery = discovery_settings.get('enabled', False)
    if type(discovery) is not bool:
        raise ScopeError('monitoring.auto_discovery.enabled must be boolean')
    arns = set()
    warnings = 0
    databases = config.get('databases') or {}
    if not isinstance(databases, dict):
        raise ScopeError('invalid databases settings')
    if discovery:
        log('[CloudWatch scope] auto_discovery enabled: RDS/ElastiCache declarations are incomplete; no database filter')
    else:
        aws = aws or AwsCli(region)
        identity = aws.caller_identity()
        caller = identity.get('Account')
        arn = identity.get('Arn')
        arn_match = re.fullmatch(r'arn:(aws|aws-cn|aws-us-gov):(?:sts|iam)::([0-9]{12}):.+', arn) if isinstance(arn, str) else None
        if not isinstance(caller, str) or not re.fullmatch(r'[0-9]{12}', caller) or not arn_match or arn_match[2] != caller:
            raise ScopeError('invalid STS caller identity')
        if arn_match[1] != partition(region):
            raise ScopeError('CloudWatch scope caller partition %s differs from region partition %s' %
                             (arn_match[1], partition(region)))
        if account and account != caller:
            raise ScopeError('CloudWatch scope configured account %s differs from caller account %s' % (account, caller))
        if not account:
            account = caller
            log('[CloudWatch scope] aws_account_id absent: bound to caller account ' + account)
        for engine in RDS_ENGINES + ('elasticache_redis',):
            for target in databases.get(engine) or []:
                if not isinstance(target, dict):
                    raise ScopeError('invalid declared database entry')
                resources = (cache_resources(target, aws, region, log=log) if engine == 'elasticache_redis'
                             else rds_resources(target, aws, region))
                if not resources:
                    warnings += 1
                    log('[CloudWatch scope] WARNING: %s %s endpoint unverified or not found; no CloudWatch metrics. Use an AWS endpoint in the configured region or explicitly select legacy account-wide scope (CLI YAML: monitoring.cloudwatch.scope: account; console draft: monitoring.cloudwatch_scope: account, no UI selector)' % (engine, target.get('name', '')))
                arns.update('arn:%s:%s:%s:%s:%s' % (partition(region), service, region, account, resource)
                            for service, resource in resources)
    if not account or not re.fullmatch(r'[0-9]{12}', account):
        raise ScopeError('invalid aws_account_id for CloudWatch scope')
    tables = []
    for target in databases.get('dynamodb') or []:
        if not isinstance(target, dict):
            raise ScopeError('invalid DynamoDB entry')
        table = target.get('table_name')
        if not isinstance(table, str) or not (table == '*' or re.fullmatch(r'[A-Za-z0-9_.-]{3,255}', table)):
            raise ScopeError('invalid DynamoDB table_name')
        tables.append(table)
    filter_tables = '*' not in tables
    if filter_tables:
        arns.update('arn:%s:dynamodb:%s:%s:table/%s' % (partition(region), region, account, table) for table in tables)
    else:
        log('[CloudWatch scope] DynamoDB table_name=*: no table filter')
    for arn in sorted(arns):
        log('[CloudWatch scope] keep ' + arn)
    log('[CloudWatch scope] declared: %d resource ARNs, %d unverified database endpoints' % (len(arns), warnings))
    return metric_rules(arns, not discovery, filter_tables)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--validate', action='store_true')
    parser.add_argument('--indent', type=int, default=6)
    args = parser.parse_args(argv)
    try:
        config = yaml.safe_load(Path(args.config).read_text(encoding='utf-8'))
        if not isinstance(config, dict) or not 0 <= args.indent <= 24:
            raise ScopeError('invalid CloudWatch scope input')
        scope_mode(config)
        if not args.validate:
            rules = resolve(config)
            if rules:
                text = yaml.safe_dump({'metric_relabel_configs': rules}, sort_keys=False)
                print('\n'.join(' ' * args.indent + line for line in text.splitlines()))
    except (ScopeError, OSError, KeyError, TypeError, yaml.YAMLError) as error:
        print('[CloudWatch scope] ERROR: %s' % (error if isinstance(error, ScopeError) else 'invalid scope input or AWS response'), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
