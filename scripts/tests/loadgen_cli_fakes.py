"""Offline doubles for the CloudShell loadgen CLI tests.

Every AWS/kubectl/DB call is served from memory. Nothing here shells out, and the
staged Deployment manifest is read (never written) so fixtures follow the real
contract instead of a hand-made guess.
"""
import copy
import json
import sys
import types
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PACKAGE = REPO                      # loadgen.py ROOT: <repo>/tools/loadgen.py -> parents[1] == REPO
TOOLS = REPO / 'tools'              # scoped integrity root (tools/MANIFEST.json)
VERIFY = TOOLS / 'integrity' / 'verify_package.py'
STAGED_YAML = REPO / 'workshop-scenarios' / 'load-generator' / 'load-generator.yaml'

ACCOUNT = '123456789012'
REGION = 'ap-northeast-2'
CLUSTER = 'dbops-workshop'
CONTEXT = 'arn:aws:eks:ap-northeast-2:123456789012:cluster/dbops-workshop'
ENDPOINT = 'https://EXAMPLE0123456789.gr7.ap-northeast-2.eks.amazonaws.com'
CLUSTER_ARN = CONTEXT
MYSQL_HOST = 'workshop-mysql.cluster-cabcdefghijk.ap-northeast-2.rds.amazonaws.com'
PG_HOST = 'workshop-pg.cluster-cabcdefghijk.ap-northeast-2.rds.amazonaws.com'

# scripts/integration/loadgen_setup.py performs these substitutions before apply; the CLI must see rendered values.
RENDER = {
    '__MYSQL_REPLICAS__': '1',
    '__PG_REPLICAS__': '1',
    '__MYSQL_WRITER_ENDPOINT__': MYSQL_HOST,
    '__PG_WRITER_ENDPOINT__': PG_HOST,
    '__DB_MASTER_USERNAME__': 'dbadmin',
    '__WORKSHOP_MYSQL_CASES__': 'none',
    '__WORKSHOP_PG_CASES__': 'none',
    '__WORKSHOP_PG_INIT_CASES__': '07',
}
UIDS = {'mysql-load-generator': 'd1f00000-0000-4000-8000-00000000my01',
        'postgresql-load-generator': 'd1f00000-0000-4000-8000-00000000pg01'}


