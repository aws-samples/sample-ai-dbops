"""Run the actual verification function with controlled Kubernetes responses."""
from pathlib import Path
import re
import functools
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / 'deploy.sh').read_text()
VERIFY = re.search(r'^verify_pipeline\(\) \{\n.*?^\}\n', SOURCE, re.M | re.S).group(0)
EXPLAIN = re.search(r'^explain_unready_collectors\(\) \{\n.*?^\}\n', SOURCE, re.M | re.S).group(0)

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


class PipelineAcceptanceTests(unittest.TestCase):
    def test_broken_rollout_cannot_report_success_from_old_metrics(self):
        script = '''
set -euo pipefail
NAMESPACE=db-monitoring
log_step(){ :; }
# After a failed rollout the only reads allowed are the Pod list and container logs that explain the failure.
# Anything else (a Prometheus query through kubectl exec in particular) is an unexpected query.
kubectl(){
  if [[ "$1" == rollout ]]; then return 1; fi
  if [[ "$1" == get && "$2" == pods ]]; then echo '{"items":[]}'; return 0; fi
  if [[ "$1" == logs ]]; then return 0; fi
  echo 'unexpected query' >&2; exit 9
}
''' + EXPLAIN + VERIFY + '''
verify_pipeline
[[ "$VERIFY_FAILED" == true ]]
printf '%s\n' "${VERIFY_RESULTS[@]}"
'''
        result = _run(['bash', '-c', script], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('수집기 준비 실패', result.stdout)
        self.assertNotIn('unexpected query', result.stderr)

    def test_exporter_http_probes_use_supported_lightweight_endpoint(self):
        for name in ('deploy_mysql_exporters', 'deploy_postgresql_exporters'):
            block = re.search(rf'^{name}\(\) \{{\n.*?^\}}\n', SOURCE, re.M | re.S).group(0)
            port = 9104 if 'mysql' in name else 9187
            for probe in ('livenessProbe', 'readinessProbe'):
                self.assertRegex(block, rf'{probe}:\n\s+httpGet:\n\s+path: /\n\s+port: {port}')
            self.assertNotIn('/-/healthy', block)

    def test_discovery_and_standalone_probes_match_tested_images(self):
        for file in ('auto-discovery/templates/mysql-exporter-template.yaml',
                     'auto-discovery/templates/postgresql-exporter-template.yaml',
                     'exporters/mysql/deployment.yaml', 'exporters/postgresql/deployment.yaml'):
            source = (ROOT / file).read_text()
            self.assertNotIn('/-/healthy', source, file)
            # Template placeholders outside the probes need not be rendered.
            for probe in ('livenessProbe', 'readinessProbe'):
                self.assertRegex(source, rf'{probe}:\n\s+httpGet:\n(?:\s+#[^\n]*\n)?\s+path: /\n')

    def test_each_current_replica_requires_its_own_healthy_fresh_metric(self):
        import json
        import os
        helper = re.search(r'^verify_exporter_pod_metrics\(\) \{\n.*?^\}\n', SOURCE, re.M | re.S).group(0)
        pods = {'items': [
            {'metadata': {'name': 'mysql-good', 'labels': {'exporter-type': 'mysql', 'db-instance': 'db-good'}}},
            {'metadata': {'name': 'mysql-missing', 'labels': {'exporter-type': 'mysql', 'db-instance': 'db-missing'}}},
        ]}
        for bad, expected in (('false', 'false'), ('true', 'true')):
            script = '''
set -euo pipefail
VERIFY_RESULTS=(); VERIFY_FAILED=false; NAMESPACE=db-monitoring; CONFIG_FILE=unused; pod=prometheus-server
yq(){ echo "${EXPECTED:-1}"; }
sleep(){ :; }
kubectl(){ printf '%s' "$PODS"; }
_pq(){ [[ "$pod" == prometheus-server ]] || { echo "?"; return; }; if [[ "$1" == *'pod="mysql-missing"'* && "$BAD" == true ]]; then echo 0; else echo 1; fi; }
''' + helper + '''
verify_exporter_pod_metrics
printf '%s\n' "$VERIFY_FAILED" "${VERIFY_RESULTS[@]-}"
'''
            result = _run(['bash', '-c', script], text=True, capture_output=True,
                                    env={**os.environ, 'PODS': json.dumps(pods), 'BAD': bad})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines()[0], expected)
            if bad == 'true':
                self.assertIn('db-missing', result.stdout)

    def test_an_unreachable_discovered_collector_is_a_warning_not_a_failure(self):
        import json
        import os
        helper = re.search(r'^verify_exporter_pod_metrics\(\) \{\n.*?^\}\n', SOURCE, re.M | re.S).group(0)
        own = {'metadata': {'name': 'mysql-own', 'labels': {'exporter-type': 'mysql', 'db-instance': 'db-own'}}}
        found = {'metadata': {'name': 'mysql-found', 'labels': {'exporter-type': 'mysql', 'db-instance': 'db-found',
                                                               'managed-by': 'auto-discovery'}}}
        script = '''
set -euo pipefail
VERIFY_RESULTS=(); VERIFY_FAILED=false; NAMESPACE=db-monitoring; CONFIG_FILE=unused; pod=prometheus-server
yq(){ echo 1; }
sleep(){ :; }
kubectl(){ printf '%s' "$PODS"; }
_pq(){ if [[ "$1" == *"pod=\\\"$DOWN\\\""* ]]; then echo 0; else echo 1; fi; }
''' + helper + '''
verify_exporter_pod_metrics
printf '%s\n' "$VERIFY_FAILED" "${VERIFY_DISCOVERED_WARNINGS:-0}" "${VERIFY_RESULTS[@]-}"
'''
        for down, failed, warnings in (('mysql-found', 'false', '1'), ('mysql-own', 'true', '0'), ('none', 'false', '0')):
            result = _run(['bash', '-c', script], text=True, capture_output=True,
                                    env={**os.environ, 'PODS': json.dumps({'items': [own, found]}), 'DOWN': down})
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = result.stdout.splitlines()
            self.assertEqual(lines[:2], [failed, warnings], (down, result.stdout))
            if down == 'mysql-found':
                self.assertIn('⚠️ db-found: 자동 발견 수집기 mysql-found', result.stdout)
                self.assertNotIn('❌', result.stdout)
            if down == 'mysql-own':
                self.assertIn('❌ db-own', result.stdout)

    def test_the_scrape_check_keeps_its_warning_lines_and_the_summary_file(self):
        self.assertIn('--namespace "$NAMESPACE" --pod "$pod" | tee "$scrape_log"; then', SOURCE)
        self.assertIn('if [[ "$line" == "⚠️ "* ]]; then', SOURCE)
        self.assertIn('.generated/discovered-collector-warnings', SOURCE)
        self.assertLess(SOURCE.index('VERIFY_DISCOVERED_WARNINGS=0'), SOURCE.index('verify-scrape-targets.py" \\\n        --namespace'))

    def test_dynamodb_only_does_not_require_database_exporter_pods(self):
        helper = re.search(r'^verify_exporter_pod_metrics\(\) \{\n.*?^\}\n', SOURCE, re.M | re.S).group(0)
        script = '''
set -euo pipefail
VERIFY_RESULTS=(); VERIFY_FAILED=false; CONFIG_FILE=unused
yq(){ echo 0; }
kubectl(){ echo 'unexpected database pod query' >&2; exit 9; }
''' + helper + '''
verify_exporter_pod_metrics
[[ "$VERIFY_FAILED" == false ]]
'''
        result = _run(['bash', '-c', script], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('unexpected database pod query', result.stderr)

    def test_postgresql_shared_memory_labels_are_unique(self):
        import sqlite3
        import yaml
        query = yaml.safe_load((ROOT / 'custom-metrics/postgresql/deep.yaml').read_text())['pg_deep_shmem_allocations']['query']
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE pg_shmem_allocations(name TEXT, size INTEGER, allocated_size INTEGER)')
            db.executemany('INSERT INTO pg_shmem_allocations VALUES(?,?,?)', [
                ('<anonymous>', 10, 20), ('<anonymous>', 30, 40),
                (None, 50, 60), ('', 70, 80), ('shared', 90, 100)])
            rows = db.execute(query).fetchall()
        self.assertEqual(len(rows), len({row[0] for row in rows}))
        self.assertEqual(dict((r[0], r[1:]) for r in rows),
                         {'<anonymous>': (40, 60), '<unnamed>': (120, 140), 'shared': (90, 100)})

    def test_scheduled_pod_replacement_rechecks_current_replicas(self):
        import json
        import os
        import tempfile
        helper = re.search(r'^verify_exporter_pod_metrics\(\) \{\n.*?^\}\n', SOURCE, re.M | re.S).group(0)
        def pods(name):
            return json.dumps({'items': [{'metadata': {'name': name, 'labels': {
                'exporter-type': 'postgresql', 'db-instance': 'db'}}}]})
        with tempfile.TemporaryDirectory() as tmp:
            script = '''
set -euo pipefail
VERIFY_RESULTS=(); VERIFY_FAILED=false; CONFIG_FILE=unused; NAMESPACE=test; pod=prometheus-server
yq(){ echo 1; }; sleep(){ :; }
kubectl(){ if [[ -f "$COUNTER" ]]; then printf '%s' "$NEW"; else touch "$COUNTER"; printf '%s' "$OLD"; fi; }
_pq(){ [[ "$pod" == prometheus-server ]] || { echo '?'; return; }; if [[ "$1" == *'pod="old"'* ]]; then echo 0; else echo 1; fi; }
''' + helper + '''
verify_exporter_pod_metrics
[[ "$VERIFY_FAILED" == false ]]
'''
            result = _run(['bash', '-c', script], text=True, capture_output=True,
                                    env={**os.environ, 'COUNTER': str(Path(tmp) / 'first-read'),
                                         'OLD': pods('old'), 'NEW': pods('new')})
            self.assertEqual(result.returncode, 0, result.stderr)