def load_module():
    """Import tools/loadgen.py without writing bytecode into the read-only payload."""
    sys.dont_write_bytecode = True
    import importlib.util
    spec = importlib.util.spec_from_file_location('loadgen_under_test', PACKAGE / 'tools' / 'loadgen.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render(text):
    for key, value in RENDER.items():
        text = text.replace(key, value)
    return text


def staged_documents(rendered=True):
    import yaml
    text = STAGED_YAML.read_text(encoding='utf-8')
    if rendered:
        text = _render(text)
    return [d for d in yaml.safe_load_all(text) if d]


def staged_deployments(rendered=True):
    out = {}
    for doc in staged_documents(rendered):
        if doc.get('kind') == 'Deployment':
            out[doc['metadata']['name']] = doc
    return out


def live_deployment(engine, rendered=True, resource_version='4711'):
    """Staged manifest + the server-side metadata a real `kubectl get` returns."""
    name = 'mysql-load-generator' if engine == 'mysql' else 'postgresql-load-generator'
    dep = copy.deepcopy(staged_deployments(rendered)[name])
    dep['metadata'].update({'uid': UIDS[name], 'resourceVersion': resource_version,
                            'generation': 1, 'creationTimestamp': '2026-11-05T01:02:03Z'})
    dep['status'] = {'replicas': 1, 'readyReplicas': 1}
    return dep


def plan_args(module, engine='mysql', cases='07', seconds=600, state=None):
    import argparse
    return argparse.Namespace(command='plan', account=ACCOUNT, cluster=CLUSTER, region=REGION,
                              context=CONTEXT, engine=engine, cases=cases, seconds=seconds, state=state)


READ_ONLY_KUBECTL = {'get', 'config', 'logs', 'describe', 'version', 'api-resources'}
MUTATING_KUBECTL = {'create', 'apply', 'patch', 'delete', 'replace', 'scale', 'edit',
                    'annotate', 'label', 'exec', 'cp', 'drain', 'rollout'}


class FakeCluster:
    """Records every argv and answers from in-memory state. No process is ever spawned."""

    def __init__(self, engine='mysql', deployment=None, hpas=None, jobs=None, pods=None):
        self.engine = engine
        self.calls = []            # list of (argv, stdin_obj)
        self.deployment = deployment if deployment is not None else live_deployment(engine)
        self.hpas = hpas if hpas is not None else []
        self.jobs = jobs if jobs is not None else []
        self.pods = list(pods or [])
        self.created = []
        self.dry_run = []
        self.deleted = []
        self.patches = []
        self.store = {}            # (kind, name) -> live object
        self.uid_seq = 0
        self.fail = []             # list of (predicate, rc)
        self.sts_account = ACCOUNT
        self.cluster_arn = CLUSTER_ARN
        self.cluster_status = 'ACTIVE'
        self.config_clusters = [{'cluster': {'server': ENDPOINT}}]
        self.logs = {}
        self.exec_output = 'OK ready\n'
        self.pods_cleared_by_wait = True

    # ---- helpers -------------------------------------------------------
    def verbs(self):
        out = []
        for argv, _ in self.calls:
            if argv[0] == 'kubectl':
                out.append('config' if argv[3] == 'config' else argv[5])
            else:
                out.append(argv[0] + ' ' + argv[1])
        return out

    def kubectl_calls(self):
        return [argv[5:] for argv, _ in self.calls if argv[0] == 'kubectl' and argv[3] != 'config']

    def stdins(self):
        return [obj for _, obj in self.calls if obj is not None]

    def next_uid(self, kind, name):
        self.uid_seq += 1
        return f'0bj{self.uid_seq:05d}-0000-4000-8000-{abs(hash((kind, name))) % 10**12:012d}'

    def put(self, obj, uid=None):
        kind = obj['kind'].lower()
        name = obj['metadata']['name']
        live = copy.deepcopy(obj)
        live['metadata']['uid'] = uid or self.next_uid(kind, name)
        live['metadata'].setdefault('resourceVersion', '9000')
        self.store[(kind, name)] = live
        return live

    def ok(self, stdout=''):
        return types.SimpleNamespace(returncode=0, stdout=stdout, stderr='')

    # ---- entrypoint ----------------------------------------------------
    def run(self, args, input=None, text=None, capture_output=None, timeout=None):
        obj = json.loads(input) if input else None
        self.calls.append((list(args), obj))
        for predicate, rc in self.fail:
            if predicate(list(args)):
                return types.SimpleNamespace(returncode=rc, stdout='', stderr='boom: secret-ish detail')
        if args[0] == 'aws':
            return self.ok(self._aws(args))
        if args[0] != 'kubectl':
            raise AssertionError('unexpected external command: ' + args[0])
        if args[3] == 'config':
            return self.ok(json.dumps({'clusters': self.config_clusters}))
        return self.ok(self._kubectl(args[5:], obj))

    def _aws(self, args):
        if args[1] == 'sts':
            return json.dumps({'Account': self.sts_account, 'Arn': 'arn:aws:iam::x:role/y'})
        if args[1] == 'eks':
            return json.dumps({'cluster': {'arn': self.cluster_arn, 'status': self.cluster_status,
                                           'endpoint': ENDPOINT, 'name': CLUSTER}})
        raise AssertionError('unexpected aws call: ' + ' '.join(args))

    def _kubectl(self, rest, obj):
        verb = rest[0]
        if verb == 'get':
            return self._get(rest)
        if verb == 'create':
            if '--dry-run=server' in rest:
                self.dry_run.append(copy.deepcopy(obj))
                return obj['kind'].lower() + '/' + obj['metadata']['name'] + '\n'
            live = self.put(obj)
            self.created.append(copy.deepcopy(obj))
            return json.dumps(live)
        if verb == 'patch':
            self.patches.append(json.loads(rest[rest.index('-p') + 1]))
            self._apply_patch(self.patches[-1])
            return 'deployment.apps/' + rest[2] + ' patched\n'
        if verb == 'delete':
            self.deleted.append({'raw': rest[2], 'options': obj})
            self._apply_delete(rest[2], obj)
            return '{}\n'
        if verb == 'wait':
            if self.pods_cleared_by_wait:
                self.pods = []
            return 'pod condition met\n'
        if verb == 'logs':
            return self.logs.get((rest[1], rest[3]), 'loadgen log line\n')
        if verb == 'exec':
            return self.exec_output
        raise AssertionError('unexpected kubectl verb: ' + verb)

    def _get(self, rest):
        kind = rest[1]
        named = len(rest) > 2 and not rest[2].startswith('-')
        if kind in ('deployment', 'deployments'):
            return json.dumps(self.deployment)
        if kind == 'hpa':
            return json.dumps({'items': self.hpas})
        if kind in ('jobs', 'job') and not named:
            return json.dumps({'items': self.jobs})
        if kind == 'pods':
            return json.dumps({'items': self.pods})
        if named:
            live = self.store.get((kind.rstrip('s') if kind.endswith('s') else kind, rest[2]))
            if live is None:
                if '--ignore-not-found' in rest:
                    return ''
                raise AssertionError('not found and not ignoring: ' + kind + '/' + rest[2])
            return json.dumps(live)
        raise AssertionError('unexpected get: ' + ' '.join(rest))

    def _apply_patch(self, patch):
        for op in patch:
            if op['op'] == 'replace' and op['path'] == '/spec/replicas':
                self.deployment['spec']['replicas'] = op['value']
        self.deployment['metadata']['resourceVersion'] = str(int(self.deployment['metadata']['resourceVersion']) + 1)

    def _apply_delete(self, raw, options):
        name = raw.rsplit('/', 1)[-1]
        plural = raw.rsplit('/', 2)[-2]
        kind = 'job' if plural == 'jobs' else 'configmap'
        self.store.pop((kind, name), None)


def running_pod(name, run_id, engine='mysql'):
    containers = ['loadgen']
    init = []
    if engine == 'postgresql':
        init = [{'name': 'pg-workshop-preparation', 'state': {'terminated': {'exitCode': 0}}}]
    return {'metadata': {'name': name, 'labels': {'dbops-loadgen-run': run_id}},
            'status': {'phase': 'Running', 'podIP': '10.0.1.7',
                       'containerStatuses': [{'name': c, 'ready': True} for c in containers],
                       'initContainerStatuses': init}}


def hpa(target_name, kind='Deployment'):
    return {'metadata': {'name': 'some-hpa'}, 'spec': {'scaleTargetRef': {'kind': kind, 'name': target_name}}}


def job(name, terminal=True, condition='Complete'):
    conditions = [{'type': condition, 'status': 'True'}] if terminal else [{'type': 'Suspended', 'status': 'True'}]
    return {'metadata': {'name': name}, 'status': {'conditions': conditions}}
